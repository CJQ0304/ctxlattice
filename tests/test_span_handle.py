# -*- coding: utf-8 -*-
"""``SpanHandle`` 的公开面：``attrs`` 可变、收尾后 ``span`` 是收尾态、``Recorder.clock`` 可读。

``attrs`` 这条曾经只做了"能改"的一半：块体里改 dict 在 MemoryStore 上**看起来**生效
（它存的就是同一个 dict），在 SQLite 上却没有任何痕迹 —— 因为收尾的 UPDATE 没带
``attrs`` 列。两个后端就此分叉，而**没有任何断言会红**：内存版绿、SQLite 版静默丢
属性。所以这里两个后端并排验，比的不是"有没有那个键"，而是"两份读出来是否相同"。
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import MemoryStore, Recorder, SqliteStore  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402

HANDLE_SNIPPET = 'with rec.span("tool_call", name="x") as s: s.attrs["k"] = 1'


class _Backends:
    """两个后端的构造器：同一份用例必须两边都过。"""

    def __init__(self) -> None:
        self.tmp = tempfile.mkdtemp()

    def memory(self):
        return MemoryStore(store_id="h", session_id="s1")

    def sqlite(self):
        return SqliteStore(os.path.join(self.tmp, "h.db"), store_id="h",
                           session_id="s1", transcript_hash="a" * 64)

    def close(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)


class TestHandleAttrs(unittest.TestCase):
    def setUp(self) -> None:
        self.backends = _Backends()

    def tearDown(self) -> None:
        self.backends.close()

    def test_attrs_written_inside_the_block_land_on_close(self):
        """需求里那一行必须真的可用，且**两个后端读到同一份 attrs**。"""
        observed = {}
        for name, factory in (("memory", self.backends.memory),
                              ("sqlite", self.backends.sqlite)):
            store = factory()
            store.open()
            rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
            with rec.span("tool_call", name="x", attrs={"a": 1}) as handle:
                handle.attrs["b"] = 2      # 块体里就地改（需求里的形状）
                handle.attrs["a"] = 9      # 覆盖进入时给的那条
            spans = store.read_spans("s1")
            self.assertEqual(len(spans), 1)
            observed[name] = spans[0].attrs
            self.assertEqual(rec.stats().dropped, 0,
                             "%s：收尾写回 attrs 不该失败" % name)
            # 镜像（to_json）也应当看到同一份 attrs：它和 Span 用的是同一个 dict。
            self.assertIn('"b":2', rec.to_json(), "%s：镜像里的 attrs 没跟上" % name)
            store.close()

        self.assertEqual(observed["memory"], observed["sqlite"],
                         "两个后端读出的 attrs 不同：一定是某一侧收尾没写回 attrs 列")
        self.assertEqual(observed["sqlite"], {"a": 9, "b": 2})

    def test_handle_span_reflects_the_closed_state(self):
        store = self.backends.memory()
        store.open()
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        with rec.span("turn", name="第 1 轮") as handle:
            self.assertEqual(handle.span.status, "unclosed", "块体里应当还没结论")
            self.assertIsNone(handle.span.end_tick)
            self.assertIsNotNone(handle.id)
        self.assertEqual(handle.span.status, "ok", "收尾后 handle.span 必须换成收尾态")
        self.assertIsNotNone(handle.span.end_tick)
        store.close()

    def test_attrs_on_a_span_that_never_landed_are_harmless(self):
        """进入就失败（kind 拼错）：改 attrs 不抛、不落库、也不多记一次丢失。"""
        store = self.backends.memory()
        store.open()
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        with rec.span("tool_calll", name="x") as handle:
            handle.attrs["k"] = 1          # 块体必须照常执行
        self.assertEqual(handle.attrs, {"k": 1})
        # 镜像是"我试图记录的那棵树"，所以那条 span 仍在（收尾态）；
        # 但库里一条都没有 —— 存储层拒了，没有补插。
        self.assertIsNotNone(handle.span)
        self.assertEqual(store.read_spans("s1"), ())
        self.assertEqual(rec.stats().dropped, 1, "一次进入失败只算一次")
        store.close()

    def test_reading_attrs_cannot_mutate_the_store(self):
        """``read_spans`` 给的是**快照**：改它不该改到已提交状态（两个后端同行为）。"""
        for factory in (self.backends.memory, self.backends.sqlite):
            store = factory()
            store.open()
            rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
            with rec.span("turn", name="第 1 轮", attrs={"a": 1}):
                pass
            store.read_spans("s1")[0].attrs["a"] = 999       # 改一个读出来的副本
            self.assertEqual(store.read_spans("s1")[0].attrs, {"a": 1},
                             "改读出来的 attrs 改到了库里：读接口把内部状态漏出去了")
            store.close()

    def test_attrs_must_be_json_serialisable(self):
        """不可序列化的 attrs → 收尾时被拒（fail-open：丢一个事件，不抛）。"""
        store = self.backends.memory()
        store.open()
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        with rec.span("tool_call", name="x") as handle:
            handle.attrs["bad"] = {1, 2}   # set 不是 JSON
        self.assertEqual(rec.stats().dropped, 1)
        self.assertIn("Store", rec.stats().last_error or "")
        # 库里那一行仍然是进入时的 attrs（`{}`），不是半坏的东西
        self.assertEqual(store.read_spans("s1")[0].attrs, {})
        store.close()


class TestRecorderClock(unittest.TestCase):
    def test_clock_property_exposes_the_same_instance(self):
        """``Recorder.clock`` 是**同一个**钟的只读视图（不是副本、不是新钟）。

        一步一环的调用方要靠它拿"和轨迹同源"的钟。给一个副本等于给它第二个钟：
        两个钟各自走走，预算判定与轨迹时序就不再是同一件事，而两边看起来都对。
        """
        clock = LogicalClock()
        rec = Recorder(session_id="s1", clock=clock)
        self.assertIs(rec.clock, clock)
        with rec.span("turn", name="第 1 轮"):
            pass
        self.assertGreater(rec.clock.now_tick(), 0, "记录器推进的必须是这同一个钟")
        # 只读：没有 advance 这个公开入口（推进权只在一个地方）
        self.assertFalse(hasattr(type(rec), "advance"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
