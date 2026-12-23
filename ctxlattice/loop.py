# -*- coding: utf-8 -*-
"""工具循环：三重预算（步数 / 逻辑时间 / token）与 fail-open。

**每一步 = 一次 ``send()``。** 这不是实现偷懒，是 U 段的形状决定的：``assemble()``
无条件追加 ``render_message(Message(USER, user_text))``，所以一次 ``send()`` 必然
产生一条新的 user 行 = 新的一轮。因此"工具结果回灌"只能作为**下一步的 U 段**进来，
行首固定 ``[tool:<name>]``（``to_messages()`` 的前缀切分仍能逐行切开）。

代价必须说清：**工具结果在语义上是 ``role=tool``，但在这里它是 user 行。**
不这么做就得在同一轮里再 ``observe(role=TOOL)`` 一次，那会让模型**看两遍**同一条
结果，而第二遍的 role 是伪造的 —— 伪造比形状不完美坏得多（I11）。

三条预算的判据各自独立，且都**只读 loop 自己的状态**：

1. **步数**：``max_steps``，与时间无关（唯一在任何环境下都确定的预算）；
2. **逻辑时间**：``clock.now_tick() - t0 > max_ticks``。钟只从构造参数（或记录器
   暴露的 ``clock``）来，**禁止** ``time.time()``，也**禁止**从 span 表回读 tick：
   观测层故障会变成"预算永不触发 → 死循环"，而那种故障恰恰是最常见的；
3. **token**：``payload.token_count > max_tokens`` 时**主动压一次**（``force_compact``）。

⚠️ **时间预算要一个自己会走的钟。** loop 只读 ``clock.now_tick()``、从不推进它，而
``Recorder`` 也**只读**不推（见 `span.py` 模块头）。所以三种配置的结论是确定的：

* ``clock=SystemClock()`` → 毫秒级墙钟预算，真正会触顶；
* 传一个自带步进的钟 → 按步（或自定义单位）的预算；
* 只在 ``recorder=`` 上靠兜底借钟 → 那要看那只钟本身走不走：``SystemClock`` 会走；
  ``LogicalClock`` 没人 ``advance`` 就恒为同一个 tick，**时间预算永远不会触发**
  （步数与 token 预算照常生效）。

最后一条是"加不加观测都不改变判定"的代价（A7 的时钟版）：轨迹层若去推宿主钟，一步里
开三个 span 就等于时间走了三格，``max_ticks=6`` 会变成"只跑 2 步"，而**少开观测就
跑满 20 步** —— 同一个配置两种结论，那就是观测层在改控制流。

token 预算这一格有个容易写错的地方：压缩做不动时**不要**另造一份"全量历史
payload"。``send()`` 已经把这一轮 append 进去了，另造一份必然把本轮用户消息重复
一次 —— 那是假数据。正确说法是：**压缩失败 ⇒ 没有 F、R 就是全量历史**，也就是
"降级为全量历史"在这套设计里**已经发生**，loop 只需要把这件事标在元数据上
（``replace(payload, degraded=True, degrade_reason=...)``）。``degraded`` /
``degrade_reason`` 只进 ``assembler.describe_payload()``，**不进 ``to_bytes()``**，
所以 ``replace`` 改的是元数据、不是字节（``session.py`` 的 F4 / F16 同一条理由）。

依赖：``model`` / ``policy`` / ``errors`` + 标准库。``span`` 是**鸭子类型**使用的
（``recorder.span(...)``，``recorder=None`` 时退化成 ``contextlib.nullcontext``），
所以本模块**不 import** 轨迹层：轨迹是可选旁路，没有它 loop 照样跑完 —— 一个
"没有 Recorder 就跑不起来"的工具循环，会把观测层变成控制流的一部分。
"""

from __future__ import annotations

from contextlib import nullcontext
from dataclasses import dataclass, replace
from enum import Enum
from typing import TYPE_CHECKING, Callable, Mapping, Sequence

from .errors import LatticeError
from .model import Payload
from .policy import DegradeReason, pick_reason

if TYPE_CHECKING:                       # 仅类型标注：运行期不产生 session 依赖
    from .session import Session

#: 工具结果的 U 段行首标记。固定成 ``[tool:<name>]`` 是为了让 ``to_messages()``
#: 的 ``role: `` 行首切分仍能把每条工具结果切到独立的消息里。
TOOL_RESULT_PREFIX = "[tool:%s]"

#: 单步记忆工具输出总预算被耗尽时的固定提示（每步封顶，G6 的记忆侧缓解）。
STEP_BUDGET_NOTICE = "[mem] step-budget-exhausted: result omitted; retry next step"


class StopReason(str, Enum):
    """循环为什么停下。三种都要能被报告区分，**不许合并**。"""

    FINAL = "final"                        # 模型给出了不含工具调用的回复
    BUDGET_EXHAUSTED = "budget_exhausted"  # 三条预算之一触顶
    ERROR = "error"                        # llm 抛异常（这一轮已经发出去，不能装作没发生）


@dataclass(frozen=True, slots=True)
class Budget:
    """三重预算。缺省只开步数一项 —— **无界的另外两项必须显式给**。"""

    max_steps: int = 8
    max_ticks: int | None = None
    max_tokens: int | None = None

    def validate(self) -> None:
        """构造期校验（A4：参数错就大声失败，不静默降级）。"""
        if not isinstance(self.max_steps, int) or self.max_steps < 1:
            raise LatticeError(
                "Budget.max_steps 必须是 ≥1 的整数，实测 %r（0 步的循环拿不到 payload）"
                % (self.max_steps,))
        for name in ("max_ticks", "max_tokens"):
            value = getattr(self, name)
            if value is None:
                continue
            if not isinstance(value, int) or value <= 0:
                raise LatticeError(
                    "Budget.%s 给了就必须是 >0 的整数，实测 %r" % (name, value))


@dataclass(frozen=True, slots=True)
class LoopStep:
    """一步的记账。**只记事实，不做判断**。"""

    index: int                       # 1 起
    payload_tokens: int
    tool_names: tuple[str, ...]
    compressed: bool                 # 这一步里是否成功压过一次（token 预算触发）
    degraded: bool                   # 这一步发出的 payload 是否是降级产物
    stored: int = 0                  # 本次外置为 E 节点 + 回执的工具结果数
    inline: int = 0                  # 本次原文保留的结果数（≤ 阈值 / 记忆工具 / 无 memory）
    fallback: int = 0                # 本应外置但写入失败、回退为原文的数量


@dataclass(frozen=True, slots=True)
class LoopResult:
    """循环的结论。``payload`` 是**最后一步**实际发出的那一份（不是"最终答案"）。"""

    steps: tuple[LoopStep, ...]
    stop_reason: StopReason
    payload: Payload
    degraded: bool
    detail: str | None = None


# ---------------------------------------------------------------------------
# llm 回复的规范化（最小契约）
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class _ToolCall:
    name: str
    args: str


@dataclass(frozen=True, slots=True)
class _Reply:
    text: str
    tool_calls: tuple[_ToolCall, ...]


def _normalize_reply(raw: object) -> _Reply:
    """把 ``llm(payload)`` 的返回值收敛成 ``_Reply``。

    契约（**刻意宽容，但只宽容形状、不宽容语义**）：

    * ``str`` —— 就是最终回复，没有工具调用；
    * 映射 / 对象 —— 取 ``text``（缺省空串）与 ``tool_calls``（缺省空）；
    * 每个工具调用取 ``name`` 与 ``args``（``args`` 缺省空串，走工具的那个 str 入参）。

    形状不对（``name`` 不是字符串、``tool_calls`` 不是序列）→ ``LatticeError``，
    由调用方译成 ``StopReason.ERROR``：一个"工具名是 None"的调用不可能是笔误之外
    的东西，猜一个默认值只会把错的东西写进下一轮的 U 段。
    """
    if isinstance(raw, str):
        return _Reply(text=raw, tool_calls=())

    text = _as_text(_pick(raw, "text", ""))
    calls_raw = _pick(raw, "tool_calls", ())
    if calls_raw is None:
        calls_raw = ()
    if not isinstance(calls_raw, Sequence) or isinstance(calls_raw, (str, bytes)):
        raise LatticeError(
            "llm 回复的 tool_calls 必须是序列，实测 %s" % type(calls_raw).__name__)
    calls: list[_ToolCall] = []
    for item in calls_raw:
        name = _pick(item, "name", None)
        if not isinstance(name, str) or not name:
            raise LatticeError(
                "工具调用的 name 必须是非空字符串，实测 %r" % (name,))
        args = _as_text(_pick(item, "args", ""))
        calls.append(_ToolCall(name=name, args=args))
    return _Reply(text=text, tool_calls=tuple(calls))


def _pick(source: object, key: str, default: object):
    if isinstance(source, Mapping):
        return source.get(key, default)
    return getattr(source, key, default)


def _as_text(value: object) -> str:
    return "" if value is None else str(value)


# ---------------------------------------------------------------------------
# 循环
# ---------------------------------------------------------------------------
class AgentLoop:
    """把 ``session`` + ``llm`` + ``tools`` 串成一个带预算的工具循环。

    构造期**按签名抛**（A4）：``llm`` 不可调用、``tools`` 不是"名字 → 可调用"的映射、
    ``budget`` 越界、需要逻辑时间预算却没有钟 —— 全部当场 ``LatticeError``。
    运行期**永不抛**：``send`` / ``observe`` / ``force_compact`` 本身是 fail-open，
    ``llm`` 与工具的异常在这里被译成"这一步坏了"而不是"整个循环炸了"。
    """

    def __init__(
        self,
        *,
        session: "Session",
        llm: Callable[[Payload], object],
        tools: Mapping[str, Callable[[str], str]],
        budget: Budget = Budget(),
        recorder: object | None = None,
        clock: object | None = None,
        memory: object | None = None,
    ) -> None:
        for method in ("send", "observe", "force_compact"):
            if not callable(getattr(session, method, None)):
                raise LatticeError(
                    "AgentLoop 的 session 必须提供 %s()，实测 %s"
                    % (method, type(session).__name__))
        if not callable(llm):
            raise LatticeError(
                "AgentLoop 的 llm 必须可调用（payload → 回复），实测 %s"
                % type(llm).__name__)
        if not isinstance(tools, Mapping):
            raise LatticeError(
                "AgentLoop 的 tools 必须是 Mapping[str, Callable[[str], str]]，实测 %s"
                % type(tools).__name__)
        for name, tool in tools.items():
            if not isinstance(name, str) or not name:
                raise LatticeError("工具名必须是非空字符串，实测 %r" % (name,))
            if not callable(tool):
                raise LatticeError("工具 %r 不可调用（实测 %s）" % (name, type(tool).__name__))
        if not isinstance(budget, Budget):
            raise LatticeError(
                "AgentLoop 的 budget 必须是 Budget，实测 %s" % type(budget).__name__)
        budget.validate()

        chosen_clock = clock if clock is not None else getattr(recorder, "clock", None)
        if chosen_clock is None and budget.max_ticks is not None:
            raise LatticeError(
                "开了 max_ticks 却没有钟：请显式传一个**会自己走**的 clock"
                "（``SystemClock`` 天然会走；``LogicalClock`` 要你自己 advance）。"
                "**不会**退回墙钟 —— 墙钟让「同一调用序列 → 同一预算判定」静默失效")
        if chosen_clock is not None and not callable(getattr(chosen_clock, "now_tick", None)):
            raise LatticeError(
                "AgentLoop 的 clock 必须提供 now_tick()，实测 %s"
                % type(chosen_clock).__name__)
        if memory is not None:
            for method in ("handle_tool_result", "count_tokens"):
                if not callable(getattr(memory, method, None)):
                    raise LatticeError(
                        "AgentLoop 的 memory 必须提供 %s()，实测 %s"
                        % (method, type(memory).__name__))
            names = getattr(memory, "tool_names", None)
            if names is None or isinstance(names, (str, bytes)):
                raise LatticeError(
                    "AgentLoop 的 memory 必须提供可迭代的 tool_names，实测 %r"
                    % (type(names).__name__,))
            try:
                names_tuple = tuple(names)
            except TypeError as exc:
                raise LatticeError(
                    "AgentLoop 的 memory.tool_names 必须可迭代，实测 %s"
                    % type(names).__name__) from exc
            if not all(isinstance(name, str) for name in names_tuple):
                raise LatticeError(
                    "AgentLoop 的 memory.tool_names 必须全是字符串")
            step_budget = getattr(memory, "step_budget_tokens", None)
            if (isinstance(step_budget, bool) or not isinstance(step_budget, int)
                    or step_budget < 1):
                raise LatticeError(
                    "AgentLoop 的 memory.step_budget_tokens 必须是 ≥1 的整数，实测 %r"
                    % (step_budget,))

        self._session = session
        self._llm = llm
        self._tools = dict(tools)
        self._budget = budget
        self._recorder = recorder
        self._clock = chosen_clock
        self._memory = memory

    # -- 运行 -------------------------------------------------------------
    def run(self, user_text: str) -> LoopResult:
        """跑到 ``FINAL`` / 预算触顶 / llm 出错为止。**llm 与工具的异常都不穿出去。**"""
        budget = self._budget
        t0 = None if self._clock is None else int(self._clock.now_tick())
        steps: list[LoopStep] = []
        prompt = user_text
        payload: Payload | None = None
        stop = StopReason.BUDGET_EXHAUSTED
        detail: str | None = None

        while True:
            if len(steps) >= budget.max_steps:
                detail = "步数达到上限 %d" % budget.max_steps
                stop = StopReason.BUDGET_EXHAUSTED
                break
            # 时间预算**从第二步起**才判：首步必须跑，否则 LoopResult.payload 就得是
            # Optional，而每个调用点都要为"一步没跑"写一个分支 —— 那个分支没有人测。
            if steps and self._clock is not None and budget.max_ticks is not None:
                spent = int(self._clock.now_tick()) - (t0 or 0)
                if spent > budget.max_ticks:
                    detail = "逻辑时间超过 %d tick（实测 %d）" % (budget.max_ticks, spent)
                    stop = StopReason.BUDGET_EXHAUSTED
                    break

            index = len(steps) + 1
            with self._span("turn", name="turn.%d" % index):
                payload = self._session.send(prompt)
                payload, compressed = self._maybe_compact(payload)

                reply, failure = self._ask_llm(payload)
                if failure is not None:
                    steps.append(LoopStep(
                        index=index, payload_tokens=payload.token_count, tool_names=(),
                        compressed=compressed, degraded=payload.degraded))
                    stop = StopReason.ERROR
                    detail = "第 %d 步 llm 失败：%s" % (index, failure)
                    break

                # 回复先登记（写盘是旁路，失败只记降级事件）：不登记的话下一轮
                # 会走 F10（missing_assistant），而那是"模型没回"，不是事实。
                self._session.observe(reply.text)
                if not reply.tool_calls:
                    steps.append(LoopStep(
                        index=index, payload_tokens=payload.token_count, tool_names=(),
                        compressed=compressed, degraded=payload.degraded))
                    stop = StopReason.FINAL
                    break

                results, n_stored, n_inline, n_fallback = self._run_tools(reply.tool_calls)
                steps.append(LoopStep(
                    index=index, payload_tokens=payload.token_count,
                    tool_names=tuple(call.name for call in reply.tool_calls),
                    compressed=compressed, degraded=payload.degraded,
                    stored=n_stored, inline=n_inline, fallback=n_fallback))
                prompt = "\n".join(results)

        if payload is None:               # pragma: no cover - 构造期已保证 max_steps ≥ 1
            # 首步不判时间预算、步数上限 ≥ 1，所以"一步都没跑"在结构上不可达。
            # 用显式 raise 而不是 assert：`-O` 会把 assert 整段删掉，那时这里会
            # 变成 "None.degraded" 的 AttributeError —— 同一个缺陷换了一个更难读的脸。
            raise LatticeError(
                "工具循环一步都没跑：Budget.max_steps 必须 ≥ 1（构造期已校验）")
        return LoopResult(
            steps=tuple(steps),
            stop_reason=stop,
            payload=payload,
            degraded=any(step.degraded for step in steps) or payload.degraded,
            detail=detail,
        )

    # -- 内部 -------------------------------------------------------------
    def _span(self, kind: str, **kwargs):
        """轨迹 span；``recorder is None`` 时退化成空的上下文。

        用鸭子类型而不是 import 轨迹层：``loop`` 一旦依赖 ``Recorder``，就再也没法
        在没有轨迹层的环境里跑（而 bench 往往正是那种环境）。
        """
        if self._recorder is None:
            return nullcontext()
        return self._recorder.span(kind, **kwargs)

    @staticmethod
    def _mark(handle, status: str) -> None:
        """给 span 标一个非 ``ok``/``error`` 的结论（如 ``policy_denied``）。

        只有"块体没抛异常、但结论不是成功"的路径需要它。同样走鸭子类型：
        ``set_status`` 是轨迹层 handle 的接口，loop 不认识那个类。
        """
        setter = getattr(handle, "set_status", None)
        if callable(setter):
            setter(status)

    def _maybe_compact(self, payload: Payload) -> tuple[Payload, bool]:
        """token 预算：超了就主动压一次；压不动就**只标元数据**（不改字节）。"""
        limit = self._budget.max_tokens
        if limit is None or payload.token_count <= limit:
            return payload, False
        with self._span("compaction", name="budget.tokens"):
            event = self._session.force_compact(reason="token_budget")
        if event is not None:
            # 压缩成功**不重发本轮**：边界作用在下一轮（``force_compact`` 的边界轮
            # 取「下一轮」，这是既定语义），本步继续用当前 payload。
            return payload, True
        # 压不动：没有 F、R 就是全量历史 —— "降级为全量历史"这件事已经发生了，
        # 这里只把它标出来。**不另造 payload**（send 已经 append 了本轮，
        # 另造一份必然把本轮用户消息重复一次）。
        return replace(
            payload,
            degraded=True,
            degrade_reason=pick_reason(payload.degrade_reason,
                                      DegradeReason.BUDGET_OVERFLOW.value),
        ), False

    def _ask_llm(self, payload: Payload) -> tuple[_Reply | None, str | None]:
        """一问一答。异常在这里被译成 ``(None, 摘要)``，**不穿出去**。

        ``span("llm_call")`` 包住调用：块体抛异常时轨迹层会把这一条记成 ``error``
        （``tokens_in`` 用 payload 的 token 数 —— 它是"发出去多少"的唯一现成口径）。
        """
        try:
            with self._span("llm_call", name="llm", tokens_in=payload.token_count):
                return _normalize_reply(self._llm(payload)), None
        except Exception as exc:          # noqa: BLE001 - 单步失败不炸整个循环
            return None, "%s: %s" % (type(exc).__name__, exc)

    def _run_tools(
        self, calls: Sequence[_ToolCall]
    ) -> tuple[list[str], int, int, int]:
        """逐个执行工具，返回 ``(下一步 U 段的结果串, stored, inline, fallback)``。

        有 ``memory`` 时：非记忆工具的结果交给 ``memory.handle_tool_result``（超阈值
        外置为回执、失败 fail-open 回原文）；记忆工具的结果原样回灌但受每步
        ``step_budget_tokens`` 封顶。钩子自身的任何异常都兜底为原文回灌。
        """
        out: list[str] = []
        stored = inline = fallback = 0
        used = 0
        for call in calls:
            tool = self._tools.get(call.name)
            if tool is None:
                # 未知工具是**策略拒绝**，不是 error：模型可以纠正（I9 的同一条：
                # 未知的东西不许默认当成已知的）。
                context = self._span("tool_call", name="tool.%s" % call.name,
                                     attrs={"tool": call.name})
                with context as handle:
                    self._mark(handle, "policy_denied")
                out.append(TOOL_RESULT_PREFIX % call.name
                           + " unknown tool: %s" % call.name)
                inline += 1
                continue
            try:
                with self._span("tool_call", name="tool.%s" % call.name,
                                attrs={"tool": call.name}):
                    result = _as_text(tool(call.args))
            except Exception as exc:      # noqa: BLE001 - 工具失败也要回灌给模型
                result = "工具失败 %s: %s" % (type(exc).__name__, exc)

            is_memory_tool = (
                self._memory is not None
                and call.name in tuple(self._memory.tool_names))
            if self._memory is not None and not is_memory_tool:
                try:
                    handled = self._memory.handle_tool_result(
                        call.name, call.args, result)
                    text = _as_text(getattr(handled, "text", result))
                    if bool(getattr(handled, "stored", False)):
                        stored += 1
                    elif bool(getattr(handled, "fallback", False)):
                        fallback += 1
                    else:
                        inline += 1
                    result = text
                except Exception:         # noqa: BLE001 - 钩子故障不得打断循环
                    fallback += 1
            else:
                if is_memory_tool:
                    try:
                        cost = int(self._memory.count_tokens(result))
                    except Exception:     # noqa: BLE001 - 计数失败按 0，不阻断回灌
                        cost = 0
                    if used + cost > self._memory.step_budget_tokens:
                        result = STEP_BUDGET_NOTICE
                    else:
                        used += cost
                inline += 1
            out.append(TOOL_RESULT_PREFIX % call.name + " " + result)
        return out, stored, inline, fallback


__all__ = [
    "AgentLoop",
    "Budget",
    "LoopResult",
    "LoopStep",
    "STEP_BUDGET_NOTICE",
    "StopReason",
    "TOOL_RESULT_PREFIX",
]
