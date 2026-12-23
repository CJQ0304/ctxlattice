# -*- coding: utf-8 -*-
"""摄取的确定性：atom 内容寻址、E 行四元组、幂等、摘要净化、无 atom_dir 与不可写降级。

断言覆盖（见 docs/design/ARCHITECTURE.md 附录 C 的约定）：
* 摄取写入 ``<db>.atoms/<sha16>``，字节与内容一致；E 行四元组合法；取回 ok；
* 同 kind + 同内容 + 未显式 summary/tag → ``changed=False`` 且只有一条叶子；
* 摘要压成单行、不含 ``|`` / ``[`` / ``]``；
* 无 ``atom_dir`` 的存储：``ingest_artifact`` 抛 ``StoreError``；``handle_tool_result``
  fail-open 回原文；
* 存储不可写（``attribute()`` 返回 None）→ ``stored=False`` / loop 回原文。
"""

from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import (  # noqa: E402
    MemoryComponent,
    MemoryStore,
    Policy,
    QueryError,
    Session,
    SqliteStore,
    WORKFLOW_TOPIC,
    assert_writable_lines,
    fetch_by_sha,
)
from ctxlattice.errors import AttributionError, StoreError  # noqa: E402
from ctxlattice.text import sha16_bytes  # noqa: E402

SYSTEM = "你是后端架构师。\n只输出结论。\n"
ARTIFACT = "def _fmt_item(leaf, indent=2):\n    return leaf\n" * 20


def _leaves(store, sha16=None):
    out = []
    for t in store.snapshot().topics:
        for p in t.purposes:
            for leaf in p.leaves:
                if sha16 is None or leaf.sha16 == sha16:
                    out.append((t, p, leaf))
    return out


class _TempDb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "mem.db")
        self.store = SqliteStore(self.db, store_id="mem")
        self.session = Session.open(store=self.store, policy=Policy(), system=SYSTEM)
        self.comp = MemoryComponent(self.session, query_max_tokens=256)

    def tearDown(self) -> None:
        try:
            self.session.close()
        finally:
            self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def atom_path(self, sha16: str) -> str:
        return os.path.join(self.db + ".atoms", sha16)


class TestIngest(_TempDb):
    def test_ingest_writes_atom_and_e_leaf(self):
        receipt = self.comp.ingest_artifact(kind="文件 render.py", content=ARTIFACT)
        data = ARTIFACT.encode("utf-8")
        self.assertTrue(receipt.stored)
        self.assertTrue(receipt.changed)
        self.assertIsNone(receipt.reason)
        self.assertEqual(receipt.nbytes, len(data))
        self.assertEqual(receipt.sha16, sha16_bytes(data))
        self.assertRegex(receipt.path, r"^T\d+/P\d+\.\d+$")
        with open(self.atom_path(receipt.sha16), "rb") as fh:
            self.assertEqual(fh.read(), data, "atom 文件字节必须等于内容")

        matches = _leaves(self.store, receipt.sha16)
        self.assertEqual(len(matches), 1)
        topic, purpose, leaf = matches[0]
        self.assertEqual(topic.name, WORKFLOW_TOPIC)
        self.assertEqual(purpose.name, "文件 render.py")
        self.assertEqual(leaf.kind, "E")
        self.assertEqual(leaf.text, receipt.summary)
        self.assertEqual(leaf.nbytes, len(data))
        self.assertIsNotNone(leaf.src)

        fetched = comp_fetch = self.comp.fetch(receipt.sha16)
        self.assertEqual(fetched.status, "ok")
        self.assertTrue(fetched.text.startswith(
            "[mem] fetch sha256=%s status=ok bytes=%d summary=" % (receipt.sha16, len(data))))
        self.assertIn("def _fmt_item(leaf, indent=2):", fetched.text)
        self.assertEqual(fetched.summary, receipt.summary)

        check = fetch_by_sha(self.store, receipt.sha16)
        self.assertIsNotNone(check)
        self.assertTrue(check.ok)
        self.assertEqual(check.data, data)

    def test_repeat_is_idempotent(self):
        first = self.comp.ingest_artifact(kind="工具 read_file", content=ARTIFACT)
        rev_after_first = self.store.snapshot().rev
        second = self.comp.ingest_artifact(kind="工具 read_file", content=ARTIFACT)
        self.assertTrue(second.stored)
        self.assertFalse(second.changed, "同 kind + 同内容 + 默认摘要必须是 no-op")
        self.assertEqual(self.store.snapshot().rev, rev_after_first)
        self.assertEqual(len(_leaves(self.store, first.sha16)), 1)
        self.assertEqual(first.sha16, second.sha16)

    def test_new_content_adds_leaf(self):
        first = self.comp.ingest_artifact(kind="工具 read_file", content="alpha\n")
        second = self.comp.ingest_artifact(kind="工具 read_file", content="beta\n")
        self.assertTrue(second.changed)
        self.assertNotEqual(first.sha16, second.sha16)
        self.assertEqual(len(_leaves(self.store)), 2)

    def test_explicit_summary_and_tag(self):
        receipt = self.comp.ingest_artifact(
            kind="计划", content="第一步\n第二步", summary="发布计划", tag="钉住")
        self.assertEqual(receipt.summary, "发布计划")
        _, _, leaf = _leaves(self.store, receipt.sha16)[0]
        self.assertEqual(leaf.text, "发布计划")
        self.assertEqual(leaf.tag, "钉住")
        # 显式 summary 生成不同 E 行：同内容再写一次是**新叶子**而不是 no-op
        again = self.comp.ingest_artifact(
            kind="计划", content="第一步\n第二步", summary="发布计划 V2")
        self.assertTrue(again.changed)
        self.assertEqual(len(_leaves(self.store, receipt.sha16)), 2)

    def test_default_summary_is_single_line_sanitized(self):
        content = "第一行 | 含竖线 [方括号] 和制表符\t结尾\n第二行不应进摘要\n"
        receipt = self.comp.ingest_artifact(kind="工具 x | 怪名字", content=content)
        for ch in "|[]\n\t":
            self.assertNotIn(ch, receipt.summary, "摘要含非法字符 %r：%s" % (ch, receipt.summary))
        self.assertLessEqual(len(receipt.summary), 67)
        self.assertIn("第一行", receipt.summary)

    def test_long_summary_is_bounded(self):
        receipt = self.comp.ingest_artifact(kind="文件 长", content="标" * 500)
        self.assertLessEqual(len(receipt.summary), 67)

    def test_binary_content_is_stored_and_fetch_reports_binary(self):
        raw = b"\xff\xfe\x00\x01\x02binary\x00"
        receipt = self.comp.ingest_artifact(kind="文件 bin.dat", content=raw)
        self.assertEqual(receipt.nbytes, len(raw))
        with open(self.atom_path(receipt.sha16), "rb") as fh:
            self.assertEqual(fh.read(), raw)
        res = self.comp.fetch(receipt.sha16)
        self.assertEqual(res.status, "binary")
        self.assertIn("status=binary", res.text)
        self.assertIsNone(res.next_offset)

    def test_explicit_bad_summary_raises(self):
        with self.assertRaises(AttributionError):
            self.comp.ingest_artifact(kind="计划", content="x", summary="含竖线 | 非法")
        with self.assertRaises(AttributionError):
            self.comp.ingest_artifact(kind="计划", content="x", summary="含[方括号]")

    def test_bad_kind_raises(self):
        with self.assertRaises(AttributionError):
            self.comp.ingest_artifact(kind="工具 [坏]", content="x")
        with self.assertRaises(AttributionError):
            self.comp.ingest_artifact(kind="   ", content="x")


class TestFetchPaging(_TempDb):
    def test_long_text_is_truncated_and_paged(self):
        content = "".join("line %03d payload\n" % i for i in range(200))
        receipt = self.comp.ingest_artifact(kind="文件 big.txt", content=content)
        first = self.comp.fetch(receipt.sha16, max_tokens=128)
        self.assertTrue(first.truncated)
        self.assertLessEqual(first.token_count, 128)
        self.assertGreater(first.next_offset, 0)
        self.assertLess(first.next_offset, len(content))
        self.assertIn("truncated: offset=0 shown=", first.text)
        self.assertIn("next offset=%d" % first.next_offset, first.text)
        self.assertTrue(first.text.startswith("[mem] fetch sha256=%s status=ok" % receipt.sha16))

        second = self.comp.fetch(receipt.sha16, offset=first.next_offset, max_tokens=128)
        self.assertEqual(second.offset, first.next_offset)
        self.assertTrue(second.text.startswith("[mem] fetch sha256=%s status=ok" % receipt.sha16))
        body = second.text.split("\n", 1)[1]
        self.assertNotEqual(body, first.text.split("\n", 1)[1], "第二次取回必须是不同的切片")

    def test_offset_past_end_raises(self):
        receipt = self.comp.ingest_artifact(kind="文件 small.txt", content="abc")
        with self.assertRaises(QueryError):
            self.comp.fetch(receipt.sha16, offset=4)

    def test_fetch_not_found(self):
        res = self.comp.fetch("f" * 16)
        self.assertEqual(res.status, "not_found")
        self.assertEqual(res.text, "[mem] fetch sha256=%s status=not_found" % ("f" * 16))

    def test_fetch_bad_sha_raises(self):
        with self.assertRaises(QueryError):
            self.comp.fetch("nope")


class TestHandleToolResult(_TempDb):
    def test_small_result_stays_inline(self):
        out = self.comp.handle_tool_result("read_file", "a.py", "short output")
        self.assertEqual(out.text, "short output")
        self.assertFalse(out.stored)
        self.assertTrue(out.inline)
        self.assertFalse(out.fallback)

    def test_big_result_becomes_receipt(self):
        out = self.comp.handle_tool_result("read_file", "render.py", ARTIFACT)
        self.assertTrue(out.stored)
        self.assertFalse(out.inline)
        self.assertFalse(out.fallback)
        self.assertNotIn("def _fmt_item", out.text, "回执不得夹带原文")
        m = re.match(r"^stored sha256=([0-9a-f]{16}) path=(\S+) bytes=(\d+) \| read: mem_fetch sha256=\1$",
                     out.text)
        self.assertIsNotNone(m, "回执格式不符：%r" % out.text)
        self.assertEqual(int(m.group(3)), len(ARTIFACT.encode("utf-8")))
        res = self.comp.fetch(m.group(1))
        self.assertEqual(res.status, "ok")
        self.assertEqual(len(_leaves(self.store, m.group(1))), 1)

    def test_weird_tool_name_is_sanitized_not_raised(self):
        out = self.comp.handle_tool_result("工具[怪]|名字\x00", "arg", ARTIFACT)
        self.assertTrue(out.stored, "怪工具名经净化后应仍能外置，而不是触发 AttributionError")
        self.assertNotIn("\x00", out.text)


class TestFailOpen(unittest.TestCase):
    def test_ingest_without_atom_dir_raises_store_error(self):
        store = MemoryStore(store_id="noatom", session_id="s1")
        session = Session.open(store=store, policy=Policy(), system=SYSTEM)
        try:
            comp = MemoryComponent(session)
            with self.assertRaises(StoreError):
                comp.ingest_artifact(kind="工具 read_file", content=ARTIFACT)
            # loop 侧同一情况必须 fail-open 回原文，而不是把大结果丢掉
            out = comp.handle_tool_result("read_file", "a.py", ARTIFACT)
            self.assertEqual(out.text, ARTIFACT)
            self.assertFalse(out.stored)
            self.assertTrue(out.fallback)
        finally:
            session.close()

    def test_unwritable_store_degrades_to_raw(self):
        tmp = tempfile.mkdtemp()
        try:
            store = MemoryStore(store_id="ro", session_id="s1")
            store.atom_dir = os.path.join(tmp, "ro.db.atoms")
            store.open()
            real_store = store

            class _DrySession:
                def __init__(self, s):
                    self.s = s

                @property
                def store(self):
                    return self.s

                def inspect(self):
                    return self.s.snapshot()

                def attribute(self, lines):
                    return None

            comp = MemoryComponent(_DrySession(real_store))
            receipt = comp.ingest_artifact(kind="工具 read_file", content=ARTIFACT)
            self.assertFalse(receipt.stored)
            self.assertEqual(receipt.reason, "store_unwritable")
            out = comp.handle_tool_result("read_file", "a.py", ARTIFACT)
            self.assertEqual(out.text, ARTIFACT)
            self.assertTrue(out.fallback)
            self.assertFalse(out.stored)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestToolsAndGuard(_TempDb):
    def test_tools_names(self):
        self.assertEqual(self.comp.tool_names, ("mem_query", "mem_fetch", "mem_write"))
        self.assertEqual(set(self.comp.tools()), set(self.comp.tool_names))

    def test_mem_write_rejects_reserved_topic(self):
        tools = self.comp.tools()
        with self.assertRaises(QueryError) as cm:
            tools["mem_write"]('{"lines": ["T 工作流上下文", "P 工具 x", "R 别写这里"]}')
        self.assertIn(WORKFLOW_TOPIC, str(cm.exception))
        with self.assertRaises(QueryError):
            assert_writable_lines(["T 工作流上下文", "P 工具 x", "R 别写这里"])

    def test_mem_write_works_for_normal_semantic_memory(self):
        tools = self.comp.tools()
        out = tools["mem_write"]('{"lines": ["T 偏好", "P 语言", "R 用中文回答 [约束]"]}')
        self.assertTrue(out.startswith("changed=true;"))
        res = self.comp.query(query="中文")
        self.assertGreaterEqual(res.hits, 1)

    def test_tool_args_are_validated(self):
        tools = self.comp.tools()
        with self.assertRaises(QueryError):
            tools["mem_query"]("{not json")
        with self.assertRaises(QueryError):
            tools["mem_query"]('{"bogus": 1}')
        with self.assertRaises(QueryError):
            tools["mem_fetch"]('{}')
        with self.assertRaises(QueryError):
            tools["mem_write"]('{"lines": []}')

    def test_mem_query_and_fetch_tools_roundtrip(self):
        receipt = self.comp.ingest_artifact(kind="工具 read_file", content=ARTIFACT)
        tools = self.comp.tools()
        skeleton = tools["mem_query"]("")
        self.assertIn("T1 工作流上下文", skeleton)
        target = tools["mem_query"]('{"path": "%s"}' % receipt.path)
        self.assertIn("P1.1 工具 read_file", target)
        fetched = tools["mem_fetch"]('{"sha256": "%s"}' % receipt.sha16)
        self.assertIn("status=ok", fetched)
        self.assertIn("def _fmt_item", fetched)

    def test_query_max_tokens_clamps_model_request(self):
        comp = MemoryComponent(self.session, query_max_tokens=160)
        for i in range(1, 20):
            self.session.attribute(["T 主题%02d 长一点的名字" % i, "P 目的%02d" % i])
        res = comp.query(max_tokens=4096)
        self.assertLessEqual(res.token_count, 160)
        self.assertTrue(res.truncated)


if __name__ == "__main__":
    unittest.main(verbosity=2)
