# -*- coding: utf-8 -*-
"""MCP 三个 tool 的**行为**，以及这个可选包的两条纪律。

这一层最容易"装得上但不对"：

* 工具自己造一个 ``session_id`` → 每次调用落在新会话上，报告里只是"轨迹有点碎"；
* ``trace_query`` 顺手把 payload 也装配一遍 → 一个"只读查询"悄悄长了轮次；
* 包在源码树里能跑、在 wheel 里没有（只登记 extras 不登记 package）——
  ``tests/test_packaging.py`` 那一头另有两条护栏。

所以这里断言的是**副作用的有无**，不是"返回值里有没有那个键"。
"""

from __future__ import annotations

import ast
import os
import shutil
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import Recorder, Session, SqliteStore  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402
from mcp_server.tools import memory_assemble, memory_write, trace_query  # noqa: E402

PACKAGE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "mcp_server")

#: ``mcp_server`` 允许 import 的顶层模块：标准库 + ``ctxlattice`` 的**公开面**
#: + ``mcp``（这正是本包要包的那个可选依赖）。
ALLOWED_MODULES = {"__future__", "argparse", "mcp", "sys", "typing", "ctxlattice"}
#: 无论怎么引都不许出现的模块（存储实现细节）。
FORBIDDEN_MODULES = {"sqlite3"}


def _imports(path: str) -> set[str]:
    """返回源码里出现过的**绝对**模块全名（相对导入不记 —— 那是包内引用）。"""
    with open(path, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    absolute: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            absolute.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                absolute.add(node.module)
    return absolute


def _module_level_imports(path: str) -> set[str]:
    """只看**模块体**（不含函数体）里的绝对导入。

    用来钉住"``mcp`` 必须是惰性导入"：模块体一旦 import ``mcp``，
    ``mcp_server.tools`` 就变成"没装 mcp 也不能 import"，而"没装依赖时工具本身
    是否还正确"恰恰是最该被离线验的部分。
    """
    with open(path, "r", encoding="utf-8") as handle:
        tree = ast.parse(handle.read(), filename=path)
    names: set[str] = set()
    for node in tree.body:
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.level == 0 and node.module:
                names.add(node.module)
    return names


class _TempDb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "mcp.db")

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def turns(self, store_id: str = "demo") -> int:
        store = SqliteStore(self.db, store_id=store_id)
        store.open()
        try:
            snapshot = store.snapshot()
            return snapshot.turn_hi
        finally:
            store.close()


class TestMemoryWrite(_TempDb):
    def test_write_reports_the_store_owned_session_id(self):
        result = memory_write(self.db, "demo",
                              ["T 品牌定位", "  P 视觉风格", "    R 主色用靛蓝  [约束]"])
        self.assertEqual(result["session_id"], "s-demo",
                         "session_id 必须由存储派生（s-<store_id>），不许服务端自造")
        self.assertEqual(result["store_id"], "demo")
        self.assertTrue(result["changed"])
        self.assertEqual(self.turns(), 0, "写键树不该产生轮次")

    def test_pure_duplicate_is_a_noop(self):
        lines = ["T 品牌定位", "  P 视觉风格", "    R 主色用靛蓝  [约束]"]
        memory_write(self.db, "demo", lines)
        again = memory_write(self.db, "demo", lines)
        self.assertFalse(again["changed"], "等价增量必须是 no-op（rev 不前進）")
        self.assertEqual(again["session_id"], "s-demo")


class TestMemoryAssemble(_TempDb):
    def test_assemble_returns_measurement_and_really_appends_a_turn(self):
        result = memory_assemble(self.db, "demo", "把 E 行的缩进改一下")
        for key in ("session_id", "tokens", "sha16", "degraded", "boundary"):
            self.assertIn(key, result)
        self.assertEqual(result["session_id"], "s-demo")
        self.assertGreater(result["tokens"], 0)
        self.assertEqual(len(result["sha16"]), 16)
        self.assertIsInstance(result["degraded"], bool)
        self.assertIsInstance(result["boundary"], bool)
        # ★ 副作用：send() 会 append 一轮 —— 工具描述里必须写明这件事
        self.assertEqual(self.turns(), 1, "memory_assemble 应当真的产生一轮（有副作用）")
        # 同一句 user_text 再发一次，必然多一轮（不是幂等的预览）
        memory_assemble(self.db, "demo", "把 E 行的缩进改一下")
        self.assertEqual(self.turns(), 2)


class TestTraceQuery(_TempDb):
    def _write_spans(self) -> None:
        store = SqliteStore(self.db, store_id="demo")
        store.open()
        rec = Recorder(store=store, session_id=store.session_id, clock=LogicalClock())
        with rec.span("turn", name="turn.1"):
            with rec.span("llm_call", name="llm"):
                pass
            with rec.span("tool_call", name="tool.read_file", attrs={"tool": "read_file"}):
                pass
        store.close()

    def test_query_returns_the_tree_and_does_not_touch_turns(self):
        self._write_spans()
        before = self.turns()
        result = trace_query(self.db, "s-demo", "demo")
        self.assertEqual(len(result["spans"]), 3)
        self.assertEqual(len(result["trace_id"]), 32)
        for field in result["spans"]:
            self.assertEqual(field["trace_id"], result["trace_id"],
                             "同一条会话的 span 必须在同一条 trace 上")
            self.assertNotIn("start_time_unix_nano", field,
                             "逻辑 tick 与 Unix epoch 没有映射关系，不许混排")
        self.assertEqual([field["kind"] for field in result["spans"]],
                         ["turn", "llm_call", "tool_call"])
        self.assertIsNone(result["spans"][0]["parent_span_id"])
        self.assertEqual(result["spans"][1]["parent_span_id"], result["spans"][0]["span_id"])
        self.assertEqual(self.turns(), before, "trace_query 只读，不许产生轮次")

    def test_unknown_session_is_an_empty_trace(self):
        result = trace_query(self.db, "s-不存在", "demo")
        self.assertIsNone(result["trace_id"])
        self.assertEqual(result["spans"], [])
        # 首次打开会补种子行（store/session），但**不许**产生轮次或 span：
        # "只读"在这里的定义是"不碰对话数据"，不是"一个字节都不写"。
        self.assertEqual(self.turns(), 0)


class TestP9KnownGap(_TempDb):
    """P9 在"一次调用一个 Session"的形状下**检不出来** —— 已知缺口，钉在这里。"""

    def test_alternating_stateless_drivers_interleave_with_no_signal(self):
        """两个"每次调用新建 Session"的驱动交替写：两条对话混进同一条 turn 链，
        而**一次 ``concurrent_driver`` 都不出现**。

        为什么这条能成立：``_check_foreign_driver`` 需要"同一条 Session 里两次观察"
        才能定案，而每次调用都是全新的 Session —— 检出窗口根本不存在。库里的每一行
        都合法（发号是串行的、轮次连续），所以没有任何一层会不满意。

        这不是 bug，是部署约束：**MCP 服务必须是该 store 的唯一写者**。
        工具描述里必须照这个说，别写"某侧会永久停写"——那句话在这个形状下是假的。
        """
        reasons: list[str | None] = []

        def mcp_driver(text: str) -> None:
            memory_assemble(self.db, "demo", text)          # 一次调用一个 Session

        def local_driver(text: str) -> None:
            store = SqliteStore(self.db, store_id="demo")
            session = Session.open(store=store)
            try:
                payload = session.send(text)
                reasons.append(payload.degrade_reason)
            finally:
                session.close()

        mcp_driver("MCP-1")
        local_driver("LOCAL-1")
        mcp_driver("MCP-2")
        local_driver("LOCAL-2")

        store = SqliteStore(self.db, store_id="demo")
        store.open()
        try:
            texts = [turn.user_text for turn in store.read_turns(1, 4)]
        finally:
            store.close()
        self.assertEqual(texts, ["MCP-1", "LOCAL-1", "MCP-2", "LOCAL-2"],
                         "两条对话真的被混进了同一条 turn 链（正是缺口本身）")
        self.assertNotIn("concurrent_driver", reasons,
                         "检出竟然生效了：如果这条红，说明检测被加强了 —— "
                         "请同时改 mcp_server 里那段『检出窗口不存在』的说明")

    def test_long_lived_sessions_still_detect_the_second_driver(self):
        """对照：两个**长驻** Session 交替 send，检出仍然有效。

        没有这条，"上面那条没检出"就分不清是"形状架空了检测"还是"检测压根坏了"。
        """
        from ctxlattice import MemoryStore

        store = MemoryStore(store_id="p9", session_id="a", top_text="把 C1 做完")
        left = Session.open(store=store)
        right = Session.open(store=store)
        degraded_seen = []
        try:
            for index in range(1, 5):
                degraded_seen.append(left.send("A-%d" % index).degraded)
                degraded_seen.append(right.send("B-%d" % index).degraded)
        finally:
            left.close()
            right.close()
        self.assertTrue(any(degraded_seen),
                        "两个长驻驱动交替写竟然一次都没标降级：检出真的坏了，"
                        "那时上面那条『缺口』的结论就站不住了")


class TestMcpPackageDiscipline(unittest.TestCase):
    def test_only_public_surface_and_stdlib_are_imported(self):
        """``mcp_server`` 只 import 公开面 + 标准库，且**不许**碰 ``sqlite3``。

        理由与「只有 store_sqlite 能 import sqlite3」同一条：换存储实现时，
        "哪里依赖 SQLite"必须是一个 grep 出答案的问题。而 ``from ctxlattice.span
        import ...`` 这类**子模块**导入等于绕过公开面 —— 公开面之外的符号没有
        版本承诺，改它的时候没人知道自己弄坏了 MCP。
        """
        files = sorted(os.path.join(PACKAGE_DIR, name)
                       for name in os.listdir(PACKAGE_DIR) if name.endswith(".py"))
        self.assertTrue(files, "扫不到 mcp_server 的源码：这条用例在空扫描下也会绿")
        offenders: list[str] = []
        for path in files:
            for name in sorted(_imports(path)):
                top = name.split(".")[0]
                if top in FORBIDDEN_MODULES:
                    offenders.append("%s: %s" % (os.path.basename(path), name))
                elif top not in ALLOWED_MODULES:
                    offenders.append("%s: %s" % (os.path.basename(path), name))
                elif top == "ctxlattice" and name != "ctxlattice":
                    offenders.append("%s: %s（子模块，不是公开面）"
                                     % (os.path.basename(path), name))
        self.assertEqual(offenders, [], "mcp_server 出现了越界 import：%s" % offenders)

    def test_mcp_sdk_is_imported_lazily(self):
        """``mcp`` 只许出现在函数体里：否则没装它就连 ``tools`` 都 import 不了。

        两头都要断言：模块体里**没有** ``mcp``（不过早依赖），而源码里**确实有**
        ``from mcp.server.fastmcp import FastMCP``（不是靠"根本没写"混过前一条）。
        """
        files = sorted(os.path.join(PACKAGE_DIR, name)
                       for name in os.listdir(PACKAGE_DIR) if name.endswith(".py"))
        eager = ["%s: %s" % (os.path.basename(path), name)
                 for path in files
                 for name in sorted(_module_level_imports(path))
                 if name.split(".")[0] == "mcp"]
        self.assertEqual(eager, [], "``mcp`` 在模块体里被 import 了：tools 会失去离线可测性")
        self.assertIn("mcp.server.fastmcp", _imports(os.path.join(PACKAGE_DIR, "__init__.py")),
                      "源码里找不到 FastMCP 的导入：上面那条'没在模块体里'是空跑")

    def test_missing_optional_dependency_is_translated(self):
        """没装 ``mcp`` 时抛的必须是**能照着做**的一句话，而不是 ``No module named``。"""
        import mcp_server

        try:
            import mcp.server.fastmcp  # noqa: F401
        except ImportError:
            with self.assertRaises(ImportError) as caught:
                mcp_server.build_server("whatever.db", "demo")
            message = str(caught.exception)
            self.assertIn("ctxlattice[mcp]", message)
            self.assertIn("pip install", message)
            from mcp_server.__main__ import main
            self.assertEqual(main(["--db", "whatever.db", "--store", "demo"]), 2,
                             "缺依赖时 `python -m mcp_server` 应当以非 0 退出而不是崩栈")
        else:                                    # pragma: no cover - 装了 mcp 的环境
            self.skipTest("本环境装了 mcp：翻译分支无法在这条路径上验证")


if __name__ == "__main__":
    unittest.main(verbosity=2)
