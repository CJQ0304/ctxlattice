# -*- coding: utf-8 -*-
"""OTLP 映射：键集合固定、id 形状固定、``trace_id`` 逐字等于派生式。

映射层最容易出的错不是"缺字段"，而是**多了一个看起来很合理的字段** ——
``start_time_unix_nano`` 就是那个：逻辑 tick 与 Unix epoch 之间没有定义过映射，
填进去会让回放时间线与真实时间混排，而混排的结果**不报错**，只是时间轴看起来
"有值"。所以本用例第一件事就是把键集合写死，第二件事是断言它不是 Unix 纳秒。
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import MemoryStore, Recorder, to_otlp_fields  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402
from ctxlattice.span import OTLP_FIELDS  # noqa: E402

HEX16 = re.compile(r"^[0-9a-f]{16}$")
HEX32 = re.compile(r"^[0-9a-f]{32}$")


class TestOtlpMapping(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore(store_id="otlp", session_id="s1")
        self.store.open()
        self.rec = Recorder(store=self.store, session_id="s1", clock=LogicalClock())
        with self.rec.span("turn", name="第 1 轮", tokens_in=11, tokens_out=22,
                           cost_micros=33, attrs={"tool": "read_file"}):
            with self.rec.span("tool_call", name="read_file", attrs={"path": "a.py"}):
                pass
        self.spans = self.store.read_spans("s1")

    def tearDown(self) -> None:
        self.store.close()

    def test_key_set_is_fixed(self):
        for span in self.spans:
            fields = to_otlp_fields(span)
            self.assertEqual(tuple(fields), OTLP_FIELDS,
                             "OTLP 字段集合变了：新增/删除一个键就是改对外契约")
        self.assertEqual(
            set(OTLP_FIELDS),
            {"trace_id", "span_id", "parent_span_id", "name", "kind", "start_tick",
             "end_tick", "status", "tokens_in", "tokens_out", "cost_micros", "attrs"},
            "OTLP_FIELDS 与裁决里的 12 个键不一致")

    def test_ids_have_the_expected_shape_and_derivation(self):
        length = 0
        for span in self.spans:
            fields = to_otlp_fields(span)
            self.assertRegex(fields["span_id"], HEX16, "span_id 必须是 16 位小写十六进制")
            self.assertEqual(fields["span_id"], span.id)
            expected = hashlib.sha256(
                b"ctxspan1\x1f" + span.session_id.encode("utf-8")).hexdigest()[:32]
            self.assertRegex(fields["trace_id"], HEX32)
            self.assertEqual(fields["trace_id"], expected,
                             "trace_id 不是派生量：两次导出会对不上")
            length += 1
        self.assertEqual(length, 2, "本用例应当有两条 span（否则断言是空跑）")
        root = to_otlp_fields(self.spans[0])
        child = to_otlp_fields(self.spans[1])
        self.assertIsNone(root["parent_span_id"], "根的 parent_span_id 必须是 None")
        self.assertEqual(child["parent_span_id"], root["span_id"])
        self.assertEqual(root["trace_id"], child["trace_id"],
                         "同会话的两条 span 必须在同一条 trace 上")

    def test_no_unix_nano_and_ticks_go_through_attrs(self):
        for span in self.spans:
            fields = to_otlp_fields(span)
            self.assertNotIn("start_time_unix_nano", fields,
                             "逻辑 tick 与 Unix epoch 没有定义过映射："
                             "填进去会让回放时间线混排，而且不报错")
            self.assertNotIn("end_time_unix_nano", fields)
            self.assertEqual(fields["attrs"]["ctxlattice.start_tick"], span.start_tick)
            self.assertEqual(fields["attrs"]["ctxlattice.end_tick"], span.end_tick)
            self.assertEqual(fields["attrs"]["ctxlattice.session_id"], span.session_id)
        # 映射是纯函数：不得就地改 span.attrs（否则第二次导出会多出三个键）
        self.assertNotIn("ctxlattice.session_id", self.spans[0].attrs)

    def test_different_sessions_get_different_trace_ids(self):
        other = MemoryStore(store_id="otlp2", session_id="s2")
        other.open()
        rec = Recorder(store=other, session_id="s2", clock=LogicalClock())
        with rec.span("turn", name="第 1 轮"):
            pass
        other_span = other.read_spans("s2")[0]
        other.close()
        self.assertNotEqual(to_otlp_fields(self.spans[0])["trace_id"],
                            to_otlp_fields(other_span)["trace_id"],
                            "不同会话拿到了同一个 trace_id")

    def test_json_of_another_session_is_rejected(self):
        with self.assertRaises(ValueError):
            self.rec.to_json("别的-session")
        self.assertIn('"spans":[', self.rec.to_json("s1"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
