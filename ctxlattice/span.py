"""轨迹层：``Recorder`` —— 把一棵 span 树记成 ``span`` 表的行。

**这一层只写不判**（A7）：它产出的是审计，不参与任何控制流。任何拿"上一条 span
是 ``error``"去决定要不要重压 / 重试的写法，退化路径都是「每次工具报错都重压」，
而它**不报错**，只是成本静默翻几倍。所以本模块没有、也不该有"健康度"之类的出口。

三个出口语义必须分开，不许混（混了就有两处会各自漂移的"真相"）：

===============  ==========================================================
``to_json()``    "我**试图**记录的那棵树" —— 从内存镜像按插入序（= DFS 进入序）
                 输出，包含写失败的那些 span
``stats()``      "落地率" —— 写成功几条、丢几条、最后一次为什么丢
``read_spans()`` "库里**真正**有什么" —— 另一侧的事，本模块不提供
===============  ==========================================================

**span 的时序只由宿主时钟决定。** Recorder 只**读**它：进入时取一次
``clock.now_tick()`` 当 ``start_tick``，收尾时再取一次当 ``end_tick``，中间没有任何
``advance``。钟归宿主（``Session`` / 调用方）推，本层没有那个权力 —— 所以"span 的时序"
这件事上，本层是**读者**而不是推进者。

为什么连"私有逻辑钟"也不行（那版试过，已撤回）：若 Recorder 自己维护一个每 span +1 的
钟，它很快就会与宿主钟的 ``event.at_tick`` 脱钩 —— "和 ``clock.py`` 同源"就成了一句
假话，而两份时间线在报告里各自都看着正常。

所以本层的三条后果（都是刻意的）：
1. **span 数结构上不可能影响任何 tick 预算**（A7 的时钟版）：本层没有 ``advance``，
   所以"多开一个观测点"不会让任何"按 tick 计的预算"提前触顶。
2. **tick 与 ``event.at_tick`` 同源**：两个字段都来自同一个 ``clock.now_tick()``。
3. **时间分辨率 = 宿主钟的分辨率**：墙钟按毫秒走；逻辑钟（``clock.py`` 里的那种）
   若没人推进，一棵树的 ``start_tick`` 全是同一个数。那时**兄弟顺序由插入序 / rowid 承载**，
   不是由 tick 承载 —— 所以每条 span 的进入序还写进了
   ``attrs["ctxlattice.span_seq"]``（单调、确定），库里与 ``to_json`` 里都读得到。
   不要为了"时间线好看"去 advance 宿主钟，那正是伪造。

**可重放成立的前提**（缺一条，``to_json`` 就不是逐字节可复现的）：

1. 同一调用序列（同样的嵌套顺序、同样的 ``kind`` / ``name`` / ``attrs``）；
2. 宿主钟可复现：逻辑钟与冻结钟的 ``now_tick()`` 是确定的；
   墙钟（``SystemClock``）不是，"可重放"退化为"单调"（这与既有口径一致）；
3. ``id`` 是**派生量**（会话 + 父 + 种类 + 名称 + 起始 tick + 序号），不是
   ``uuid4()`` / 时间戳 / 内存地址；
4. ``attrs`` 序列化时 ``sort_keys=True``（插入序不影响字节）；
5. 输出从**内存镜像按插入序**取，不从库里 ``ORDER BY id`` 取 —— ``id`` 是哈希，
   字典序 ≠ 树序，读库排序会让"同一棵树两次读出来顺序不同"。

依赖纪律：只 import ``model`` / ``store`` / ``clock`` / ``errors`` + 标准库
``hashlib`` / ``json``。**不得** import ``time`` / ``datetime`` / ``uuid`` / ``os`` /
``random`` / ``attribution`` / ``assembler`` / ``session`` / ``compaction`` / ``degrade``
/ ``loop`` —— 本模块一旦能取墙钟或随机数，上面第 2、3 条前提就只剩注释。
``tests/test_dependency_discipline.py`` 把这条约束做成了可执行的断言。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, replace
from typing import Mapping

from .clock import ClockPort
from .errors import LatticeError
from .model import SPAN_STATUSES, Span
from .store import StorePort

#: id 派生的域前缀。与 ``ctxsnap1`` 同一套约定：域前缀 + ``\x1f`` 分隔的字段。
#: 换前缀 = 换 id 空间，历史里那批 id 不会被误认成新的一批。
_SPAN_ID_DOMAIN = b"ctxspan0\x1f"
_TRACE_ID_DOMAIN = b"ctxspan1\x1f"
_SEP = b"\x1f"

#: ``to_otlp_fields()`` 的**固定键集合**（顺序也固定）。测试逐字比对它。
#:
#: 刻意**没有** ``start_time_unix_nano``：逻辑 tick 与 Unix epoch 之间没有定义过
#: 映射，填进去会让回放时间线与真实时间混排 —— 而混排的结果**不报错**，只是
#: 时间轴看起来"有值"。逻辑 tick 走 ``attrs["ctxlattice.start_tick"]``。
OTLP_FIELDS: tuple[str, ...] = (
    "trace_id",
    "span_id",
    "parent_span_id",
    "name",
    "kind",
    "start_tick",
    "end_tick",
    "status",
    "tokens_in",
    "tokens_out",
    "cost_micros",
    "attrs",
)


# ---------------------------------------------------------------------------
# 派生量
# ---------------------------------------------------------------------------
def derive_span_id(
    *,
    session_id: str,
    parent_id: str | None,
    kind: str,
    name: str,
    start_tick: int,
    seq: int,
) -> str:
    """``id`` 是**派生量**，不是随机量（可重放的前提 3）。

    ``seq`` 是 Recorder 内的单调序号，负责让"同一 tick 内发芽的兄弟"拿到不同的
    id：光靠 ``(父, 种类, 名称, tick)`` 会让同一秒内两个同名工具调用撞成同一行，
    而 ``put_span`` 在 id 上是幂等的 —— 结果是**少一条轨迹，且不报错**。

    每个字段之间都放 ``\\x1f``：``kind`` 与 ``name`` 直接拼接会让
    ``("ab", "c")`` 与 ``("a", "bc")`` 撞成同一个 id，同样是静默丢行。
    """
    payload = _SEP.join((
        _SPAN_ID_DOMAIN + session_id.encode("utf-8"),
        (parent_id or "").encode("utf-8"),
        kind.encode("utf-8"),
        name.encode("utf-8"),
        str(int(start_tick)).encode("ascii"),
        str(int(seq)).encode("ascii"),
    ))
    return hashlib.sha256(payload).hexdigest()[:16]


def derive_trace_id(session_id: str) -> str:
    """一次会话一条 trace：``sha256(b"ctxspan1\\x1f" + session_id)[:32]``。

    派生而**不存**：树里没有 ``trace_id`` 列（STORE-SCHEMA 第三节）。能推的不要存。
    """
    return hashlib.sha256(_TRACE_ID_DOMAIN + session_id.encode("utf-8")).hexdigest()[:32]


def to_otlp_fields(span: Span) -> dict[str, object]:
    """``Span`` → OTLP 形状的字典。**纯函数**，不改入参、不读任何外部状态。

    ``span_id = span.id``、``parent_span_id = span.parent_id``（根为 ``None``）；
    会话 id 与两个 tick 同时放进 ``attrs``，因为顶层没有它们的位置 —— 而"这条
    轨迹属于哪个会话、什么时候开始"是离线聚合要回答的头两个问题。
    """
    attrs = dict(span.attrs)
    attrs["ctxlattice.session_id"] = span.session_id
    attrs["ctxlattice.start_tick"] = span.start_tick
    attrs["ctxlattice.end_tick"] = span.end_tick
    return {
        "trace_id": derive_trace_id(span.session_id),
        "span_id": span.id,
        "parent_span_id": span.parent_id,
        "name": span.name,
        "kind": span.kind,
        "start_tick": span.start_tick,
        "end_tick": span.end_tick,
        "status": span.status,
        "tokens_in": span.tokens_in,
        "tokens_out": span.tokens_out,
        "cost_micros": span.cost_micros,
        "attrs": attrs,
    }


# ---------------------------------------------------------------------------
# 小工具
# ---------------------------------------------------------------------------
def _clip(detail: str, limit: int = 200) -> str:
    """控制字符转义 + 截断到 ``limit`` 字符。

    为什么不复用 ``degrade.sanitize``：那个模块会连带把 ``assembler`` /
    ``policy`` 拖进本模块的 import 闭包，而轨迹层**不得**碰装配侧任何东西
    （一旦能拿到 ``assemble``，'顺手在这里装配一下'就只有一步之遥）。
    二十行换一条结构上的禁令，值得。
    """
    table = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}
    out: list[str] = []
    for char in detail:
        if char in table:
            out.append(table[char])
        elif ord(char) < 32 or ord(char) == 127:
            out.append("\\x%02x" % ord(char))
        else:
            out.append(char)
    text = "".join(out)
    return text if len(text) <= limit else text[:limit - 1] + "…"


# ---------------------------------------------------------------------------
# 观测三出口之一：落地率
# ---------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class RecorderStats:
    """``Recorder`` 的记账。**只回答"落了多少"**，不回答"树长什么样"。

    ``written`` 是**成功落地的 span 事件数**（进入一次 = 1，收尾一次 = 1），
    不是"span 个数"；``dropped`` 是没能落地的事件数。一次**进入**失败只记 1 次
    （库里既然没有那一行，收尾就不再发 UPDATE，也不重复计数 —— 否则同一个故障
    会被数两遍，"落地率"这个指标就没法读）。``last_error`` 是最后一次失败的原因
    （已净化，≤200 字）。
    """

    written: int
    dropped: int
    last_error: str | None


# ---------------------------------------------------------------------------
# 上下文管理器
# ---------------------------------------------------------------------------
class SpanHandle:
    """``Recorder.span()`` 的返回值：**开张后**能改的三样东西都在这里，收尾由它负责。

    为什么开张不在 ``__enter__``：``parent_id`` 由 Recorder 的内部栈决定，而栈要
    在"进入"这一刻定下来才有树的形状。把开张放在 ``span()`` 里让整件事只有一个
    时刻（调用即进入），"孤儿子"因此在 API 层不可表达。

    可改的三样（都只影响**这一条** span，收尾时一次写回）：

    * ``attrs`` —— 直接改这个 dict（``with rec.span(...) as s: s.attrs["k"] = 1``）；
    * ``set_status(status)`` —— 结论（``ok`` / ``error`` / ``policy_denied`` …）；
    * ``span`` / ``id`` —— 只读视图，给调用方记账用。
    """

    __slots__ = ("_attrs", "_closed", "_landed", "_recorder", "_span", "_status")

    def __init__(self, recorder: "Recorder") -> None:
        self._recorder = recorder
        self._span: Span | None = None
        self._status: str | None = None
        self._closed = False
        #: 这条 span 的 attrs，**同一份 dict 也挂在 ``Span.attrs`` 上**。所以块体里
        #: 就地改它能同时被三处看到：``to_json()``（镜像）、收尾时写回库的那一列、
        #: 以及 ``handle.span.attrs``。进入彻底失败时它仍然是个可写的 dict（块体
        #: 必须照常执行），但**不会被持久化** —— 那一条 span 根本没落库。
        self._attrs: dict[str, object] = {}
        #: 进入时那一行**有没有真的落地**。没有的话收尾时库里没有行可改，
        #: 于是不再记一次"丢失"—— 一次进入失败只该被计数一次（否则 dropped
        #: 会把同一个故障数两遍，"落地率"这个指标就没法读了）。
        self._landed = False

    # -- 读 ---------------------------------------------------------------
    @property
    def span(self) -> Span | None:
        """``span`` 本身。收尾之后它就是**已收尾**的那一份（``end_tick``/``status`` 齐）。"""
        return self._span

    @property
    def id(self) -> str | None:
        return None if self._span is None else self._span.id

    @property
    def attrs(self) -> dict[str, object]:
        """这条 span 的开放属性集，**可变**：``s.attrs["exit_code"] = 1``。

        为什么是就地可变而不是 ``set_attr()``：属性是开放集（工具名 / 命令 / 退出码 /
        哪条预算触顶…），调用方在块体里往往一次要知道好几条，而一个 dict 比五个
        setter 更难写错。代价是它**不是不可变对象** —— 所以它只在收尾时整列写回一次，
        中途不产生任何写事务。

        两种时态：

        * **收尾之前** —— 它与 ``handle.span.attrs``、与内存镜像共享同一份 dict，
          改它三处都能看到（收尾后会落库）；
        * **收尾之后** —— 它是一份**脱钩的副本**：改它不落库、也不改镜像
          （``to_json()`` 不会因为事后的写入而变化）。"我试图记录的那棵树"是收尾
          那一刻拍的快照，不该被事后补刀。
        """
        return self._attrs

    # -- 显式收尾状态 -----------------------------------------------------
    def set_status(self, status: str) -> "SpanHandle":
        """指定收尾状态（默认按块体是否抛异常判 ``ok`` / ``error``）。

        未知取值 → ``LatticeError``（这是**调用方的参数错误**，A4 的分界：
        显式 API 按签名抛）。若改成"悄悄交给存储层拒"，一次手误的 ``status``
        会让整条结论被丢弃 —— 而那正是"最该被发现的字段写坏"。
        """
        if status not in SPAN_STATUSES:
            raise LatticeError(
                "span 状态 %r 不在白名单内（允许 %s）。"
                "白名单的唯一真相是 DDL 的 CHECK，这里提前拦是为了不让一次手误"
                "变成一条静默丢弃的结论" % (status, list(SPAN_STATUSES)))
        self._status = status
        return self

    # -- 上下文协议 -------------------------------------------------------
    def __enter__(self) -> "SpanHandle":
        return self

    def __exit__(self, et, ev, tb) -> bool:
        self._recorder._close(self, et)
        # ★ 必须返回 False：返回 True 会把块体里的业务异常一起吞掉，
        # 于是"工具调用抛了"这件事在调用方那里凭空消失，而轨迹上记着 error。
        return False


# ---------------------------------------------------------------------------
# Recorder
# ---------------------------------------------------------------------------
class Recorder:
    """一个会话的 span 记录器。**只写不判，永不抛**。

    构造期**按签名抛**（A4）：``store`` 类型不对、``session_id`` 空串、缺 ``clock``
    都是配置错误，必须当场大声失败 —— 静默降级会让"参数配错了"伪装成"运行正常"，
    而它要到报告出来才以"轨迹是空的"的形式出现。

    ``store=None`` 是**纯内存镜像模式**（bench 用）：树只活在 ``to_json()`` 里，
    一次 IO 都不做。因为没有 IO，"写失败"这条路不存在 —— 只有构造参数本身坏掉
    （``attrs`` 不是映射之类）才会落下一条 ``dropped``。

    写形态（STORE-SCHEMA 第三节）：进入时 INSERT（``status='unclosed'``、
    ``end_tick`` NULL），退出时 UPDATE 收尾；父先子后由外键强制。**每 span 事件
    一个独立写事务**，不与 turn 的写合事务 —— 合了之后一次 span 写失败会连带
    把这一轮的正文写回滚掉，而正文与轨迹的可用性没有任何关系。
    """

    def __init__(
        self,
        *,
        store: StorePort | None = None,
        session_id: str,
        clock: ClockPort | None = None,
    ) -> None:
        if not isinstance(session_id, str) or not session_id:
            raise LatticeError(
                "Recorder 的 session_id 必须是非空字符串，实测 %r（轨迹靠 session_id "
                "挂在外键下；空串会让所有会话的 trace_id 挤成同一个值）" % (session_id,))
        if clock is None:
            # ★ 不给缺省 SystemClock：那会让第一次运行就拿到**不可重放**的轨迹，
            # 而且不报错 —— 报告里的时间线看起来完全正常，只是两次跑不一样。
            raise LatticeError(
                "Recorder 必须显式给出 clock（逻辑钟优先）。缺省一个墙钟会让"
                "「同一调用序列 → 同一轨迹」这条前提静默失效")
        if not callable(getattr(clock, "now_tick", None)):
            raise LatticeError(
                "Recorder 的 clock 必须提供 now_tick()，实测 %s" % type(clock).__name__)
        if store is not None and not callable(getattr(store, "begin", None)):
            raise LatticeError(
                "Recorder 的 store 必须是 StorePort（提供 begin(write=...)），实测 %s"
                % type(store).__name__)

        self._store = store
        self._session_id = session_id
        #: 宿主时钟。本层**只读**它（进入/收尾各一次），一次都不 advance ——
        #: 所以"开了几个 span"与这个钟的读数无关（A7 的时钟版），而 span 的 tick
        #: 与 ``event.at_tick`` 天然同源（同一个 ``now_tick()``）。
        self._clock: ClockPort = clock
        self._stack: list[Span] = []        # 开着的 span（父由栈顶决定）
        self._mirror: list[Span] = []       # 插入序 = DFS 进入序
        self._seq = 0
        self._written = 0
        self._dropped = 0
        self._last_error: str | None = None

    # -- 记录 -------------------------------------------------------------
    def span(
        self,
        kind: str,
        *,
        name: str,
        tokens_in: int | None = None,
        tokens_out: int | None = None,
        cost_micros: int | None = None,
        attrs: Mapping[str, object] | None = None,
    ) -> SpanHandle:
        """*进入*一个 span，返回只负责收尾的 handle（务必与 ``with`` 合用）。

        **不接受 ``parent=`` 参数**：父恒为"当前栈顶"，于是"孤儿子"在 API 层
        不可表达 —— 它不是靠调用方自觉，而是没有那个入口。

        整个进入过程 fail-open：``kind`` 拼错、``name`` 超长这类写入失败只让
        ``stats().dropped`` +1（原因进 ``last_error``），**块体照常执行**。
        """
        handle = SpanHandle(self)
        try:
            self._open(handle, kind=kind, name=name, tokens_in=tokens_in,
                       tokens_out=tokens_out, cost_micros=cost_micros, attrs=attrs)
        except Exception as exc:            # noqa: BLE001 - 只捕 Exception，见下
            # 录不下不能拖垮业务：轨迹是旁路，块体必须照跑。
            # 只捕 Exception：KeyboardInterrupt / SystemExit 必须穿透。
            self._note_dropped(exc)
        return handle

    # -- 供外部读的：注入的那个钟 --------------------------------------
    @property
    def clock(self) -> ClockPort:
        """**注入的那个**钟（只读视图，同一实例）。

        一步一环的调用方要"和轨迹同源"的钟时会读它。本层**不推进**它：一棵树写完后
        它的读数与构造时可能相同（逻辑钟没人推）也可能前进（墙钟自己走），
        但**与开了几个 span 无关**。

        注意：想用 ``max_ticks`` 这类时间预算，这个钟必须**自己会走**：墙钟天然会走，
        逻辑钟要由调用方 ``advance``（本层不会替你推，也不复制它）。
        """
        return self._clock

    # -- 出口 1：我试图记录的那棵树 ---------------------------------------
    def to_json(self, session_id: str | None = None) -> str:
        """整棵树的 JSON（``{"trace_id": <32hex>, "spans": [...]}``）。

        从**内存镜像按插入序**输出，不从库里取：``read_spans`` 的排序是
        ``(start_tick, rowid)``，而这里要的是"我按什么顺序进入的这些 span"。
        两者在健康的库里恰好一致，在写失败过之后就不一致了 —— 那时只有镜像
        说得出"我本来想记什么"。

        ``session_id`` 只用来防手误（跨会话取同一份 ``to_json`` 是没有意义的
        操作），不一致即 ``ValueError``。
        """
        if session_id is not None and session_id != self._session_id:
            raise ValueError(
                "to_json(session_id=%r) 与 Recorder 的会话 %r 不一致：一棵树只属于"
                "一条 trace，跨会话取同一份 JSON 没有定义过语义"
                % (session_id, self._session_id))
        document = {
            "trace_id": derive_trace_id(self._session_id),
            "spans": [to_otlp_fields(item) for item in self._mirror],
        }
        return json.dumps(document, sort_keys=True, ensure_ascii=False,
                          separators=(",", ":"))

    # -- 出口 2：落地率 ---------------------------------------------------
    def stats(self) -> RecorderStats:
        return RecorderStats(written=self._written, dropped=self._dropped,
                             last_error=self._last_error)

    # -- 内部：进入 / 收尾 ------------------------------------------------
    def _open(
        self,
        handle: SpanHandle,
        *,
        kind: str,
        name: str,
        tokens_in: int | None,
        tokens_out: int | None,
        cost_micros: int | None,
        attrs: Mapping[str, object] | None,
    ) -> None:
        parent_id = self._stack[-1].id if self._stack else None
        start_tick = int(self._clock.now_tick())
        # attrs 的那一份 dict 同时挂在 handle 与 Span 上：块体里改 handle.attrs
        # 就是改这条 span 的属性（收尾时整列写回），不需要第二处同步。
        attrs_dict = dict(attrs) if attrs is not None else {}
        # ★ 进入序写进 attrs：宿主钟的分辨率可能是 0（逻辑钟没人推进时一棵树的
        # tick 全相等），那时"谁先发芽"只能靠**序号**保住。它完全确定
        # （同调用序列 → 同序号），所以不影响可重放。
        #
        # 这个键**无条件覆盖**调用方传进来的值：它是库注入的身份字段，不是开放属性。
        # 允许调用方写 ``attrs={"ctxlattice.span_seq": 99}`` 才叫伪造树的顺序 ——
        # 一旦能覆盖，``span_seq`` 就只是一个"调用方说了算"的普通键，顺序信息没了。
        attrs_dict["ctxlattice.span_seq"] = self._seq
        handle._attrs = attrs_dict
        span = Span(
            id=derive_span_id(session_id=self._session_id, parent_id=parent_id,
                              kind=kind, name=name, start_tick=start_tick,
                              seq=self._seq),
            session_id=self._session_id,
            kind=kind,
            name=name,
            start_tick=start_tick,
            status="unclosed",
            parent_id=parent_id,
            tokens_in=tokens_in,
            tokens_out=tokens_out,
            cost_micros=cost_micros,
            attrs=attrs_dict,
        )
        # 序号在**派生之后**才 +1：写失败也要前进，否则"下一次同类 span"会拿到
        # 同一个 id，而 put_span 在 id 上幂等 —— 库里会静默少一条。
        self._seq += 1
        # 镜像与栈**先**入账：块体开始执行之前，这棵树在"我试图记录的那棵树"里
        # 就已经存在了。写失败只是"没能落地"，不是"没发生过"。
        self._mirror.append(span)
        self._stack.append(span)
        handle._span = span
        handle._landed = self._write_enter(span)

    def _write_enter(self, span: Span) -> bool:
        """进入的那一次写事务。成功返回 True（= 这一行真的在库里了）。"""
        if self._store is None:
            self._written += 1              # 纯内存镜像：没有 IO，就没有 IO 失败
            return True
        with self._store.begin(write=True) as txn:
            txn.put_span(span)
            txn.commit()
        self._written += 1
        return True

    def _close(self, handle: SpanHandle, exc_type) -> None:
        """收尾：UPDATE 一行。整段 fail-open，且**绝不**返回 True（见 ``__exit__``）。"""
        span = handle._span
        if span is None or handle._closed:
            # 进入就失败（连 Span 都没构造出来）→ 这里没有事件可发，不重复计数。
            return
        handle._closed = True
        try:
            end_tick = int(self._clock.now_tick())      # 收尾同样只读宿主钟
            status = handle._status or ("error" if exc_type is not None else "ok")
            closed = replace(span, end_tick=end_tick, status=status)
        except Exception as exc:            # noqa: BLE001
            self._note_dropped(exc)
            self._detach(span)
            return
        try:
            if not handle._landed:
                # 进入就没落地（写失败 / 存储层拒绝）：库里没有行可收尾，
                # 于是**不发**这条 UPDATE，也不再记一次丢失。一次进入失败只算一次。
                pass
            elif self._store is None:
                self._written += 1
            else:
                with self._store.begin(write=True) as txn:
                    # attrs 整列写回：块体里可能改过 ``handle.attrs``，而
                    # ``close_span(attrs=...)`` 的契约就是**整列替换**（不做合并 ——
                    # 合并要先读后写，在并发收尾下就是丢更新）。不传的话只有
                    # MemoryStore 会"看起来"生效（它存的是同一个 dict），SQLite 侧
                    # 仍是进入时那一版 —— 两个后端就此分叉，且不报错。
                    rowcount = txn.close_span(closed.id, end_tick=end_tick,
                                              status=status, attrs=closed.attrs)
                    txn.commit()
                if rowcount == 0:
                    # 行曾经落地但现在不在表里（会话级 CASCADE / 外部删除）：
                    # 契约是**不补插、不抛**，由调用方记账。补插会把"父写失败"
                    # 伪造成"子树完整"。
                    self._dropped += 1
                else:
                    self._written += 1
        except Exception as exc:            # noqa: BLE001
            self._note_dropped(exc)
        finally:
            # 镜像与栈无论写没写成都必须收尾：否则下一次 ``span()`` 会把新 span
            # 挂到一个早已结束的父下面（那棵树读起来完全正常，只是层级错了）。
            #
            # ★ 收尾这一刻把 attrs **切出去**：镜像拿一份、handle 拿另一份，两者都是
            # 收尾时的快照。此前 handle 与 Span 共用同一个 dict（块体里好改），但退出
            # 之后再改 ``s.attrs[...]`` 若能改到镜像，"我试图记录的那棵树"就会随时间
            # 变化 —— 两次 ``to_json()`` 不等，而库里一个字都没变（写回只发生在收尾那
            # 一次）。那样的分叉只会在"有人事后补一笔"时出现，最难查。
            snapshot = dict(closed.attrs)
            handle._span = replace(closed, attrs=dict(snapshot))
            handle._attrs = handle._span.attrs      # 两者仍是同一份（保持既有不变式）
            self._replace_in_mirror(replace(closed, attrs=snapshot))
            self._detach(span)

    def _replace_in_mirror(self, span: Span) -> None:
        for index, existing in enumerate(self._mirror):
            if existing.id == span.id:
                self._mirror[index] = span
                return

    def _detach(self, span: Span) -> None:
        for index in range(len(self._stack) - 1, -1, -1):
            if self._stack[index].id == span.id:
                del self._stack[index]
                return

    def _note_dropped(self, exc: BaseException) -> None:
        self._dropped += 1
        self._last_error = _clip("%s: %s" % (type(exc).__name__, exc))


__all__ = [
    "OTLP_FIELDS",
    "Recorder",
    "RecorderStats",
    "SpanHandle",
    "derive_span_id",
    "derive_trace_id",
    "to_otlp_fields",
]
