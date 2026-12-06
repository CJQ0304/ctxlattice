# -*- coding: utf-8 -*-
"""v1 老库迁移：打开之后 ``span`` 表必须在，``user_version`` 必须到 2，原有数据一行不动。

这条盯的是**唯一一条会静默丢轨迹**的路径：

* 只改 ``DDL`` 常量 → 已存在的 v1 库永远不执行它，``no such table: span`` 成为常态；
* 只把 ``SCHEMA_VERSION`` 改大 → 代码把**没有 span 表**的库盖戳成 v2，错误被推迟到
  一次未来的迁移里 —— 比不做迁移更坏。

而两种情形的外部表现都是"轨迹是空的"：``no such table`` 落到 ``StoreError``，被
Recorder 的 fail-open 一并吞掉，payload 照常产出、报告照常打印。所以这个库必须由
一条**真的建过 v1、真的有数据**的用例守着，而不是一条"迁移函数能跑"的用例。
"""

from __future__ import annotations

import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import Recorder, SqliteStore  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402
from ctxlattice.errors import StoreError  # noqa: E402
from ctxlattice import store_sqlite  # noqa: E402
from ctxlattice.store_sqlite import DDL, SCHEMA_VERSION, SPAN_DDL  # noqa: E402

TS = "2026-01-01T00:00:00.000Z"
TURN_ROWS = 12


def build_v1_database(path: str) -> None:
    """真·v1 库：v2 的 DDL 减去 ``span`` 那一段，再加 12 行轮次数据 + ``user_version = 1``。"""
    v1_ddl = DDL.replace(SPAN_DDL, "")
    assert "CREATE TABLE IF NOT EXISTS span" not in v1_ddl, "v1 的 DDL 里不该有 span"
    conn = sqlite3.connect(path, isolation_level=None)
    try:
        conn.executescript(v1_ddl)
        conn.execute(
            "INSERT INTO store (id, scope, top_text, fmt_version, rev, body_hash,"
            " created_at, updated_at) VALUES ('t',NULL,NULL,'1',0,?,?,?)",
            (hashlib.sha256(b"empty").hexdigest(), TS, TS))
        conn.execute(
            "INSERT INTO session (id, store_id, arm, transcript_hash, tokenizer,"
            " price_p, cache_delta, mode, turn_seq, config_json, created_at)"
            " VALUES ('s1','t','B',?,'o200k_base',1.0,0.1,'offline',?, '{}',?)",
            ("b" * 64, TURN_ROWS, TS))
        for number in range(1, TURN_ROWS + 1):
            content = "第 %d 轮的老正文" % number
            conn.execute(
                "INSERT INTO turn (session_id, turn_no, part, role, content,"
                " content_hash, token_count, pinned, created_at)"
                " VALUES ('s1',?,0,'user',?,?,0,0,?)",
                (number, content,
                 hashlib.sha256(content.encode("utf-8")).hexdigest(), TS))
        conn.execute("PRAGMA user_version = 1")
    finally:
        conn.close()


class TestSpanMigration(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.path = os.path.join(self.tmp, "v1.db")
        build_v1_database(self.path)

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_v1_database_gets_the_span_table_and_keeps_its_rows(self):
        store = SqliteStore(self.path, store_id="t", session_id="s1",
                            transcript_hash="b" * 64)
        store.open()
        try:
            tables = {row[0] for row in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertIn("span", tables, "v1 老库迁移之后没有 span 表")
            self.assertEqual(
                store._conn.execute("PRAGMA user_version").fetchone()[0],
                SCHEMA_VERSION, "user_version 没有推进到 %d" % SCHEMA_VERSION)
            indexes = {row[0] for row in store._conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'index'"
                " AND tbl_name = 'span'")}
            self.assertIn("ix_span_session", indexes)
            self.assertIn("ix_span_parent", indexes)

            # —— 原有 12 行数据必须一行不动、一个字节不改 ——
            rows = store._conn.execute(
                "SELECT turn_no, content, content_hash FROM turn ORDER BY turn_no"
            ).fetchall()
            self.assertEqual(len(rows), TURN_ROWS, "迁移动了原有的轮次数据")
            for number, row in enumerate(rows, start=1):
                expected = "第 %d 轮的老正文" % number
                self.assertEqual(row["content"], expected)
                self.assertEqual(row["content_hash"],
                                 hashlib.sha256(expected.encode("utf-8")).hexdigest())
            self.assertEqual(store.snapshot().turn_hi, TURN_ROWS)
            self.assertEqual(store.read_spans("s1"), ())

            # —— 迁移之后轨迹真的能写进去（不是"表在但写不进"）——
            rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
            with rec.span("turn", name="迁移后的第 1 轮"):
                pass
            self.assertEqual(rec.stats().dropped, 0)
            self.assertEqual([span.status for span in store.read_spans("s1")], ["ok"])
        finally:
            store.close()

    def test_migrated_schema_is_identical_to_a_fresh_one(self):
        """迁移出来的 ``span`` 表与新建库的 ``span`` 表必须**同构**。

        两份 ``CREATE TABLE`` 文本（``DDL`` 里带 ``IF NOT EXISTS``、迁移里不带）一旦
        各自漂移，老库与新库的结构就不同，而**不报错** —— 只在某次查询上表现成
        "这列怎么没有"。
        """
        store = SqliteStore(self.path, store_id="t", session_id="s1",
                            transcript_hash="b" * 64)
        store.open()
        migrated = store._conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'span'").fetchone()[0]
        store.close()

        fresh_path = os.path.join(self.tmp, "fresh.db")
        fresh_store = SqliteStore(fresh_path, store_id="t", session_id="s1",
                                  transcript_hash="b" * 64)
        fresh_store.open()
        fresh = fresh_store._conn.execute(
            "SELECT sql FROM sqlite_master WHERE name = 'span'").fetchone()[0]
        fresh_store.close()

        self.assertEqual(" ".join(migrated.split()), " ".join(fresh.split()),
                         "迁移出来的 span 表与新建库的结构不同：两份 CREATE TABLE 漂移了")

    def test_read_only_open_does_not_migrate_a_v1_database(self):
        """只读打开 v1 老库：**不迁移、不补 seed、读轨迹抛 StoreError**。

        只读模式跳过 ``_migrate()`` 与 ``_ensure_rows()``，这既是"查询不许写库"的要求，
        也顺手给出一条判据：老库被一条只读查询碰过之后，``user_version`` 仍是 1、
        ``sqlite_master`` 里仍没有 ``span`` 表、行数一行不动。若哪天有人把迁移挪进
        只读路径，这三条会同时红。
        """
        conn = sqlite3.connect(self.path)
        try:
            before_version = conn.execute("PRAGMA user_version").fetchone()[0]
            before = (conn.execute("SELECT COUNT(*) FROM store").fetchone()[0],
                      conn.execute("SELECT COUNT(*) FROM session").fetchone()[0],
                      conn.execute("SELECT COALESCE(SUM(turn_seq), 0) FROM session").fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(before_version, 1, "前提：这个库本来是 v1")

        store = SqliteStore(self.path, store_id="t", session_id="s1",
                            transcript_hash="b" * 64, read_only=True)
        store.open()
        try:
            with self.assertRaises(StoreError):
                # 没有 span 表 → no such table → StoreError（不是空轨迹：
                # "结构里没有这一层"和"没有轨迹"是两件事）
                store.read_spans("s1")
        finally:
            store.close()

        conn = sqlite3.connect(self.path)
        try:
            self.assertEqual(conn.execute("PRAGMA user_version").fetchone()[0], 1,
                             "只读打开把老库升级了")
            tables = {row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'")}
            self.assertNotIn("span", tables, "只读打开给老库建了 span 表")
            after = (conn.execute("SELECT COUNT(*) FROM store").fetchone()[0],
                     conn.execute("SELECT COUNT(*) FROM session").fetchone()[0],
                     conn.execute("SELECT COALESCE(SUM(turn_seq), 0) FROM session").fetchone()[0])
        finally:
            conn.close()
        self.assertEqual(after, before, "只读打开改了行数 / turn_seq（补了种子行）")

    def test_skipping_the_migration_step_is_caught(self):
        """分辨率控制：把 v1 → v2 那一步换成空语句，这条用例必须看见失败。

        这正是"只把版本号改大"的形状：库被盖戳成 v2，而 span 表根本不存在 ——
        之后每一次轨迹写入都会静默失败。控制组要证明本文件的第一条用例**不是**
        在一个永远为真的实现上绿的。
        """
        broken_path = os.path.join(self.tmp, "broken.db")
        shutil.copy(self.path, broken_path)
        with mock.patch.object(store_sqlite, "MIGRATIONS", {2: ()}):
            store = SqliteStore(broken_path, store_id="t", session_id="s1",
                                transcript_hash="b" * 64)
            store.open()     # 只推进版本号，不建表 —— 打开本身不报错
            try:
                self.assertEqual(
                    store._conn.execute("PRAGMA user_version").fetchone()[0],
                    SCHEMA_VERSION, "控制组的版本号应当已经推进（否则测的不是这条路径）")
                with self.assertRaises(StoreError):
                    # no such table: span → StoreError（被 fail-open 吞掉的那一类）
                    store.read_spans("s1")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
