# -*- coding: utf-8 -*-
"""白名单：未知 ``kind`` / 坏 ``name`` **必须被拒绝**，而不是安静地不入库。

``INSERT OR IGNORE`` 是最自然、也最错的那一行：它连 ``CHECK`` / ``NOT NULL`` 一起吞，
于是"``kind`` 拼错""``name`` 超 64 字"这类**最该被发现的字段写坏**会静默不入库，
库里只剩一条安静的缺口 —— 而缺口在报告里长得跟"这一轮没跑工具"一模一样。

四条断言：

1. ``Recorder`` 侧：写失败只让 ``dropped`` +1，**不抛**（fail-open 在 Recorder 内部）；
2. 库里 0 条 —— 拒绝必须是"没写进去"，不是"写进去又读不出来"；
3. 直接调 ``txn.put_span`` 时抛 ``StoreError``（且**不是** ``StoreIOError``：
   "我们写错了"不许伪装成"磁盘满了"）；
4. 收尾后库里出现的 ``kind`` / ``status`` 必须全部落在白名单内。

分辨率控制：第 3 条用 ``assertRaises(StoreError)`` —— 在"全都接受"的实现上必红。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import MemoryStore, Recorder, SqliteStore  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402
from ctxlattice.errors import StoreError, StoreIOError  # noqa: E402
from ctxlattice.model import SPAN_KINDS, SPAN_STATUSES, Span  # noqa: E402


def _span(**overrides) -> Span:
    base = dict(id="a" * 16, session_id="s1", kind="turn", name="第 1 轮",
                start_tick=0, status="unclosed")
    base.update(overrides)
    return Span(**base)


class TestSpanWhitelist(unittest.TestCase):
    def setUp(self) -> None:
        self.store = MemoryStore(store_id="wl", session_id="s1")
        self.store.open()
        self.rec = Recorder(store=self.store, session_id="s1", clock=LogicalClock())

    def tearDown(self) -> None:
        self.store.close()

    def test_unknown_kind_is_dropped_and_counted(self):
        with self.rec.span("tool_calll", name="read_file"):    # 拼错了一个 l
            pass                                                   # 块体照常执行
        self.assertEqual(self.rec.stats().dropped, 1,
                         "未知 kind 应当丢弃并计数，实测 dropped=%d"
                         % self.rec.stats().dropped)
        self.assertEqual(self.store.read_spans("s1"), (), "未知 kind 竟然入库了")
        self.assertIn("StoreCorruptError", self.rec.stats().last_error)

    def test_bad_name_is_dropped_and_counted(self):
        for name in ("", "x" * 65):
            with self.rec.span("turn", name=name):
                pass
        self.assertEqual(self.rec.stats().dropped, 2,
                         "两条坏 name 都应丢弃并计数，实测 %d"
                         % self.rec.stats().dropped)
        self.assertEqual(self.store.read_spans("s1"), (), "坏 name 竟然入库了")

    def test_direct_put_span_rejects_unknown_kind_with_store_error(self):
        """分辨率控制：在"全都接受"的实现上这条必红。"""
        with self.assertRaises(StoreError) as caught:
            with self.store.begin(write=True) as txn:
                txn.put_span(_span(kind="weird"))
                txn.commit()
        self.assertNotIsInstance(
            caught.exception, StoreIOError,
            "约束违反被译成了 StoreIOError：它会让一个真 bug 走『转只读、继续静默服务』，"
            "永远不浮出水面")

    def test_unknown_status_is_rejected_too(self):
        with self.assertRaises(StoreError):
            with self.store.begin(write=True) as txn:
                txn.put_span(_span(status="done"))     # 'done' 不在白名单里
                txn.commit()
        # 收尾路径上同样要拒（DDL 的 CHECK 作用在 UPDATE 之后的行上）。
        with self.store.begin(write=True) as txn:
            txn.put_span(_span(id="b" * 16))
            txn.commit()
        with self.assertRaises(StoreError):
            with self.store.begin(write=True) as txn:
                txn.close_span("b" * 16, end_tick=1, status="done")
                txn.commit()
        with self.assertRaises(ValueError):
            with self.store.begin(write=True) as txn:
                txn.close_span("b" * 16, end_tick=1, status="unclosed")
                txn.commit()

    def test_both_backends_reject_the_same_bad_rows(self):
        """同一份坏数据在两个后端必须给**同一个异常类型**。

        两侧不一致时 bench 的数字不可比，而差异不会以任何形式报错 —— 一边"能跑"、
        另一边也"能跑"。SQLite 侧靠 DDL，内存版靠手写的等价校验，所以必须并排验。
        """
        tmp = tempfile.mkdtemp()
        try:
            sqlite_store = SqliteStore(os.path.join(tmp, "wl.db"), store_id="wl",
                                       session_id="s1", transcript_hash="c" * 64)
            sqlite_store.open()
            bad_rows = (
                _span(id="c" * 16, kind="weird"),
                _span(id="d" * 16, name=""),
                _span(id="e" * 16, name="x" * 65),
                _span(id="f" * 16, status="done"),
                _span(id="0" * 15 + "g"),                 # 非十六进制
                _span(id="1" * 16, session_id="别的会话"),
            )
            for store in (self.store, sqlite_store):
                for row in bad_rows:
                    with self.assertRaises(StoreError):
                        with store.begin(write=True) as txn:
                            txn.put_span(row)
                            txn.commit()
                self.assertEqual(store.read_spans("s1"), (),
                                 "坏数据竟然入库了：%s" % type(store).__name__)
            sqlite_store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_persisted_kinds_and_statuses_are_whitelisted(self):
        with self.rec.span("turn", name="第 1 轮"):
            with self.rec.span("llm_call", name="planner") as handle:
                handle.set_status("error")
            try:
                with self.rec.span("tool_call", name="read_file"):
                    raise RuntimeError("工具失败")     # 由 __exit__ 记成 error
            except RuntimeError:
                pass
        spans = self.store.read_spans("s1")
        self.assertEqual(len(spans), 3, "应当落了 3 条 span，实测 %d" % len(spans))
        self.assertTrue({span.kind for span in spans} <= set(SPAN_KINDS),
                        "库里出现了白名单之外的 kind：%s"
                        % sorted({span.kind for span in spans} - set(SPAN_KINDS)))
        self.assertTrue({span.status for span in spans} <= set(SPAN_STATUSES),
                        "库里出现了白名单之外的 status：%s"
                        % sorted({span.status for span in spans} - set(SPAN_STATUSES)))
        self.assertEqual([span.status for span in spans], ["ok", "error", "error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
