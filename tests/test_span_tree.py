# -*- coding: utf-8 -*-
"""轨迹树的**结构**：唯一的根、无孤儿、区间包含、DFS 路径序列。

这四件事没有一条能靠"看起来对"判断：一张全平铺的表（所有 span 都是根）在库里
同样合法、同样读得出来，只是"时间花在哪一层"这个问题答不出来 —— 而报告照样打印。
所以每条断言都配一条**分辨率控制**：换成全平铺树，同一个断言函数必须失败。

孤儿那条在 SQLite 侧用 ``LEFT JOIN`` 直接问库（不经过任何解码逻辑）：
``parent_id`` 指向一个不存在的行时，树上就出现一个悬挂的引用，而
``ORDER BY start_tick, rowid`` 照样把它读出来，没有任何一层会不满意。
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

#: 期望的 DFS 路径序列（写死）。树的形状变了它就得改 —— 这就是"形状"的定义处。
EXPECTED_PATHS = (
    (("turn", "第 1 轮"),),
    (("turn", "第 1 轮"), ("llm_call", "planner")),
    (("turn", "第 1 轮"), ("llm_call", "planner"), ("tool_call", "read_file")),
    (("turn", "第 1 轮"), ("compaction", "边界")),
)

FLAT_NODES = (
    ("turn", "第 1 轮"),
    ("llm_call", "planner"),
    ("tool_call", "read_file"),
    ("compaction", "边界"),
)


def build_tree(rec: Recorder) -> None:
    """三层嵌套 + 一个同级子节点。"""
    with rec.span("turn", name="第 1 轮"):
        with rec.span("llm_call", name="planner"):
            with rec.span("tool_call", name="read_file"):
                pass
        with rec.span("compaction", name="边界"):
            pass


def build_flat(rec: Recorder) -> None:
    """同一批节点，但**全部平铺**：没有一个 span 有父。"""
    for kind, name in FLAT_NODES:
        with rec.span(kind, name=name):
            pass


def dfs_paths(spans) -> tuple[tuple[tuple[str, str], ...], ...]:
    """按 ``parent_id`` 走一遍树，产出每个节点的 ``(kind, name)`` 路径序列。

    子节点的顺序取 ``spans`` 的给定顺序（= 库的 ``ORDER BY start_tick, rowid``）：
    同一父下的兄弟按"谁先发芽"排，而不是按哈希。
    """
    children: dict[str | None, list] = {}
    for span in spans:
        children.setdefault(span.parent_id, []).append(span)
    out: list[tuple[tuple[str, str], ...]] = []

    def visit(span, path: tuple[tuple[str, str], ...]) -> None:
        current = path + ((span.kind, span.name),)
        out.append(current)
        for child in children.get(span.id, ()):
            visit(child, current)

    for root in children.get(None, ()):
        visit(root, ())
    return tuple(out)


class TestSpanTree(unittest.TestCase):
    def assert_tree_shape(self, spans) -> None:
        """结构断言。**故意不依赖任何后端**：全平铺树必须在这里失败。"""
        self.assertTrue(spans, "一条 span 都没有：这条断言在任何实现下都不会红")
        ids = {span.id for span in spans}

        roots = [span for span in spans if span.parent_id is None]
        self.assertEqual(len(roots), 1,
                         "根必须唯一（实测 %d 个：%s）"
                         % (len(roots), [(s.kind, s.name) for s in roots]))

        orphans = [span for span in spans
                   if span.parent_id is not None and span.parent_id not in ids]
        self.assertEqual(orphans, [],
                         "出现孤儿：parent_id 指向不存在的行 %s"
                         % [(s.kind, s.name, s.parent_id) for s in orphans])

        self.assertEqual(dfs_paths(spans), EXPECTED_PATHS,
                         "DFS 路径序列与写死的期望不一致：树的形状变了")

        by_id = {span.id: span for span in spans}
        for span in spans:
            self.assertGreaterEqual(span.start_tick, 0)
            if span.end_tick is not None:
                self.assertLessEqual(span.start_tick, span.end_tick,
                                     "span 的时间倒流：start %d > end %d"
                                     % (span.start_tick, span.end_tick))
                self.assertNotEqual(span.status, "unclosed",
                                    "已收尾的行不该还挂着 unclosed")
            if span.parent_id is None:
                continue
            parent = by_id[span.parent_id]
            self.assertLessEqual(parent.start_tick, span.start_tick,
                                 "父区间没有包含子的起点（父先发芽，这是外键强制的）")
            if parent.end_tick is not None:
                self.assertLessEqual(span.end_tick, parent.end_tick,
                                     "父区间没有包含子的终点（父后收尾）")

    # -- 两个后端必须都过 ------------------------------------------------
    def test_memory_store_tree(self):
        store = MemoryStore(store_id="tree", session_id="s1")
        store.open()
        rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
        build_tree(rec)
        spans = store.read_spans("s1")
        self.assert_tree_shape(spans)
        self.assertEqual(rec.stats().dropped, 0, "健康库上不该丢任何 span 事件")

    def test_sqlite_store_tree_and_no_orphan_by_join(self):
        tmp = tempfile.mkdtemp()
        try:
            store = SqliteStore(os.path.join(tmp, "t.db"), store_id="t",
                                session_id="s1", transcript_hash="a" * 64)
            store.open()
            rec = Recorder(store=store, session_id="s1", clock=LogicalClock())
            build_tree(rec)
            self.assert_tree_shape(store.read_spans("s1"))

            hanging = store._conn.execute(
                "SELECT s.id FROM span s LEFT JOIN span p ON p.id = s.parent_id"
                " WHERE s.parent_id IS NOT NULL AND p.id IS NULL").fetchall()
            self.assertEqual([row[0] for row in hanging], [],
                             "LEFT JOIN 查到悬挂的 parent_id 引用")
            self.assertEqual(
                store._conn.execute("SELECT COUNT(*) FROM span").fetchone()[0], 4)
            store.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    # -- 分辨率控制 ------------------------------------------------------
    def test_flat_tree_fails_the_same_assertions(self):
        """同一批节点全平铺 → 上面的断言函数**必须**失败。

        没有这条，"树是对的"这句话在一个把所有 span 都当根的实现上照样绿 ——
        而那正是"答不出时间花在哪一层"的形态。
        """
        store = MemoryStore(store_id="flat", session_id="s1")
        store.open()
        build_flat(Recorder(store=store, session_id="s1", clock=LogicalClock()))
        flat = store.read_spans("s1")
        self.assertEqual(len(flat), 4, "全平铺树也应当落 4 行（否则控制组本身是坏的）")
        with self.assertRaises(AssertionError):
            self.assert_tree_shape(flat)


if __name__ == "__main__":
    unittest.main(verbosity=2)
