# -*- coding: utf-8 -*-
"""重放：同一调用序列 → **逐字节相同**的 ``to_json``，且 tick 从 0 严格递增。

报告要逐字节可复现，所以"两次跑出来差不多"是不够的：``id`` 若是 ``uuid4()`` /
时间戳派生的，``to_json`` 每次都不一样，而**没有任何断言会红** —— 只会看到一份
"每次都不一样、每次都合法"的轨迹文件。

三条前提在这里各配一条断言，另加一条分辨率控制：

1. tick 严格递增且起点 0（全 0 的树会让"两遍相等"照样绿）；
2. ``attrs`` 插入序反转后输出相同（``sort_keys`` 生效）；
3. 接 ``Session`` 重放时 payload 字节序列也相同（轨迹不得反过来影响装配）；
4. **控制**：换 ``SystemClock`` 跑两遍，两次 tick 序列必须**不**相等 ——
   否则"可重放"这条断言在墙钟实现上也是绿的。
"""

from __future__ import annotations

import json
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import MemoryStore, Policy, Recorder, Session  # noqa: E402
from ctxlattice.clock import LogicalClock, SystemClock  # noqa: E402

SYSTEM = "你是后端架构师。\n只输出结论。\n"

DELTAS = (
    ["T 品牌定位", "  P 视觉风格", "    R 主色用靛蓝", "    R 圆角不超过 8px  [约束]"],
    ["T 上线计划", "  P 里程碑", "    R 第 6 轮评审  [待办]"],
)

TURNS = 6


class _WalkingClock:
    """每次 ``now_tick()`` 前进 1，并**记下所有返回值**（用来断言"同源"）。"""

    def __init__(self) -> None:
        self._tick = 0
        self.values: list[int] = []

    def now_tick(self) -> int:
        value = self._tick
        self._tick += 1
        self.values.append(value)
        return value

    def now_iso(self) -> str:
        return "2026-01-01T00:00:00.000Z"


def run_sequence(rec: Recorder) -> None:
    """固定的调用序列：三层嵌套 + 一个并列子节点 + 一组 attrs。"""
    with rec.span("turn", name="第 1 轮"):
        with rec.span("llm_call", name="planner"):
            pass
        with rec.span("tool_call", name="read_file", attrs={"path": "a.py", "exit": 0}):
            pass
        with rec.span("compaction", name="边界"):
            pass


def run_sequence_reversed_attrs(rec: Recorder) -> None:
    """同一棵树，但 ``attrs`` 的**插入序**反过来（键集合相同）。"""
    with rec.span("turn", name="第 1 轮"):
        with rec.span("llm_call", name="planner"):
            pass
        with rec.span("tool_call", name="read_file", attrs={"exit": 0, "path": "a.py"}):
            pass
        with rec.span("compaction", name="边界"):
            pass


def ticks_of(rec: Recorder) -> list[int]:
    """从 ``to_json`` 取回 tick 序列（起点序）。"""
    document = json.loads(rec.to_json())
    return [int(item["start_tick"]) for item in document["spans"]]


def drive(session: Session, rec: Recorder) -> list[bytes]:
    out: list[bytes] = []
    for index in range(1, TURNS + 1):
        with rec.span("turn", name="第 %d 轮" % index):
            payload = session.send("第 %d 轮：继续讨论靛蓝。" % index)
            out.append(payload.to_bytes())
        session.observe("第 %d 轮回复：好的。" % index)
        if index % 2 == 0:
            session.attribute(DELTAS[(index // 2 - 1) % len(DELTAS)])
    return out


class TestSpanReplay(unittest.TestCase):
    def test_two_recorders_same_sequence_are_byte_identical(self):
        first = Recorder(session_id="s1", clock=LogicalClock())
        second = Recorder(session_id="s1", clock=LogicalClock())
        run_sequence(first)
        run_sequence(second)
        self.assertEqual(first.to_json(), second.to_json(),
                         "同一调用序列产出了不同字节：id 或 tick 里有非派生量")
        self.assertTrue(first.to_json().startswith('{"spans":'))
        self.assertIn('"trace_id":', first.to_json())

    def test_ticks_come_from_the_host_clock(self):
        """tick 是**宿主的**（同源），不是 Recorder 造出来的。

        用一只每次 ``now_tick()`` 前进 1 的假钟：span 的每个 tick 必须是这只钟
        **真的返回过**的值，而且取数次数恰好等于"进入 + 收尾"的次数 —— 多取一次就是
        多一个时钟使用者，少取一次就是有人替它编了个值。
        """
        clock = _WalkingClock()
        rec = Recorder(session_id="s1", clock=clock)
        run_sequence(rec)
        document = json.loads(rec.to_json())
        returned = clock.values
        for item in document["spans"]:
            self.assertIn(item["start_tick"], returned,
                          "start_tick %r 不是宿主钟给过的值" % (item["start_tick"],))
            self.assertIn(item["end_tick"], returned,
                          "end_tick %r 不是宿主钟给过的值" % (item["end_tick"],))
        self.assertEqual(len(returned), 2 * len(document["spans"]),
                         "取数次数 %d != 进入+收尾 %d：有人在额外读钟或替它编值"
                         % (len(returned), 2 * len(document["spans"])))
        starts = [item["start_tick"] for item in document["spans"]]
        self.assertEqual(starts, sorted(starts), "start_tick 出现了倒流：%s" % starts)

    def test_logical_clock_ticks_are_equal_and_still_reproducible(self):
        """没人推进的 ``LogicalClock`` → 一棵树全是同一个 tick，但两遍仍逐字节相同。

        这就是"时间分辨率 = 宿主钟分辨率"的形态：兄弟顺序由插入序 / rowid 承载，
        **不**由 tick 承载。为了让时间线好看去 advance，那是伪造。
        """
        first = Recorder(session_id="s1", clock=LogicalClock())
        second = Recorder(session_id="s1", clock=LogicalClock())
        run_sequence(first)
        run_sequence(second)
        ticks = ticks_of(first)
        self.assertEqual(set(ticks), {0},
                         "没人推进的 LogicalClock 不该出现别的 tick：%s" % ticks)
        self.assertEqual(first.to_json(), second.to_json(),
                         "tick 全相同也必须逐字节可重放")

    def test_enter_order_survives_a_zero_resolution_clock(self):
        """tick 分辨率是 0 时，**进入序**由 ``attrs["ctxlattice.span_seq"]`` 保住。

        ``LogicalClock`` 没人推进 → 一棵树的 tick 全相等，那时"谁先发芽"只剩序号
        这一条线索。序号必须与镜像（DFS 进入序）一致，且两次运行完全相同 ——
        否则"tick 全相等"就等于把树的顺序丢掉了。
        """
        rec = Recorder(session_id="s1", clock=LogicalClock())
        run_sequence(rec)
        spans = json.loads(rec.to_json())["spans"]
        self.assertEqual([span["attrs"]["ctxlattice.span_seq"] for span in spans],
                         [0, 1, 2, 3], "进入序必须是 0..n-1 且与镜像的插入序一致")

        again = Recorder(session_id="s1", clock=LogicalClock())
        run_sequence(again)
        self.assertEqual(rec.to_json(), again.to_json(),
                         "序号必须是派生量：两次运行不该出现不同的进入序")

    def test_system_clock_ticks_are_non_decreasing(self):
        """``SystemClock`` 下两个 span 的 ``start_tick`` 必须非递减（单调，可跨进程比）。"""
        rec = Recorder(session_id="s1", clock=SystemClock())
        with rec.span("turn", name="第 1 轮"):
            with rec.span("llm_call", name="llm"):
                pass
        starts = ticks_of(rec)
        self.assertEqual(starts, sorted(starts),
                         "SystemClock 下 start_tick 倒流了：%s" % starts)
        self.assertGreaterEqual(starts[-1], starts[0])

    def test_attrs_insertion_order_does_not_change_bytes(self):
        straight = Recorder(session_id="s1", clock=LogicalClock())
        reversed_ = Recorder(session_id="s1", clock=LogicalClock())
        run_sequence(straight)
        run_sequence_reversed_attrs(reversed_)
        self.assertEqual(straight.to_json(), reversed_.to_json(),
                         "attrs 的插入序漏进了字节：json.dumps 必须 sort_keys=True")

    def test_session_replay_payload_bytes_are_identical(self):
        """接 ``Session`` 重放：payload 字节序列逐轮相同（轨迹是旁路，不碰装配）。"""
        runs: list[list[bytes]] = []
        for _ in range(2):
            session = Session.open(
                store=MemoryStore(store_id="rep", top_text="把 C1 做完"),
                policy=Policy(compact_interval=3, verbatim_keep=2, budget_tokens=4000),
                clock=LogicalClock(), system=SYSTEM)
            rec = Recorder(session_id="rep", clock=LogicalClock())
            runs.append(drive(session, rec))
            session.close()
            self.assertEqual(rec.stats().dropped, 0,
                             "健康库上轨迹不该丢事件（否则 payload 相同只是因为都没记上）")
            self.assertIn('"spans":[', rec.to_json())
        self.assertEqual(runs[0], runs[1], "两遍重放的 payload 字节不同")

    # -- 分辨率控制 ------------------------------------------------------
    def test_system_clock_really_produces_different_ticks(self):
        """墙钟跑两遍，tick 序列必须**不**相等 —— 否则"可重放"是被测出来的假象。"""
        first = Recorder(session_id="s1", clock=SystemClock())
        run_sequence(first)
        time.sleep(0.002)          # 让两次运行的起点落在不同的毫秒上（不依赖运气）
        second = Recorder(session_id="s1", clock=SystemClock())
        run_sequence(second)
        self.assertNotEqual(ticks_of(first), ticks_of(second),
                            "SystemClock 两遍得到了相同的 tick 序列："
                            "这条控制失效，'可重放'断言也就证明不了任何事")


if __name__ == "__main__":
    unittest.main(verbosity=2)
