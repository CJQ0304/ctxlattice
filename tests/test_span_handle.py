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

class _AdvanceForbiddenClock:
    """有 ``advance``，但**一被调就抛**；同时数 ``now_tick()`` 被调了几次。

    这是"Recorder 不推进宿主钟"的结构性证据：它手上根本没有那个动作，
    所以"多开一个观测点"不可能让任何按 tick 计的预算提前触顶（A7 的时钟版）。
    """

    def __init__(self, tick: int = 0) -> None:
        self._tick = tick
        self.now_tick_calls = 0

    def now_tick(self) -> int:
        self.now_tick_calls += 1
        return self._tick

    def advance(self, step: int = 1) -> int:
        raise AssertionError("宿主钟被 Recorder 推进了（step=%r）" % (step,))

    def now_iso(self) -> str:
        return "2026-01-01T00:00:00.000Z"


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
        """需求里那三行必须逐字可用，且**两个后端读到同一份 attrs**。"""
        observed = {}
        for name, factory in (("memory", self.backends.memory),
                              ("sqlite", self.backends.sqlite)):
            store = factory()
            store.open()
            rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
            with rec.span("tool_call", name="memory.write", tokens_in=120) as s:
                s.attrs["tool"] = "write_leaf"     # ← 需求原文里的这一行
                s.attrs["n"] = 2                   # 覆盖进入时给的那条
            spans = store.read_spans("s1")
            self.assertEqual(len(spans), 1)
            observed[name] = spans[0].attrs
            self.assertEqual(spans[0].attrs["tool"], "write_leaf",
                             "%s：块内写的 attrs 没落库" % name)
            self.assertEqual(spans[0].tokens_in, 120)
            self.assertEqual(rec.stats().dropped, 0,
                             "%s：收尾写回 attrs 不该失败" % name)
            # 镜像（to_json）也应当看到同一份 attrs：它和 Span 用的是同一个 dict。
            self.assertIn('"tool":"write_leaf"', rec.to_json(),
                          "%s：镜像里的 attrs 没跟上" % name)
            store.close()

        self.assertEqual(observed["memory"], observed["sqlite"],
                         "两个后端读出的 attrs 不同：一定是某一侧收尾没写回 attrs 列")
        self.assertEqual(observed["sqlite"],
                         {"tool": "write_leaf", "n": 2, "ctxlattice.span_seq": 0},
                         "除了调用的两个键，还应当有进入序（tick 可能是 0 分辨率）")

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
        self.assertEqual(handle.attrs, {"k": 1, "ctxlattice.span_seq": 0})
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
            self.assertEqual(store.read_spans("s1")[0].attrs,
                             {"a": 1, "ctxlattice.span_seq": 0},
                             "改读出来的 attrs 改到了库里：读接口把内部状态漏出去了")
            store.close()

    def test_two_handles_do_not_share_one_attrs_dict(self):
        """两个 handle 的 ``attrs`` 必须是**两份** dict。

        共享可变默认值（``attrs={}`` 之类）在这里会表现为"第 2 条 span 莫名带上了
        第 1 条的属性"—— 而两棵树的形状、库里每一行的类型都仍然合法。
        """
        store = self.backends.memory()
        store.open()
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        with rec.span("tool_call", name="第一个") as first:
            first.attrs["tool"] = "write_leaf"
        with rec.span("tool_call", name="第二个") as second:
            pass
        self.assertIsNot(first.attrs, second.attrs, "两个 handle 共用了一份 attrs dict")
        self.assertEqual(first.attrs, {"tool": "write_leaf", "ctxlattice.span_seq": 0})
        self.assertEqual(second.attrs, {"ctxlattice.span_seq": 1},
                         "第 2 条 span 带上了第 1 条的属性")
        spans = store.read_spans("s1")
        self.assertEqual([span.attrs for span in spans],
                         [{"tool": "write_leaf", "ctxlattice.span_seq": 0},
                          {"ctxlattice.span_seq": 1}])
        store.close()

    def test_caller_cannot_override_span_seq(self):
        """``ctxlattice.span_seq`` 是库注入的身份字段：调用方盖不掉它。

        允许覆盖才叫伪造树的顺序：一旦能写 ``span_seq=99``，这个键就只是"调用方说了
        算"的普通属性，tick 分辨率是 0 时那棵树就没有任何顺序信息了。
        """
        for name, factory in (("memory", self.backends.memory),
                              ("sqlite", self.backends.sqlite)):
            store = factory()
            store.open()
            rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
            with rec.span("tool_call", name="x",
                          attrs={"ctxlattice.span_seq": 99, "tool": "write_leaf"}):
                pass
            attrs = store.read_spans("s1")[0].attrs
            self.assertEqual(attrs["ctxlattice.span_seq"], 0,
                             "%s：调用方把进入序覆盖成了 %r" % (name, attrs["ctxlattice.span_seq"]))
            self.assertEqual(attrs["tool"], "write_leaf",
                             "%s：其它属性不该受这条规则影响" % name)
            store.close()

    def test_writing_attrs_after_close_does_not_dirty_the_mirror(self):
        """``with`` 退出之后再改 ``s.attrs``：镜像与库都**不许**变。

        收尾那一刻把 attrs 切出去（镜像一份、handle 一份），所以退出后的写入只落在
        那个孤儿副本上。之前两者共用同一个 dict：一次事后补刀能让 ``to_json()`` 变化而
        库里毫无变化 —— "我试图记录的那棵树"随时间漂移，最难查。
        """
        for name, factory in (("memory", self.backends.memory),
                              ("sqlite", self.backends.sqlite)):
            store = factory()
            store.open()
            rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
            with rec.span("tool_call", name="x", attrs={"tool": "write_leaf"}) as handle:
                pass
            before_json = rec.to_json()
            before_db = store.read_spans("s1")[0].attrs

            handle.attrs["事后补刀"] = 1          # 收尾之后再改
            handle.span.attrs["也是事后"] = 2      # 换一条路径再改一次

            self.assertEqual(rec.to_json(), before_json,
                             "%s：收尾后改 attrs 把镜像改脏了" % name)
            self.assertEqual(store.read_spans("s1")[0].attrs, before_db,
                             "%s：收尾后改 attrs 落库了（不该有任何写事务）" % name)
            self.assertNotIn("事后补刀", before_db)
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
        # 库里那一行仍然是**进入时**的 attrs（只有进入序），不是半坏的东西
        self.assertEqual(store.read_spans("s1")[0].attrs,
                         {"ctxlattice.span_seq": 0})
        store.close()


class TestRecorderClock(unittest.TestCase):
    def test_recorder_never_advances_the_host_clock(self):
        """★ 结构性证据：给它一个"被 ``advance`` 就抛"的钟，写满 10 个 span 不许抛。

        比文档硬：Recorder 里没有 ``advance`` 这个动作，所以"多开几个观测点"在物理上
        无法推动任何 tick 预算。取数次数必须恰好是"进入 + 收尾"（2 × span 数）——
        多一次就说明还有别人在读这只钟。
        """
        clock = _AdvanceForbiddenClock(tick=7)
        rec = Recorder(session_id="s1", clock=clock)
        for index in range(10):
            with rec.span("tool_call", name="t%d" % index):
                pass
        self.assertEqual(clock.now_tick_calls, 20,
                         "取数次数不是 进入+收尾：实测 %d" % clock.now_tick_calls)
        self.assertEqual(clock.now_tick(), 7, "宿主钟的读数被改了")
        self.assertEqual(rec.stats().dropped, 0)
        spans = json.loads(rec.to_json())["spans"]
        self.assertEqual({span["start_tick"] for span in spans}, {7},
                         "宿主钟不动时，所有 span 的 tick 都应当是同一个读数")

    def test_clock_property_is_the_injected_instance(self):
        """``Recorder.clock`` 就是注入的那个实例（不是副本、不是新钟）。"""
        clock = _AdvanceForbiddenClock()
        rec = Recorder(session_id="s1", clock=clock)
        self.assertIs(rec.clock, clock)
        self.assertFalse(hasattr(type(rec), "advance"),
                         "Recorder 不该对外暴露推进口：推进权归宿主")
