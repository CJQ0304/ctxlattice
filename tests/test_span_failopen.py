# -*- coding: utf-8 -*-
"""fail-open：轨迹写不进去**不得**影响对话。

fail-open 的位置在 ``Recorder`` 内部（不是 ``Session.send`` 的兜底）：一次 span 写
失败只该让 ``stats().dropped`` +1，块体照常执行、业务异常照常穿出、payload 一个
字节都不变。三条断言各防一种"看起来兜住了"的写法：

1. 块体照常执行 + 失败**隔离**（``written == 3`` 与 ``dropped == 1`` 同时断言：只断
   ``dropped`` 在"第一次失败后全丢"的实现上照样绿）；
2. ``__exit__`` 必须返回 False —— 返回 True 会把块体里的 ``ValueError`` 一起吞掉，
   于是"工具报错了"这件事在调用方那里凭空消失，而轨迹上记着 ``error``；
3. ``Session.send()`` 不抛，且 payload 与**没有 span 的运行**逐字节相同。
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import MemoryStore, Policy, Recorder, Session  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402
from ctxlattice.errors import StoreIOError  # noqa: E402

SYSTEM = "你是后端架构师。\n只输出结论。\n"


class _FailNthBegin(MemoryStore):
    """第 ``fail_at`` 次 ``begin(write=True)`` 抛 ``StoreIOError``，其余一切正常。

    为什么只炸一次：这正是磁盘抖动 / 锁等待超时的形状 —— 它不该让此后的每一次
    写入都跟着失败。"一次失败后全丢"的实现会把 ``dropped`` 从 1 变成 4，而
    调用方看到的 ``written`` 却还是 3 以下的任何值。
    """

    def __init__(self, *, fail_at: int = 2, **kwargs) -> None:
        super().__init__(**kwargs)
        self._fail_at = fail_at
        self.write_begins = 0

    def begin(self, *, write: bool = False):
        if write:
            self.write_begins += 1
            if self.write_begins == self._fail_at:
                raise StoreIOError("磁盘已满（模拟）", errno=28)
        return super().begin(write=write)


class TestSpanFailOpen(unittest.TestCase):
    def test_one_failed_write_does_not_stop_the_rest(self):
        store = _FailNthBegin(fail_at=2, store_id="fo", session_id="s1")
        store.open()
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())

        executed: list[str] = []
        with rec.span("turn", name="第 1 轮"):
            executed.append("a")          # 进入成功，收尾失败（第 2 次写事务）
        with rec.span("turn", name="第 2 轮"):
            executed.append("b")          # 进入与收尾都成功

        self.assertEqual(executed, ["a", "b"], "写失败让块体没执行：轨迹拖垮了业务")
        stats = rec.stats()
        self.assertEqual(stats.written, 3,
                         "落地事件数不对：两次进入 + 一次收尾成功，应为 3，实测 %d"
                         % stats.written)
        self.assertEqual(stats.dropped, 1,
                         "失败没有被隔离：应只丢 1 个事件（实测 %d）—— "
                         "若实现是「第一次失败后全丢」，这里会是 4" % stats.dropped)
        self.assertIsNotNone(stats.last_error)
        self.assertLessEqual(len(stats.last_error), 200,
                            "last_error 超过 200 字：它会进报告与日志")
        self.assertIn("StoreIOError", stats.last_error)
        # 落地了的行仍然读得出来：第 1 轮停在 unclosed（收尾没写进去），第 2 轮完整。
        spans = store.read_spans("s1")
        self.assertEqual([span.status for span in spans], ["unclosed", "ok"])

    def test_business_exception_passes_through(self):
        """``__exit__`` 返回 False：块体里的异常必须原样穿出。"""
        rec = Recorder(session_id="s1", clock=LogicalClock())
        with self.assertRaises(ValueError):
            with rec.span("tool_call", name="read_file"):
                raise ValueError("业务异常必须穿出")
        # 记一笔 error 状态是**附带**结果，不是把异常吞掉的理由。
        self.assertIn('"status":"error"', rec.to_json())
        self.assertEqual(rec.stats().dropped, 0)

    def test_session_send_is_untouched_by_a_broken_recorder(self):
        """``send()`` 不抛，且 payload 与"完全没有 span"的运行逐字节相同。"""
        def drive(session: Session, rec: Recorder | None) -> list[bytes]:
            out: list[bytes] = []
            for index in range(1, 4):
                message = "第 %d 轮：靛蓝。" % index
                if rec is None:
                    payload = session.send(message)
                else:
                    with rec.span("turn", name="第 %d 轮" % index):
                        payload = session.send(message)
                out.append(payload.to_bytes())
                session.observe("第 %d 轮回复：好的。" % index)
            return out

        plain = Session.open(
            store=MemoryStore(store_id="fo", top_text="把 C1 做完"),
            policy=Policy(compact_interval=3, verbatim_keep=2), system=SYSTEM)
        baseline = drive(plain, None)
        plain.close()

        store = _FailNthBegin(fail_at=1, store_id="fo", session_id="s1")
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        session = Session.open(
            store=MemoryStore(store_id="fo", top_text="把 C1 做完"),
            policy=Policy(compact_interval=3, verbatim_keep=2), system=SYSTEM)
        with_spans = drive(session, rec)   # 每次进入都写失败
        session.close()

        self.assertEqual(len(with_spans), 3)
        for index, (left, right) in enumerate(zip(baseline, with_spans), start=1):
            self.assertEqual(left, right,
                             "第 %d 轮 payload 与无 span 的运行不同字节："
                             "轨迹写失败漏进了装配路径" % index)
        self.assertEqual(rec.stats().dropped, 1,
                         "第 1 个 span 的进入失败只该记 1 次丢失（库里没有行可收尾，"
                         "所以收尾不再发 UPDATE、也不再计数），实测 %d"
                         % rec.stats().dropped)
        self.assertEqual(rec.stats().written, 4,
                         "后续的写入必须照常落地（第 1 个 span 之后还有 4 个成功事件），"
                         "实测 %d" % rec.stats().written)
        # 第 1 个 span 从未入库：收尾**不补插**，否则"父写失败"会被伪造成"子树完整"。
        self.assertEqual([span.name for span in store.read_spans("s1")],
                         ["第 2 轮", "第 3 轮"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
