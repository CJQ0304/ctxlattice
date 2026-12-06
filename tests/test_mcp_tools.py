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
import hashlib
import os
import shutil
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import Recorder, Session, SqliteStore  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402
from ctxlattice.errors import StoreError  # noqa: E402
from mcp_server.tools import (  # noqa: E402
    _entry,
    close_all,
    memory_assemble,
    memory_write,
    trace_query,
)

PACKAGE_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                           "mcp_server")

#: ``mcp_server`` 允许 import 的顶层模块：标准库 + ``ctxlattice`` 的**公开面**
#: + ``mcp``（这正是本包要包的那个可选依赖）。
ALLOWED_MODULES = {"__future__", "argparse", "dataclasses", "mcp", "os", "sys",
                   "threading", "typing", "ctxlattice"}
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


def _derived_trace_id(session_id: str) -> str:
    """独立算一遍 trace_id（**不复用**被测实现里的那个函数）。

    自己算才有分辨力：如果直接调 ``ctxlattice.derive_trace_id``，那条断言就变成
    "实现等于它自己"。
    """
    return hashlib.sha256(
        b"ctxspan1\x1f" + session_id.encode("utf-8")).hexdigest()[:32]


class _TempDb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "mcp.db")

    def tearDown(self) -> None:
        # 长驻会话会把文件的句柄一直握着 —— 不先关掉，Windows 上这个目录删不掉
        close_all()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _rows(self) -> tuple[int, int, int]:
        """库里的"账本"三件套：store 行数 / session 行数 / ``turn_seq`` 之和。

        拿它当"只读查询到底写没写"的判据 —— 比库文件的 mtime 可靠：WAL 下 mtime 会
        因为检查点而变，而这三样只在真的写数据时才变。用 ``sqlite3`` 直读（测试文件
        不受 mcp_server 的 import 纪律约束），顺便避免碰存储的私有成员。
        """
        conn = sqlite3.connect(self.db)
        try:
            return (
                conn.execute("SELECT COUNT(*) FROM store").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM session").fetchone()[0],
                conn.execute("SELECT COALESCE(SUM(turn_seq), 0) FROM session").fetchone()[0],
            )
        finally:
            conn.close()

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
        memory_write(self.db, "demo", ["T 甲", "  P 乙", "    R 丙"])   # 先把库建出来
        before = self._rows()
        result = trace_query(self.db, "s-不存在", "demo")
        self.assertEqual(result["spans"], [])
        # trace_id **永远派生**：它只依赖 session_id，所以"没有这个会话"与
        # "有轨迹"必须给出同一个头。返回 None 会让同一个会话两次查询对不上。
        self.assertEqual(result["trace_id"], _derived_trace_id("s-不存在"))
        self.assertEqual(self._rows(), before,
                         "只读查询改了库（种子行 / 迁移 / 任何写）")

    def test_read_only_store_rejects_write_transactions(self):
        """``read_only=True`` 的写事务必须在**开事务那一刻**就抛，不是等语句失败。"""
        memory_write(self.db, "demo", ["T 甲", "  P 乙", "    R 丙"])
        store = SqliteStore(self.db, store_id="demo", read_only=True)
        store.open()
        try:
            with self.assertRaises(StoreError):
                store.begin(write=True)
            self.assertTrue(store.read_spans("s-demo") == (),
                            "只读连接应当能读（这里会话里没有 span）")
        finally:
            store.close()

    def test_query_on_a_missing_file_returns_empty_and_creates_nothing(self):
        """"库不存在" → 空轨迹（**不建库、不抛**），且 trace_id 仍是派生值。

        "查一个还没建的库"与"查一个不存在的会话"是同一类诚实的空结果；
        顺手 CREATE 一个库才是真的错（那就不是只读了）。
        """
        missing = os.path.join(self.tmp, "不存在.db")
        result = trace_query(missing, "s-demo", "demo")
        self.assertEqual(result["spans"], [])
        self.assertEqual(len(result["trace_id"]), 32)
        self.assertEqual(result["trace_id"], _derived_trace_id("s-demo"))
        self.assertFalse(os.path.exists(missing), "只读查询把库文件建出来了")

        # ★ 同一个 session_id 的两条路径（库不存在 / 库在但该会话没有行）必须给出
        # **逐字节相同**的 trace_id：它只依赖 session_id，与库里有什么无关。
        memory_write(self.db, "demo", ["T 甲", "  P 乙", "    R 丙"])
        existing = trace_query(self.db, "s-demo", "demo")
        self.assertEqual(existing["spans"], [])
        self.assertEqual(result["trace_id"], existing["trace_id"],
                         "同一个会话的两条路径给出了两个不同的 trace_id")


class TestP9AcrossCalls(_TempDb):
    """P9 靠**进程内复用长驻 Session** 才跨调用有效 —— 这是修复过的一处缺口。"""

    def test_same_store_shares_one_long_lived_session(self):
        """同一 ``(库, store)`` 的两次调用拿到**同一个** Session 对象。

        这是停写位能跨调用生效的唯一前提：``_writes_halted`` 挂在 Session 上，
        每次新建一个就等于每次都把它清零。
        """
        memory_write(self.db, "demo", ["T 甲", "  P 乙", "    R 丙"])
        memory_write(self.db, "demo", ["T 甲", "  P 乙", "    R 丁"])
        self.assertIs(_entry(self.db, "demo").session, _entry(self.db, "demo").session,
                      "同一 (库, store) 起了两个驱动")
        # 不同 store 必须是不同的驱动（否则就是全局串行化）
        self.assertIsNot(_entry(self.db, "demo").session, _entry(self.db, "别的").session)

    def test_second_driver_is_reported_across_calls(self):
        """另一个驱动先写一轮 → 本服务的下一次调用必须报出停写（P9 检出）。

        修复前（每次调用新建 Session）这里拿到的是 ``store_writable=True`` 且四条
        轮次全部成功 —— 两条对话静默拼进同一条 turn 链。现在第一次撞上就停写，
        并把 ``degrade_reason`` 报成 ``concurrent_driver``。
        """
        first = memory_assemble(self.db, "demo", "MCP-1")
        self.assertTrue(first["store_writable"], "健康的第一次调用不该报停写")

        # 竞争驱动：另开一条 Session（本服务之外的进程 / 本地 SDK）
        rival_store = SqliteStore(self.db, store_id="demo")
        rival = Session.open(store=rival_store)
        try:
            rival.send("LOCAL-1")
        finally:
            rival.close()

        second = memory_assemble(self.db, "demo", "MCP-2")
        self.assertFalse(second["store_writable"],
                         "第二次驱动没有被发现：停写位没跨调用生效（P9 静默）")
        self.assertEqual(second["degrade_reason"], "concurrent_driver",
                         "停写的原因不是 P9：%r" % (second["degrade_reason"],))

    def test_per_call_sessions_would_not_notice(self):
        """分辨率控制：把长驻会话丢掉（= 改动前的行为）就**看不到**停写。

        没有这条，"第二次调用报了停写"分不清是"复用生效"还是"检测本来就会报"。
        """
        memory_assemble(self.db, "demo", "MCP-1")
        rival_store = SqliteStore(self.db, store_id="demo")
        rival = Session.open(store=rival_store)
        try:
            rival.send("LOCAL-1")
        finally:
            rival.close()

        close_all()                      # ← 制造"每次调用新建 Session"的旧形状
        again = memory_assemble(self.db, "demo", "MCP-2")
        self.assertTrue(again["store_writable"],
                        "丢掉长驻会话之后竟然还报停写：上面那条的分辨率就没了")
        self.assertNotEqual(again["degrade_reason"], "concurrent_driver")

    def test_long_lived_sessions_detect_the_second_driver(self):
        """对照：两个长驻 Session 交替 send，检出仍然有效（检测本身没坏）。"""
        from ctxlattice import MemoryStore

        store = MemoryStore(store_id="p9", session_id="a", top_text="把 C1 做完")
        left = Session.open(store=store)
        right = Session.open(store=store)
        reasons: list[str | None] = []
        try:
            for index in range(1, 5):
                reasons.append(left.send("A-%d" % index).degrade_reason)
                reasons.append(right.send("B-%d" % index).degrade_reason)
        finally:
            left.close()
            right.close()
        # 只断言"降级过"是不够的：``missing_assistant`` 也能让它绿（实测左臂连续几轮
        # 都是它）。必须断言**P9 那一条**真的出现了。
        self.assertIn("concurrent_driver", reasons,
                      "两个长驻驱动交替写，一次 concurrent_driver 都没报：检测坏了。"
                      "实测原因序列 %r" % (reasons,))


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
