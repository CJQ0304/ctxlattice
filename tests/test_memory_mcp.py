# -*- coding: utf-8 -*-
"""MCP 侧两个只读 tool（memory_query / memory_fetch）与预留主题守卫。

断言重点在**有没有副作用**与**返回体是否齐全**：
* 库不存在 → 空结果且**不建库**；
* 只读：查询 / 取回前后 store / session / turn_seq / 键树内容都不变；
* 字段齐全；取回带 paging；
* 非法参数（sha 格式 / 未知 path / 预算过小）→ QueryError；
* ``memory_write`` 拒绝写预留主题「工作流上下文」。
"""

from __future__ import annotations

import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import (  # noqa: E402
    MemoryComponent,
    Policy,
    QueryError,
    Session,
    SqliteStore,
)
from mcp_server.tools import (  # noqa: E402
    close_all,
    memory_fetch,
    memory_query,
    memory_write,
)

TEXT = "".join("artifact line %03d: payload value here\n" % i for i in range(40))
QUERY_KEYS = {"text", "level", "path", "query", "rev", "hits", "truncated",
              "shown_lines", "total_lines", "token_count", "store_writable",
              "degrade_reason"}
FETCH_KEYS = {"sha256", "status", "summary", "bytes", "text", "offset",
              "next_offset", "truncated", "token_count", "store_writable",
              "degrade_reason"}


class _TempDb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "mcp-mem.db")

    def tearDown(self) -> None:
        close_all()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rows(self) -> tuple:
        conn = sqlite3.connect(self.db)
        try:
            return (
                conn.execute("SELECT COUNT(*) FROM store").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM session").fetchone()[0],
                conn.execute("SELECT COALESCE(SUM(turn_seq), 0) FROM session").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM leaf").fetchone()[0],
                conn.execute("SELECT COALESCE(SUM(rev), 0) FROM store").fetchone()[0],
            )
        finally:
            conn.close()

    def _tar_snapshot(self) -> tuple:
        store = SqliteStore(self.db, store_id="demo", read_only=True)
        store.open()
        try:
            snap = store.snapshot()
        finally:
            store.close()
        return snap.rev, snap.snapshot_id, snap.topics

    def _seed_artifact(self):
        store = SqliteStore(self.db, store_id="demo")
        session = Session.open(store=store, policy=Policy())
        try:
            comp = MemoryComponent(session)
            return comp.ingest_artifact(kind="工具 read_file", content=TEXT)
        finally:
            session.close()
            store.close()


class TestMissingDb(_TempDb):
    def test_memory_query_on_missing_file_creates_nothing(self):
        missing = os.path.join(self.tmp, "nope.db")
        result = memory_query(missing, "demo")
        self.assertEqual(set(result), QUERY_KEYS)
        self.assertIsNone(result["rev"])
        self.assertIn("库不存在", result["text"])
        self.assertFalse(result["truncated"])
        self.assertFalse(os.path.exists(missing), "只读查询把库文件建出来了")

    def test_memory_fetch_on_missing_file_creates_nothing(self):
        missing = os.path.join(self.tmp, "nope.db")
        result = memory_fetch(missing, "demo", "0" * 16)
        self.assertEqual(set(result), FETCH_KEYS)
        self.assertEqual(result["status"], "not_found")
        self.assertIsNone(result["text"])
        self.assertFalse(os.path.exists(missing))


class TestReadOnlyQueries(_TempDb):
    def test_query_skeleton_and_fields(self):
        receipt = self._seed_artifact()
        before = self._rows()
        before_tar = self._tar_snapshot()

        result = memory_query(self.db, "demo")
        self.assertEqual(set(result), QUERY_KEYS)
        self.assertEqual(result["level"], "skeleton")
        self.assertRegex(result["text"], r"^\[mem\] rev=\d+ level=skeleton topics=1 purposes=1")
        self.assertIn("T1 工作流上下文", result["text"])
        self.assertIn("  P1.1 工具 read_file", result["text"])
        self.assertGreater(result["token_count"], 0)
        self.assertEqual(result["shown_lines"], 2)

        topic = memory_query(self.db, "demo", path="T1")
        self.assertEqual(topic["level"], "topic")
        self.assertIn("P1.1 工具 read_file (R=0/E=1)", topic["text"])

        purpose = memory_query(self.db, "demo", path=receipt.path)
        self.assertEqual(purpose["level"], "purpose")
        self.assertIn("    E ", purpose["text"])
        self.assertIn("sha256:%s" % receipt.sha16, purpose["text"])

        search = memory_query(self.db, "demo", query="artifact")
        self.assertEqual(search["level"], "search")
        self.assertGreaterEqual(search["hits"], 1)

        self.assertEqual(self._rows(), before, "只读查询改了库")
        self.assertEqual(self._tar_snapshot(), before_tar)

    def test_fetch_ok_and_paged(self):
        receipt = self._seed_artifact()
        before = self._rows()
        result = memory_fetch(self.db, "demo", receipt.sha16)
        self.assertEqual(set(result), FETCH_KEYS)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["sha256"], receipt.sha16)
        self.assertEqual(result["bytes"], receipt.nbytes)
        self.assertIn("status=ok", result["text"])
        self.assertIn("artifact line 000", result["text"])
        self.assertIsNone(result["next_offset"])
        self.assertFalse(result["truncated"])

        paged = memory_fetch(self.db, "demo", receipt.sha16, max_tokens=128)
        self.assertTrue(paged["truncated"])
        self.assertLessEqual(paged["token_count"], 128)
        self.assertIsNotNone(paged["next_offset"])
        more = memory_fetch(self.db, "demo", receipt.sha16,
                            offset=paged["next_offset"], max_tokens=128)
        self.assertEqual(more["offset"], paged["next_offset"])
        self.assertEqual(more["status"], "ok")
        self.assertEqual(self._rows(), before, "只读取回改了库")

    def test_query_errors(self):
        self._seed_artifact()
        with self.assertRaises(QueryError):
            memory_query(self.db, "demo", path="T9")
        with self.assertRaises(QueryError):
            memory_query(self.db, "demo", path="T1", query="x")
        with self.assertRaises(QueryError):
            memory_query(self.db, "demo", max_tokens=32)

    def test_fetch_errors(self):
        self._seed_artifact()
        with self.assertRaises(QueryError):
            memory_fetch(self.db, "demo", "not-a-sha")
        with self.assertRaises(QueryError):
            memory_fetch(self.db, "demo", "0123456789abcdef", offset=-1)
        missing = memory_fetch(self.db, "demo", "f" * 16)
        self.assertEqual(missing["status"], "not_found")


class TestReservedTopicGuard(_TempDb):
    def test_memory_write_rejects_reserved_topic(self):
        with self.assertRaises(QueryError) as cm:
            memory_write(self.db, "demo",
                         ["T 工作流上下文", "P 工具 x", "R 别写这里"])
        self.assertIn("工作流上下文", str(cm.exception))
        self.assertFalse(os.path.exists(self.db),
                         "被拒的写入不该顺手把库建出来（守卫在开库之前）")

    def test_normal_write_still_works(self):
        result = memory_write(self.db, "demo", ["T 偏好", "P 语言", "R 用中文回答 [约束]"])
        self.assertTrue(result["changed"])
        q = memory_query(self.db, "demo", query="中文")
        self.assertGreaterEqual(q["hits"], 1)
        self.assertIn("R 用中文回答 [约束]", q["text"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
