# -*- coding: utf-8 -*-
"""**只写不判**（A7 / I16 / I8）：装了 Recorder 的会话与没装的会话必须产出同一批字节。

这是轨迹层能不能上线的唯一判据。轨迹只要漏进任何一条控制流，代价都不是"多记了
几行"，而是成本静默翻几倍：

* 拿「上一条 span 是 ``error``」决定要不要重压 → 每次工具报错都重压，**不报错**；
* 拿 ``span`` 参与 ``rev`` / ``body_hash`` → 每写一个 span 就 +1，
  此后每次 no-op 判定都拿错基准；
* 拿「有 unclosed span」判定"这一轮不干净" → 每轮都判失效。

所以本用例把同一份 transcript（≥13 轮，必有一次压缩）在**两个后端**上各跑两遍：
run A 不装 Recorder，run B 每轮 ``with rec.span("turn")`` 并故意留 3 条
``status='error'`` + 2 条从不收尾的 ``unclosed``。逐轮比对 payload 字节、边界标记、
``rev``、``plan.generation`` 与 ``plan.frozen_sha16``。

**分辨率控制**（run C）：调一次 ``attribute([...])`` 后 ``rev`` **必须**变 ——
否则"两遍 rev 相同"是一条恒等式（例如把 ``rev`` 写死成 0 也能过）。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import unittest
from contextlib import nullcontext

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import MemoryStore, Policy, Recorder, Session, SqliteStore  # noqa: E402
from ctxlattice.clock import LogicalClock  # noqa: E402
from ctxlattice.model import Span  # noqa: E402
from ctxlattice.span import derive_span_id  # noqa: E402

SYSTEM = "你是后端架构师。\n只输出结论。\n"

DELTAS = (
    ["T 品牌定位", "  P 视觉风格", "    R 主色用靛蓝", "    R 圆角不超过 8px  [约束]"],
    ["T 品牌定位", "  P 视觉风格", "    R 主色用靛蓝  [最新]"],
    ["T 上线计划", "  P 里程碑", "    R 第 12 轮评审  [待办]"],
    ["T 品牌定位", "  P 视觉风格", "    R 主色用靛蓝  [已废]", "    R 主色改用墨绿  [最新]"],
)

TURNS = 14
#: 故意标成 ``error`` 的轮次（3 条）。
ERROR_TURNS = (3, 7, 11)
#: 故意**从不收尾**的轮次（2 条 ``unclosed``：进程在 span 内被杀就是这个形状）。
UNCLOSED_TURNS = (5, 9)


def policy() -> Policy:
    return Policy(compact_interval=3, verbatim_keep=2, budget_tokens=4000)


def _write_unclosed(store, session_id: str, *, name: str, tick: int) -> None:
    """直接落一行 ``unclosed``（不收尾）：模拟"进程在 span 内死掉"。

    走存储层而不是 Recorder：Recorder 的 SKU 里没有"开着不管"这回事
    （``span()`` 与 ``with`` 合用），而库里必须能容纳这种行 —— 它是正确的记录。
    """
    span = Span(
        id=derive_span_id(session_id=session_id, parent_id=None, kind="turn",
                          name=name, start_tick=tick, seq=10_000 + tick),
        session_id=session_id, kind="turn", name=name, start_tick=tick,
        status="unclosed")
    with store.begin(write=True) as txn:
        txn.put_span(span)
        txn.commit()


def drive(store, session: Session, rec: Recorder | None) -> dict[str, list]:
    """跑完整个 transcript，逐轮记录四个可比量。"""
    out: dict[str, list] = {"payload": [], "boundary": [], "rev": [],
                            "generation": [], "frozen_sha16": []}
    for index in range(1, TURNS + 1):
        context = (rec.span("turn", name="第 %d 轮" % index)
                   if rec is not None else nullcontext())
        with context as handle:
            payload = session.send("第 %d 轮：讨论%s。" % (index, "靛蓝与墨绿" if index % 2 else "里程碑"))
            if handle is not None and index in ERROR_TURNS:
                handle.set_status("error")
        session.observe("第 %d 轮回复：好的。" % index)
        if index % 4 == 0:
            session.attribute(DELTAS[(index // 4 - 1) % len(DELTAS)])
        if rec is not None and index in UNCLOSED_TURNS:
            _write_unclosed(store, store.session_id, name="中断的第 %d 轮" % index,
                            tick=payload.token_count)

        snapshot = store.snapshot()
        plan = snapshot.plan
        out["payload"].append(payload.to_bytes())
        out["boundary"].append(payload.boundary)
        out["rev"].append(snapshot.rev)
        out["generation"].append(plan.generation if plan is not None else 0)
        out["frozen_sha16"].append(plan.frozen_sha16 if plan is not None else "")
    return out


class TestSpanIsAdvisoryOnly(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _memory(self, *, with_recorder: bool):
        store = MemoryStore(store_id="adv", session_id="s1", top_text="把 C1 做完")
        rec = (Recorder(store=store, session_id="s1", clock=LogicalClock())
               if with_recorder else None)
        session = Session.open(store=store, policy=policy(), clock=LogicalClock(),
                               system=SYSTEM)
        return store, rec, session

    def _sqlite(self, path: str, *, with_recorder: bool):
        store = SqliteStore(path, store_id="adv", session_id="s1",
                            top_text="把 C1 做完", transcript_hash="a" * 64)
        rec = (Recorder(store=store, session_id="s1", clock=LogicalClock())
               if with_recorder else None)
        session = Session.open(store=store, policy=policy(), clock=LogicalClock(),
                               system=SYSTEM)
        return store, rec, session

    def test_two_backends_and_two_runs_agree_on_everything_comparable(self):
        memory_plain, _r0, session0 = self._memory(with_recorder=False)
        run_a_memory = drive(memory_plain, session0, None)
        session0.close()

        memory_spanned, rec_memory, session1 = self._memory(with_recorder=True)
        run_b_memory = drive(memory_spanned, session1, rec_memory)
        session1.close()

        sqlite_plain, _r2, session2 = self._sqlite(
            os.path.join(self.tmp, "plain.db"), with_recorder=False)
        run_a_sqlite = drive(sqlite_plain, session2, None)
        session2.close()

        sqlite_spanned, rec_sqlite, session3 = self._sqlite(
            os.path.join(self.tmp, "spanned.db"), with_recorder=True)
        run_b_sqlite = drive(sqlite_spanned, session3, rec_sqlite)
        session3.close()

        # —— 第一层：装了 Recorder 与没装，四个可比量逐轮相同 ——
        for label, left, right in (
            ("MemoryStore", run_a_memory, run_b_memory),
            ("SqliteStore", run_a_sqlite, run_b_sqlite),
        ):
            for key in ("payload", "boundary", "rev", "generation", "frozen_sha16"):
                self.assertEqual(left[key], right[key],
                                 "%s：装了 Recorder 之后 %s 序列变了 —— "
                                 "轨迹漏进了控制流（A7）" % (label, key))
        # —— 第二层：两个后端之间也相同（两版行为不一致时 bench 数字不可比）——
        for key in ("payload", "boundary", "rev", "generation", "frozen_sha16"):
            self.assertEqual(run_b_memory[key], run_b_sqlite[key],
                             "两后端在 %s 序列上不一致" % key)

        # —— transcript 必须真的产生过边界，否则上面全是恒等式 ——
        self.assertTrue(any(run_b_memory["boundary"]), "这份 transcript 一次都没压缩")
        self.assertGreater(len(set(run_b_memory["generation"])), 1)

        # —— recoder 侧：3 条 error + 2 条 unclosed 必须真的落库 ——
        spans = sqlite_spanned.read_spans("s1")
        statuses = [span.status for span in spans]
        self.assertEqual(statuses.count("error"), 3, "3 条 error span 没落库")
        self.assertEqual(statuses.count("unclosed"), 2, "2 条 unclosed span 没落库")
        self.assertEqual(len(spans), TURNS + 2, "span 行数不对：%d" % len(spans))
        self.assertEqual(rec_sqlite.stats().dropped, 0)
        self.assertEqual(rec_memory.stats().dropped, 0)

    def test_attribute_really_moves_rev(self):
        """分辨率控制：``rev`` 是会变的，否则"两遍 rev 相同"是恒等式。"""
        store, _rec, session = self._memory(with_recorder=False)
        for index in range(1, 4):
            session.send("第 %d 轮：先垫三轮。" % index)
            session.observe("收到。")
        rev_before = store.snapshot().rev
        session.attribute(["T 新增事物", "  P 新增目的", "    R 新增要求"])
        rev_after = store.snapshot().rev
        session.close()
        self.assertGreater(rev_after, rev_before,
                           "attribute() 没有让 rev 前进：这条控制失效，"
                           "「两遍 rev 相同」也就证明不了任何事")


if __name__ == "__main__":
    unittest.main(verbosity=2)
