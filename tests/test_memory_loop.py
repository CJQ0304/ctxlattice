# -*- coding: utf-8 -*-
"""loop 钩子：外置 → 回执、模型经 mem_fetch 回顾、fail-open 与前缀稳定。

断言覆盖（见 docs/design/ARCHITECTURE.md 附录 C 的约定）：
* 大工具结果被外置：下一步 payload **不含**原文子串，只含回执行；
* 模型凭回执里的 sha256 调 ``mem_fetch`` 能取回原文（回顾走记忆组件）；
* 小结果保持内联；记忆工具的结果不被二次外置；
* 每步记忆输出受 ``step_budget_tokens`` 封顶（超出 → 固定提示）；
* fail-open：无 atom_dir / 钩子抛异常 / 不可写 → 原文回灌，循环不炸；
* 前缀稳定（I1）：带 memory 的相邻步 payload 仍为字节前缀。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from ctxlattice import (  # noqa: E402
    AgentLoop,
    Budget,
    MemoryComponent,
    MemoryStore,
    Policy,
    Session,
    SqliteStore,
    StopReason,
    assert_prefix_stable,
)
from ctxlattice.errors import LatticeError  # noqa: E402
from ctxlattice.loop import STEP_BUDGET_NOTICE  # noqa: E402

SYSTEM = "你是后端架构师。\n只输出结论。\n"
BIG = "def _fmt_item(leaf, indent=2):\n" + "".join(
    "    branch_%03d = 'value_%03d'\n" % (i, i) for i in range(12))


def _policy() -> Policy:
    return Policy(budget_tokens=8000, compact_interval=100, verbatim_keep=50)


class _TempDb(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "loop.db")
        self.store = SqliteStore(self.db, store_id="loop")
        self.session = Session.open(store=self.store, policy=_policy(), system=SYSTEM)
        self.comp = MemoryComponent(self.session, query_max_tokens=256)
        # 预置一条语义记忆：第 1 轮即可建 plan，避免空库降级噪声干扰断言
        self.session.attribute(["T 已有偏好", "P 语言", "R 用中文回答 [约束]"])

    def tearDown(self) -> None:
        try:
            self.session.close()
        finally:
            self.store.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _loop(self, llm, tools, memory, max_steps=4):
        return AgentLoop(session=self.session, llm=llm, tools=tools,
                         budget=Budget(max_steps=max_steps), memory=memory)


class TestLoopMemory(_TempDb):
    def test_big_result_is_externalized_and_fetched_back(self):
        payloads = []

        def llm(payload):
            payloads.append(payload)
            text = payload.text
            if "[tool:read_file]" not in text:
                return {"text": "先读文件",
                        "tool_calls": [{"name": "read_file", "args": "render.py"}]}
            if "status=ok" not in text:
                sha = text.split("sha256=")[1][:16]
                return {"text": "按回执去记忆里取原文",
                        "tool_calls": [{"name": "mem_fetch",
                                        "args": '{"sha256": "%s"}' % sha}]}
            return "已按记忆原文确认"

        tools = {**self.comp.tools(), "read_file": lambda path: BIG}
        result = self._loop(llm, tools, self.comp).run("把 render 的缩进改一下")

        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual(len(result.steps), 3)
        self.assertEqual((result.steps[0].stored, result.steps[0].inline,
                          result.steps[0].fallback), (1, 0, 0))
        self.assertEqual((result.steps[1].stored, result.steps[1].inline,
                          result.steps[1].fallback), (0, 1, 0), "mem_fetch 结果不再被二次外置")

        second = payloads[1].text
        self.assertNotIn("branch_000", second, "被外置的原文不得出现在下一步 payload")
        self.assertIn("[tool:read_file] stored sha256=", second)
        self.assertRegex(second, r"stored sha256=[0-9a-f]{16} path=T\d+/P\d+\.\d+ bytes=\d+ \| read: mem_fetch sha256=[0-9a-f]{16}")

        # 模型真的通过记忆组件把原文取回来了（在下一步 payload 里可见）
        third = payloads[2].text
        self.assertIn("status=ok", third)
        self.assertIn("branch_000", third)
        self.assertIn("mem_fetch", third)

    def test_small_result_stays_inline(self):
        payloads = []

        def llm(payload):
            payloads.append(payload)
            text = payload.text
            if "[tool:read_file]" not in text:
                return {"text": "", "tool_calls": [{"name": "read_file", "args": "a.py"}]}
            return "完成"

        tools = {**self.comp.tools(), "read_file": lambda path: "short result"}
        result = self._loop(llm, tools, self.comp).run("看看 a.py")
        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual((result.steps[0].stored, result.steps[0].inline,
                          result.steps[0].fallback), (0, 1, 0))
        self.assertIn("[tool:read_file] short result", payloads[1].text)

    def test_memory_tool_result_is_not_reingested(self):
        payloads = []

        def llm(payload):
            payloads.append(payload)
            text = payload.text
            if "[tool:mem_query]" not in text:
                return {"text": "", "tool_calls": [{"name": "mem_query", "args": ""}]}
            return "完成"

        self.session.attribute(["T 偏好", "P 语言", "R 用中文回答 [约束]"])
        tools = self.comp.tools()
        result = self._loop(llm, tools, self.comp).run("翻一下记忆")
        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual((result.steps[0].stored, result.steps[0].inline,
                          result.steps[0].fallback), (0, 1, 0))
        self.assertIn("level=skeleton", payloads[1].text)
        purposes = [p.name for t in self.store.snapshot().topics for p in t.purposes]
        self.assertNotIn("工具 mem_query", purposes, "记忆工具结果被误当成工作流产物外置了")

    def test_step_budget_caps_memory_outputs(self):
        for i in range(1, 20):
            self.session.attribute(["T 主题%02d 名字更长一点" % i, "P 目的%02d" % i])
        probe = self.comp.query()
        cost = self.comp.count_tokens(probe.text)
        self.assertGreater(cost, 64, "骨架结果要足够大，才能让 cost+1 < 2*cost 成立")
        self.comp.step_budget_tokens = cost + 1
        payloads = []

        def llm(payload):
            payloads.append(payload)
            text = payload.text
            if "[tool:mem_query]" not in text:
                return {"text": "", "tool_calls": [
                    {"name": "mem_query", "args": ""},
                    {"name": "mem_query", "args": ""},
                ]}
            return "完成"

        self.session.attribute(["T 偏好", "P 语言", "R 用中文回答 [约束]"])
        result = self._loop(llm, self.comp.tools(), self.comp).run("查两次")
        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual(result.steps[0].inline, 2)
        next_text = payloads[1].text
        self.assertIn("[tool:mem_query] [mem] rev=", next_text, "第一条应当原样回灌")
        self.assertIn("[tool:mem_query] " + STEP_BUDGET_NOTICE, next_text,
                      "第二条超出每步预算 → 替换为固定提示")

    def test_prefix_stable_with_memory_attached(self):
        # 预置一条语义记忆 → 第 1 轮建 plan（COLD_START 边界），之后都是非边界轮
        self.session.attribute(["T 偏好", "P 语言", "R 用中文回答 [约束]"])
        payloads = []

        def llm(payload):
            payloads.append(payload)
            text = payload.text
            if "[tool:read_file]" not in text:
                return {"text": "", "tool_calls": [{"name": "read_file", "args": "r.py"}]}
            if "status=ok" not in text:
                sha = text.split("sha256=")[1][:16]
                return {"text": "", "tool_calls": [
                    {"name": "mem_fetch", "args": '{"sha256": "%s"}' % sha}]}
            return "完成"

        tools = {**self.comp.tools(), "read_file": lambda path: BIG}
        result = self._loop(llm, tools, self.comp).run("读一下")
        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual(len(payloads), 3)
        self.assertFalse(payloads[1].boundary, "第 2 步不该再是边界轮")
        self.assertFalse(payloads[2].boundary, "第 3 步不该再是边界轮")
        assert_prefix_stable(payloads[0], payloads[1])
        assert_prefix_stable(payloads[1], payloads[2])

    def test_existing_loop_behaviour_unchanged_without_memory(self):
        flips = {"n": 0}

        def llm(payload):
            flips["n"] += 1
            if flips["n"] == 1:
                return {"text": "", "tool_calls": [{"name": "read_file", "args": "r.py"}]}
            return "完成"

        result = AgentLoop(
            session=self.session, llm=llm,
            tools={"read_file": lambda path: BIG},
            budget=Budget(max_steps=3)).run("读一下")
        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual((result.steps[0].stored, result.steps[0].inline,
                          result.steps[0].fallback), (0, 1, 0), "无 memory 时计数走 inline")


class TestFailOpen(unittest.TestCase):
    def test_no_atom_dir_falls_back_to_raw(self):
        store = MemoryStore(store_id="loopnoatom", session_id="s1")
        session = Session.open(store=store, policy=_policy(), system=SYSTEM)
        session.attribute(["T 已有", "P 状态", "R 占位"])
        payloads = []
        try:
            comp = MemoryComponent(session)
            tools = {**comp.tools(), "read_file": lambda path: BIG}

            def llm(payload):
                payloads.append(payload)
                if "[tool:read_file]" not in payload.text:
                    return {"text": "", "tool_calls": [{"name": "read_file", "args": "r.py"}]}
                return "完成"

            result = AgentLoop(session=session, llm=llm, tools=tools,
                               budget=Budget(max_steps=3), memory=comp).run("读一下")
        finally:
            session.close()
        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual((result.steps[0].stored, result.steps[0].inline,
                          result.steps[0].fallback), (0, 0, 1))
        self.assertIn("branch_000", payloads[1].text, "fail-open 必须回原文，不能丢结果")
        self.assertNotIn("stored sha256=", payloads[1].text)

    def test_broken_memory_hook_falls_back_to_raw(self):
        tmp = tempfile.mkdtemp()
        store = MemoryStore(store_id="broken", session_id="s1")
        session = Session.open(store=store, policy=_policy(), system=SYSTEM)
        session.attribute(["T 已有", "P 状态", "R 占位"])
        payloads = []

        class _BrokenMemory:
            tool_names = ()
            step_budget_tokens = 128

            def count_tokens(self, text):
                return len(text)

            def handle_tool_result(self, tool, args, result):
                raise RuntimeError("hook exploded")

        try:
            def llm(payload):
                payloads.append(payload)
                if "[tool:read_file]" not in payload.text:
                    return {"text": "", "tool_calls": [{"name": "read_file", "args": "r.py"}]}
                return "完成"

            result = AgentLoop(
                session=session, llm=llm,
                tools={"read_file": lambda path: BIG},
                budget=Budget(max_steps=3), memory=_BrokenMemory()).run("读一下")
        finally:
            session.close()
            shutil.rmtree(tmp, ignore_errors=True)
        self.assertIs(result.stop_reason, StopReason.FINAL)
        self.assertEqual(result.steps[0].fallback, 1)
        self.assertIn("branch_000", payloads[1].text)


class TestConfigValidation(unittest.TestCase):
    def test_loop_rejects_broken_memory(self):
        store = MemoryStore(store_id="cfg", session_id="s1")
        session = Session.open(store=store, policy=_policy(), system=SYSTEM)
        try:
            with self.assertRaises(LatticeError):
                AgentLoop(session=session, llm=lambda p: "ok", tools={},
                          memory=object())
            with self.assertRaises(LatticeError):
                AgentLoop(session=session, llm=lambda p: "ok", tools={},
                          memory={})
        finally:
            session.close()

    def test_component_config_validation(self):
        store = MemoryStore(store_id="cfg2", session_id="s1")
        session = Session.open(store=store, policy=_policy(), system=SYSTEM)
        try:
            with self.assertRaises(LatticeError):
                MemoryComponent(session, inline_threshold=-1)
            with self.assertRaises(LatticeError):
                MemoryComponent(session, query_max_tokens=10)
            with self.assertRaises(LatticeError):
                MemoryComponent(session, step_budget_tokens=True)
            with self.assertRaises(LatticeError):
                MemoryComponent(session, workflow_topic="含[方括号]")
            with self.assertRaises(LatticeError):
                MemoryComponent(session, counter=object())
        finally:
            session.close()


def _readme_memory_block() -> str:
    readme = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                          "README.md")
    with open(readme, encoding="utf-8") as fh:
        text = fh.read()
    start = text.index("## 记忆组件")
    fence = text.index("```python", start)
    body = fence + len("```python")
    end = text.index("```", body)
    return text[body:end]


class TestReadmeMemoryBlockRunsVerbatim(unittest.TestCase):
    def test_block_is_extracted_from_the_right_section(self):
        code = _readme_memory_block()
        self.assertIn("MemoryComponent(", code)
        self.assertIn("AgentLoop(", code)
        self.assertEqual(code.count("```"), 0)

    def test_block_actually_runs(self):
        namespace: dict = {"__name__": "__readme_memory_example__"}
        cwd = os.getcwd()
        tmp = tempfile.mkdtemp()
        os.chdir(tmp)
        try:
            exec(compile(_readme_memory_block(), "<README 记忆组件>", "exec"),
                 namespace)                      # noqa: S102 - 被测对象就是它
        finally:
            os.chdir(cwd)
        try:
            result = namespace.get("result")
            self.assertIsNotNone(result, "示例没有留下 result")
            self.assertEqual(result.stop_reason.value, "final")
            self.assertEqual(len(result.steps), 3, "读文件 → 取回原文 → 最终答案")
            self.assertEqual(result.steps[0].stored, 1)
            self.assertEqual(result.steps[1].inline, 1)
            store = SqliteStore(os.path.join(tmp, "memory.db"), store_id="demo",
                                session_id="s1", read_only=True)
            store.open()
            try:
                snap = store.snapshot()
            finally:
                store.close()
            self.assertIn("工作流上下文", [t.name for t in snap.topics])
            self.assertTrue(any(
                leaf.kind == "E"
                for t in snap.topics for p in t.purposes for leaf in p.leaves),
                "示例跑完库里应当留下一个 E 节点")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestWorkflowBenchTwoArms(unittest.TestCase):
    def test_memory_arm_uses_fewer_input_tokens(self):
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        proc = subprocess.run(
            [sys.executable, os.path.join(root, "bench", "workflow.py"), "--json"],
            cwd=root, capture_output=True, text=True, timeout=180)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        report = json.loads(proc.stdout)
        a, b = report["A"], report["B"]
        self.assertEqual(a["stop_reason"], "final")
        self.assertEqual(b["stop_reason"], "final")
        self.assertEqual(a["stored_results"], 0)
        self.assertGreater(b["stored_results"], 0, "B 臂应当把工具结果外置为回执")
        self.assertEqual(b["fallback_results"], 0)
        self.assertLess(b["total_input_tokens"], a["total_input_tokens"])
        self.assertLess(b["raw_artifact_chars_in_window"], a["raw_artifact_chars_in_window"])
        self.assertGreater(report["token_saving_pct"], 0.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
