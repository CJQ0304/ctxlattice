# -*- coding: utf-8 -*-
"""只读查询面的行为：视图形状、确定性、截断预算、只读性、错误形状。

断言覆盖（见 docs/design/ARCHITECTURE.md 附录 C 的约定）：
* skeleton / topic / purpose / search 的精确文本与字段；
* 同一快照两次调用逐字节一致；
* 截断：``token_count <= max_tokens``、页脚省略行数准确、行数与正文一致；
* 只读：查询前后 ``rev`` / ``snapshot_id`` / 树内容不变；
* 错误：参数 / 路径 / 预算非法都抛 ``QueryError``，消息可据此纠正。
"""

from __future__ import annotations

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import (  # noqa: E402
    MIN_QUERY_TOKENS,
    MemoryStore,
    Policy,
    QueryError,
    Session,
    fetch_event,
    parse_path,
    query_tree,
)

SYSTEM = "你是后端架构师。\n只输出结论。\n"

E_LINE = ("T 工作流上下文", "P 工具 read_file",
          "E read_file(render.py) def fmt | src:demo.db.atoms/0123456789abcdef "
          "| bytes:10 | sha256:0123456789abcdef")


def make_store(with_artifacts: bool = True):
    store = MemoryStore(store_id="q", session_id="s1", top_text="测试查询")
    session = Session.open(store=store, policy=Policy(), system=SYSTEM)
    session.attribute([
        "T 渲染器", "P E 行缩进",
        "R E 行缩进 4 格 [约束]",
        "R 摘要禁半角竖线 [约束]",
    ])
    if with_artifacts:
        session.attribute(list(E_LINE))
    return store, session


class TestViews(unittest.TestCase):
    def test_skeleton_is_exact(self):
        store, session = make_store()
        snap = store.snapshot()
        res = query_tree(store)
        expected = (
            "[mem] rev=%d level=skeleton topics=2 purposes=2\n"
            "T1 渲染器\n"
            "  P1.1 E 行缩进\n"
            "T2 工作流上下文\n"
            "  P2.1 工具 read_file" % snap.rev
        )
        self.assertEqual(res.text, expected)
        self.assertEqual(res.level, "skeleton")
        self.assertIsNone(res.path)
        self.assertIsNone(res.query)
        self.assertIsNone(res.hits)
        self.assertFalse(res.truncated)
        self.assertEqual((res.shown_lines, res.total_lines), (4, 4))
        self.assertEqual(res.rev, snap.rev)
        self.assertGreater(res.token_count, 0)

    def test_topic_view_shows_counts(self):
        store, _ = make_store()
        snap = store.snapshot()
        res = query_tree(store, path="T1")
        expected = (
            "[mem] rev=%d level=topic path=T1\n"
            "T1 渲染器\n"
            "  P1.1 E 行缩进 (R=2/E=0)" % snap.rev
        )
        self.assertEqual(res.text, expected)
        self.assertEqual(res.level, "topic")
        self.assertEqual(res.path, "T1")

        res2 = query_tree(store, path="T2")
        self.assertIn("  P2.1 工具 read_file (R=0/E=1)", res2.text)

    def test_purpose_view_lists_leaves_with_e_address(self):
        store, _ = make_store()
        snap = store.snapshot()
        res = query_tree(store, path="T2/P2.1")
        self.assertEqual(res.level, "purpose")
        self.assertEqual(res.path, "T2/P2.1")
        lines = res.text.split("\n")
        self.assertEqual(lines[0], "[mem] rev=%d level=purpose path=T2/P2.1 leaves=1"
                         % snap.rev)
        self.assertEqual(lines[1], "T2 工作流上下文")
        self.assertEqual(lines[2], "  P2.1 工具 read_file")
        self.assertTrue(lines[3].startswith("    E "))
        self.assertIn("sha256:0123456789abcdef", lines[3])

    def test_search_marks_hits_and_includes_context_lines(self):
        store, _ = make_store()
        snap = store.snapshot()
        res = query_tree(store, query="缩进")
        self.assertEqual(res.level, "search")
        self.assertEqual(res.query, "缩进")
        self.assertEqual(res.hits, 2, "P 名命中 + R 文本命中 = 2 个命中节点")
        lines = res.text.split("\n")
        self.assertEqual(lines[0],
                         '[mem] rev=%d level=search query="缩进" hits=2' % snap.rev)
        self.assertIn("T1 渲染器", lines)                      # 上下文行
        self.assertIn("  P1.1 E 行缩进", lines)                # 命中（P 名）
        self.assertIn("    R E 行缩进 4 格 [约束]", lines)      # 命中（R 文本）
        self.assertNotIn("    R 摘要禁半角竖线 [约束]", lines)
        self.assertNotIn("T2 工作流上下文", lines)

    def test_search_is_ascii_case_insensitive(self):
        store, session = make_store()
        session.attribute(["T 构建脚本", "P 输出", "R Use README 说明"])
        res = query_tree(store, query="readme")
        self.assertEqual(res.hits, 1)
        self.assertIn("R Use README 说明", res.text)

    def test_search_topic_name_hit_alone(self):
        store, _ = make_store()
        res = query_tree(store, query="渲染器")
        self.assertEqual(res.hits, 1)
        lines = res.text.split("\n")
        self.assertEqual(lines[1:], ["T1 渲染器"])

    def test_search_no_match_is_empty_body_with_zero_hits(self):
        store, _ = make_store()
        res = query_tree(store, query="不存在的词")
        self.assertEqual(res.hits, 0)
        self.assertEqual(res.total_lines, 0)
        self.assertTrue(res.text.startswith("[mem] rev="))
        self.assertTrue(res.text.endswith('hits=0'))

    def test_deterministic_twice(self):
        store, _ = make_store()
        first = query_tree(store)
        second = query_tree(store)
        self.assertEqual(first, second, "同一快照两次查询必须逐字段相同")
        s1 = query_tree(store, query="约束")
        s2 = query_tree(store, query="约束")
        self.assertEqual(s1.text, s2.text)


class TestTruncation(unittest.TestCase):
    def _big_store(self):
        store = MemoryStore(store_id="big", session_id="s1", top_text="截断")
        session = Session.open(store=store, policy=Policy(), system=SYSTEM)
        for i in range(1, 26):
            session.attribute(["T 主题%02d 长名字用于撑开骨架行" % i,
                               "P 目的%02d" % i, "R 要求%02d" % i])
        return store

    def test_skeleton_truncated_within_budget(self):
        store = self._big_store()
        full = query_tree(store, max_tokens=8192)
        self.assertFalse(full.truncated)
        self.assertEqual(full.shown_lines, full.total_lines)
        self.assertGreater(full.total_lines, 25)

        res = query_tree(store, max_tokens=MIN_QUERY_TOKENS)
        self.assertTrue(res.truncated, "128 token 装不下 75 行骨架")
        self.assertLessEqual(res.token_count, MIN_QUERY_TOKENS)
        self.assertEqual(res.total_lines, full.total_lines)
        self.assertLess(res.shown_lines, res.total_lines)
        lines = res.text.split("\n")
        footer = lines[-1]
        self.assertEqual(
            footer,
            "[mem] truncated: shown=%d/%d lines; narrow with path= or query="
            % (res.shown_lines, res.total_lines))
        self.assertEqual(len(lines) - 2, res.shown_lines, "正文行数 = 表头与页脚之间的行数")

    def test_search_truncated_within_budget(self):
        store = self._big_store()
        full = query_tree(store, query="要求", max_tokens=8192)
        self.assertEqual(full.hits, 25)
        self.assertEqual(full.total_lines, 75, "每个命中：T 上下文行 + P 上下文行 + R 命中行")
        res = query_tree(store, query="要求", max_tokens=MIN_QUERY_TOKENS)
        self.assertTrue(res.truncated)
        self.assertLessEqual(res.token_count, MIN_QUERY_TOKENS)
        self.assertEqual(res.hits, 25)
        self.assertEqual(res.total_lines, full.total_lines)
        self.assertGreater(res.hits, res.shown_lines)
        self.assertIn("truncated: shown=", res.text)


class TestErrors(unittest.TestCase):
    def setUp(self):
        self.store, self.session = make_store()

    def test_path_and_query_are_exclusive(self):
        with self.assertRaises(QueryError) as cm:
            query_tree(self.store, path="T1", query="x")
        self.assertIn("只能给一个", str(cm.exception))

    def test_unknown_topic_lists_available(self):
        with self.assertRaises(QueryError) as cm:
            query_tree(self.store, path="T9")
        msg = str(cm.exception)
        self.assertIn("T9", msg)
        self.assertIn("T1", msg)

    def test_unknown_purpose_lists_available(self):
        with self.assertRaises(QueryError) as cm:
            query_tree(self.store, path="T1/P1.9")
        msg = str(cm.exception)
        self.assertIn("T1/P1.9", msg)
        self.assertIn("P1.1", msg)

    def test_bad_path_syntax(self):
        for bad in ("x", "T0", "T1/P", "T1/P1", "P1.1"):
            with self.assertRaises(QueryError, msg="path=%r 应被拒" % bad):
                query_tree(self.store, path=bad)

    def test_blank_query(self):
        with self.assertRaises(QueryError):
            query_tree(self.store, query="   ")

    def test_small_budget(self):
        with self.assertRaises(QueryError):
            query_tree(self.store, max_tokens=MIN_QUERY_TOKENS - 1)
        with self.assertRaises(QueryError):
            query_tree(self.store, max_tokens=True)
        with self.assertRaises(QueryError):
            query_tree(self.store, max_tokens=1024.0)

    def test_parse_path(self):
        self.assertEqual(parse_path("T4"), (4, None))
        self.assertEqual(parse_path("T4/P4.1"), (4, "4.1"))
        with self.assertRaises(QueryError):
            parse_path("T4/P4.1/L9")


class TestReadOnly(unittest.TestCase):
    def test_query_and_fetch_do_not_write(self):
        store, _ = make_store()
        before = store.snapshot()
        query_tree(store, path="T1")
        query_tree(store, query="约束")
        query_tree(store)
        fetch_event(store, "0123456789abcdef")
        after = store.snapshot()
        self.assertEqual(before.rev, after.rev)
        self.assertEqual(before.snapshot_id, after.snapshot_id)
        self.assertEqual(before.topics, after.topics)

    def test_fetch_not_found_is_single_line_and_does_not_raise(self):
        store, _ = make_store()
        res = fetch_event(store, "0" * 16)
        self.assertEqual(res.status, "not_found")
        self.assertEqual(res.text, "[mem] fetch sha256=%s status=not_found" % ("0" * 16))
        self.assertIsNone(res.summary)
        self.assertIsNone(res.next_offset)
        self.assertFalse(res.truncated)

    def test_fetch_rejects_bad_sha_and_offset(self):
        store, _ = make_store()
        with self.assertRaises(QueryError):
            fetch_event(store, "XYZ")
        with self.assertRaises(QueryError):
            fetch_event(store, "0123456789ABCDEF")
        with self.assertRaises(QueryError):
            fetch_event(store, "0123456789abcdef", offset=-1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
