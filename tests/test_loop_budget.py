# -*- coding: utf-8 -*-
"""工具循环的三重预算与 fail-open。

三条预算各有各的失效形状，而且**都是"跑完看着正常"**：

* 步数不肯停 → 一次调用烧掉几千 token，最后返回一个"看起来像答案"的东西；
* 逻辑时间读了墙钟或读了 span 表 → 同一份 transcript 两次跑的预算判定不同，
  而报告里只是"这次多跑了两步"；
* token 预算"压不动就另造一份全量历史 payload" → 那一份会把本轮用户消息
  **重复一次**，字节变了而类型没错，属于假数据。

每条用例都配分辨率控制：把预算调大必须换一个结论，否则"按预算停"是被别的
原因（比如 llm 自己退出）凑出来的。
"""

from __future__ import annotations

import os
import sys
import unittest
from contextlib import nullcontext

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import (  # noqa: E402
    AgentLoop,
    Budget,
    MemoryStore,
    Policy,
    Recorder,
    Session,
    StopReason,
)
from ctxlattice.clock import FrozenClock, LogicalClock  # noqa: E402
from ctxlattice.errors import LatticeError, StoreIOError  # noqa: E402

SYSTEM = "你是后端架构师。\n只输出结论。\n"


def policy() -> Policy:
    return Policy(compact_interval=3, verbatim_keep=2, budget_tokens=4000)


def make_session(store_id: str = "loop"):
    store = MemoryStore(store_id=store_id, session_id="s1", top_text="把 C1 做完")
    return store, Session.open(store=store, policy=policy(), system=SYSTEM)


def tool_forever(name: str = "read_file"):
    """永远要求调用同一个工具的 llm：只有步数预算能让它停。"""
    return lambda payload: {"text": "", "tool_calls": [{"name": name, "args": "a.py"}]}


def final_after(replies):
    """按顺序吐出给定的回复；吐完就一直给最终答案。"""
    queue = list(replies)

    def llm(payload):
        return queue.pop(0) if queue else "完成：主色是靛蓝。"

    return llm


class _SpySession:
    """把真 Session 包一层，只 spy ``force_compact`` 的调用次数（其余原样转发）。"""

    def __init__(self, session: Session, *, compaction_result=None) -> None:
        self._session = session
        self.force_compact_calls = 0
        self._result = compaction_result

    def send(self, text: str):
        return self._session.send(text)

    def observe(self, text: str):
        return self._session.observe(text)

    def force_compact(self, *, reason: str = "manual"):
        self.force_compact_calls += 1
        if self._result is _RAISE_NONE:
            return None
        return self._session.force_compact(reason=reason)


_RAISE_NONE = object()


class _TickingLogicalClock(LogicalClock):
    """每次 ``now_tick()`` 自己前进 1 的逻辑钟。

    ``LogicalClock`` 平时只由 ``Recorder`` 在记 span 时推进。本用例要验的是
    "**loop 的时间预算只看自己的钟**"，所以给它一个会自动走的子类，把"谁推进这个
    钟"这个变量从判据里摘出去 —— 否则分不清是"预算按钟停了"还是"记录器恰好推了"。
    """

    def now_tick(self) -> int:
        tick = super().now_tick()
        self.advance(1)
        return tick


class _FrozenTickRecorder:
    """假记录器：span 一律空上下文，且它自己的钟**永不前进**。

    如果 loop 的时间预算去读记录器的 tick（或去读 span 表），这里永远看不到
    时间流逝 → 一定会跑到步数上限。本用例要求它按 ``clock`` 停，所以这条就是
    "时间预算不读观测层"的证据。
    """

    def __init__(self) -> None:
        self.clock = FrozenClock(tick=0)

    def span(self, kind: str, **kwargs):
        return nullcontext()


class _FailFirstWrite(MemoryStore):
    """第 1 次写事务就抛 ``StoreIOError``：模拟"一开始盘就满了"。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.write_begins = 0

    def begin(self, *, write: bool = False):
        if write:
            self.write_begins += 1
            if self.write_begins == 1:
                raise StoreIOError("磁盘已满（模拟）", errno=28)
        return super().begin(write=write)


class TestLoopStepBudget(unittest.TestCase):
    def test_step_budget_stops_the_loop(self):
        store, session = make_session()
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        loop = AgentLoop(session=session, llm=tool_forever(), tools={"read_file": lambda a: "ok"},
                         budget=Budget(max_steps=3), recorder=rec)
        result = loop.run("把 render 的缩进改一下")
        session.close()

        self.assertEqual(result.stop_reason, StopReason.BUDGET_EXHAUSTED)
        self.assertEqual(len(result.steps), 3, "max_steps=3 应当恰好跑 3 步")
        self.assertEqual([step.index for step in result.steps], [1, 2, 3])
        self.assertEqual([step.tool_names for step in result.steps],
                         [("read_file",)] * 3)
        self.assertIn("步数", result.detail or "")

        spans = store.read_spans("s1")
        self.assertEqual([s.kind for s in spans].count("turn"), 3,
                         "span 树里的 turn 数必须等于步数")
        self.assertEqual([s.kind for s in spans].count("tool_call"), 3)

    def test_raising_the_step_budget_changes_the_outcome(self):
        """分辨率控制：同一份 llm，把 max_steps 调大必须跑更多步。"""
        _store, session = make_session("loop2")
        loop = AgentLoop(session=session, llm=tool_forever(),
                         tools={"read_file": lambda a: "ok"}, budget=Budget(max_steps=5))
        result = loop.run("再跑几步")
        session.close()
        self.assertEqual(len(result.steps), 5)
        self.assertEqual(result.stop_reason, StopReason.BUDGET_EXHAUSTED)


class TestLoopTimeBudget(unittest.TestCase):
    def test_time_budget_uses_its_own_clock_not_the_span_table(self):
        """recorder 的 tick 永不前进，loop 仍然按自己的逻辑钟停。"""
        _store, session = make_session("loop3")
        loop = AgentLoop(session=session, llm=tool_forever(),
                         tools={"read_file": lambda a: "ok"},
                         budget=Budget(max_steps=20, max_ticks=2),
                         recorder=_FrozenTickRecorder(), clock=_TickingLogicalClock())
        result = loop.run("让时间预算触发")
        session.close()

        self.assertEqual(result.stop_reason, StopReason.BUDGET_EXHAUSTED)
        self.assertLess(len(result.steps), 20,
                        "时间预算没有触发：loop 读的是观测层的 tick 或表里的 tick")
        # t0=0，第 1 步不判时间；第 2、3 步的 spent 是 1、2（都 ≤ max_ticks=2）；
        # 第 4 步 spent=3 > 2 才停 —— 所以恰好跑满 3 步。
        self.assertEqual(len(result.steps), 3, "max_ticks=2 且钟每次 +1 → 应停在 3 步")
        self.assertIn("逻辑时间", result.detail or "")

    def test_raising_the_tick_budget_runs_to_the_step_budget(self):
        """分辨率控制：同一配置把 max_ticks 调大，必须改为按步数停。"""
        _store, session = make_session("loop4")
        loop = AgentLoop(session=session, llm=tool_forever(),
                         tools={"read_file": lambda a: "ok"},
                         budget=Budget(max_steps=3, max_ticks=10_000),
                         recorder=_FrozenTickRecorder(), clock=_TickingLogicalClock())
        result = loop.run("让步数预算触发")
        session.close()
        self.assertEqual(len(result.steps), 3)
        self.assertIn("步数", result.detail or "")

    def test_max_ticks_without_a_clock_is_a_construction_error(self):
        """没有钟就不许开时间预算 —— 否则"永不触发"看起来和"没超"一模一样。"""
        _store, session = make_session("loop5")
        with self.assertRaises(LatticeError):
            AgentLoop(session=session, llm=tool_forever(), tools={},
                      budget=Budget(max_ticks=3))
        session.close()

    def test_borrowed_clock_never_moves_so_ticks_do_not_fire(self):
        """从 ``recorder`` 借钟：能构造（不抛），但那个钟不会自己走 → 时间预算不触发。

        这条就是 A7 的时钟版在 loop 侧的证据：**Recorder 不推进宿主钟**，所以
        "开三个 span"不会消费三格预算 —— 少观测也一样跑满步数上界。
        """
        store, session = make_session("loop10")
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        result = AgentLoop(session=session, llm=tool_forever(),
                           tools={"read_file": lambda a: "ok"},
                           budget=Budget(max_steps=5, max_ticks=6),
                           recorder=rec).run("借来的钟不会走")
        session.close()

        self.assertEqual(result.stop_reason, StopReason.BUDGET_EXHAUSTED)
        self.assertEqual(len(result.steps), 5, "钟没走，时间预算不该触发")
        self.assertIn("步数", result.detail or "")
        self.assertEqual(rec.clock.now_tick(), 0, "宿主钟被推进了：观测在改控制流")

    def test_recorder_does_not_change_the_loop_at_all(self):
        """★ 只写不判的直接证据：同一 clock、同一序列，**带与不带 recorder 完全相同**。

        修复前（Recorder 推进宿主钟）这里是 3 步 vs 20 步、clock 9 vs 0 ——
        也就是"多开几个观测点就换了结论"（A7 的时钟版）。现在两臂都是 20 步、
        宿主钟都停在 0（Recorder 只读它，一次都不 advance）。
        """
        steps: list[int] = []
        ticks: list[int] = []
        clock = LogicalClock()          # ★ 两臂用**同一个** clock 实例
        for with_recorder in (False, True):
            store, session = make_session("loop11")
            rec = (Recorder(store=store, session_id="s1", clock=clock)
                   if with_recorder else None)
            result = AgentLoop(session=session, llm=tool_forever(),
                               tools={"read_file": lambda a: "ok"},
                               budget=Budget(max_steps=20, max_ticks=6),
                               recorder=rec, clock=clock).run("同一序列，两种观测配置")
            session.close()
            steps.append(len(result.steps))
            ticks.append(clock.now_tick())

        self.assertEqual(steps[0], steps[1],
                         "带 recorder 与不带 recorder 的步数不同（%d vs %d）："
                         "观测层改变了控制流" % (steps[0], steps[1]))
        self.assertEqual(steps, [20, 20], "两组都应当跑满 max_steps=20")
        self.assertEqual(ticks, [0, 0],
                         "宿主钟被推动了（%r）：Recorder 只许读它" % (ticks,))


class TestLoopTokenBudget(unittest.TestCase):
    def test_token_budget_triggers_one_compaction(self):
        store, session = make_session("loop6")
        # 键树先有内容，压缩才**做得动** —— 空库上边界会被 F9 放弃
        # （empty_store_no_compact），那时"没压缩"是对的，测不出 token 预算。
        session.attribute(["T 品牌定位", "  P 视觉风格", "    R 主色用靛蓝  [约束]"])
        spy = _SpySession(session)
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        loop = AgentLoop(session=spy, llm=final_after([]), tools={},
                         budget=Budget(max_steps=2, max_tokens=1), recorder=rec)
        result = loop.run("token 预算必须触发一次压缩")
        session.close()

        self.assertEqual(spy.force_compact_calls, 1, "token 超预算应当主动压一次")
        self.assertEqual(result.stop_reason, StopReason.FINAL)
        self.assertTrue(result.steps[0].compressed, "这一步应当记成 compressed")
        self.assertFalse(result.steps[0].degraded,
                         "压缩成功就不该标降级（这一步仍在设计路径上）")
        kinds = [s.kind for s in store.read_spans("s1")]
        self.assertIn("compaction", kinds, "压缩必须留下一条 compaction span")

    def test_failed_compaction_only_changes_metadata_not_bytes(self):
        """压不动时不另造 payload：字节与"不设 token 预算"的那次**逐字节相同**。"""
        plain_store, plain_session = make_session("loop7")
        baseline = AgentLoop(session=plain_session, llm=final_after([]), tools={},
                             budget=Budget(max_steps=2)).run("压不动的那一轮")
        plain_session.close()

        store, session = make_session("loop7")
        spy = _SpySession(session, compaction_result=_RAISE_NONE)   # 压缩恒失败
        result = AgentLoop(session=spy, llm=final_after([]), tools={},
                           budget=Budget(max_steps=2, max_tokens=1)).run("压不动的那一轮")
        session.close()

        self.assertEqual(spy.force_compact_calls, 1)
        self.assertTrue(result.degraded, "压缩做不动 → LoopResult.degraded 必须为 True")
        self.assertEqual(result.payload.degrade_reason, "budget_overflow")
        self.assertEqual(result.payload.to_bytes(), baseline.payload.to_bytes(),
                         "压缩失败改了 payload 的字节：这一定是另造了一份全量历史 payload"
                         "（那会把本轮用户消息重复一次）")
        self.assertEqual(result.payload.sha16, baseline.payload.sha16)


class TestLoopImportDiscipline(unittest.TestCase):
    def test_loop_imports_only_the_allowed_modules(self):
        """``loop`` 的运行期 import 必须落在给定集合里。

        ``span`` 不在那个集合里**不是笔误**：轨迹是可选的旁路，loop 用鸭子类型拿
        记录器（``recorder.span(...)``），所以它连 import 都不需要 —— 没有轨迹层的
        环境里 loop 照样跑完。而 ``session`` 只许出现在 ``if TYPE_CHECKING:`` 里：
        运行期依赖它等于把"循环"和"会话"焊死，两个模块就没法单独用了。

        用 AST 而不是 grep：本文件的注释里就写着 ``time.time()``，
        正则会被自己骗到。
        """
        import ast

        allowed = {"__future__", "contextlib", "dataclasses", "enum", "typing",
                   ".errors", ".model", ".policy"}
        path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                            "ctxlattice", "loop.py")
        with open(path, "r", encoding="utf-8") as handle:
            tree = ast.parse(handle.read(), filename=path)

        type_checking_lines: set[int] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.If) and isinstance(node.test, ast.Name) \
                    and node.test.id == "TYPE_CHECKING":
                for child in node.body:
                    for item in ast.walk(child):
                        type_checking_lines.add(getattr(item, "lineno", -1))

        runtime: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                runtime.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.lineno not in type_checking_lines:
                runtime.add(("." * node.level) + (node.module or ""))
        self.assertEqual(sorted(runtime - allowed), [],
                         "loop.py 出现了集合外的运行期 import：%s" % sorted(runtime - allowed))
        self.assertNotIn(".session", runtime,
                         "session 是类型标注用的，不许成为运行期依赖")
    def test_broken_recorder_does_not_change_the_loop(self):
        _s1, plain_session = make_session("loop8")
        plain = AgentLoop(session=plain_session, llm=tool_forever(),
                          tools={"read_file": lambda a: "ok"}, budget=Budget(max_steps=3))
        plain_result = plain.run("没有 recorder 也要跑完")
        plain_session.close()

        broken_store = _FailFirstWrite(store_id="loop8", session_id="s1",
                                       top_text="把 C1 做完")
        session = Session.open(store=broken_store, policy=policy(), system=SYSTEM)
        rec = Recorder(store=broken_store, session_id="s1", clock=LogicalClock())
        result = AgentLoop(session=session, llm=tool_forever(),
                           tools={"read_file": lambda a: "ok"},
                           budget=Budget(max_steps=3), recorder=rec).run("没有 recorder 也要跑完")
        session.close()

        self.assertEqual(len(result.steps), len(plain_result.steps),
                         "轨迹写失败改变了循环的步数：观测层漏进了控制流")
        self.assertEqual(result.stop_reason, plain_result.stop_reason)
        self.assertGreaterEqual(rec.stats().dropped, 1, "注入的失败没有生效")

    def test_same_sequence_replays_byte_identical_tree(self):
        """同一序列 + 两个 ``LogicalClock`` 跑两遍 → ``to_json`` 两次相同。"""
        outputs = []
        for _ in range(2):
            _store, session = make_session("loop9")
            rec = Recorder(session_id="s1", clock=LogicalClock())     # 纯内存镜像
            AgentLoop(session=session, llm=tool_forever(),
                      tools={"read_file": lambda a: "ok"},
                      budget=Budget(max_steps=3), recorder=rec).run("同一序列")
            session.close()
            outputs.append(rec.to_json())
        self.assertEqual(outputs[0], outputs[1],
                         "同一调用序列产出了不同的轨迹字节：id 或 tick 里有非派生量")


if __name__ == "__main__":
    unittest.main(verbosity=2)
