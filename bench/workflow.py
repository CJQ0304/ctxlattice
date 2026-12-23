# -*- coding: utf-8 -*-
"""合成工作流两臂对照：A=现状 loop（工具结果原文进窗口），B=记忆 loop（外置 + 按需查询）。

用法::

    python bench/workflow.py            # 打印表格
    python bench/workflow.py --json     # 打印 JSON（测试用）
    python bench/workflow.py --out bench/results/workflow.json

口径与诚实边界（与 docs/design/ARCHITECTURE.md 附录 C 一致）：

* 输入 token 取每步 ``Payload.token_count``（与主 bench 同一计数器口径，``mode`` 见输出）；
* 合成工作流：固定 3 次 ``read_file``（每份原文约 1.6KB）+ B 臂按回执 ``mem_fetch`` 取回
  第一份原文 + 最终答案；
* B 臂比 A 臂多一次 ``mem_fetch`` 往返（多一步 ``send()+llm``），已**计入**总输入 token；
* 两臂系统提示一致（都由 ``Session`` 的同一系统提示产生），差异只在「memory 钩子 + 记忆工具」；
* 结论只在该声明场景成立，不外推到真实工作流。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:                                # 允许 `python bench/workflow.py`
    sys.path.insert(0, ROOT)

from ctxlattice import (  # noqa: E402
    AgentLoop,
    Budget,
    MemoryComponent,
    Policy,
    Session,
    SqliteStore,
    make_counter,
)

ARTIFACT_NAMES = ("file_1.txt", "file_2.txt", "file_3.txt")


def _artifact(name: str, lines: int = 40) -> str:
    return "".join(
        "line %03d of %s: payload=%s\n" % (i, name, "x" * 24) for i in range(lines))


ARTIFACTS = {name: _artifact(name) for name in ARTIFACT_NAMES}


class _Responder:
    """确定性「模型」：同一套逻辑跑两臂 —— 先读三份文件；有回执就按回执取回第一份；然后收尾。"""

    def __init__(self, names=ARTIFACT_NAMES) -> None:
        self.names = tuple(names)

    def __call__(self, payload) -> object:
        text = payload.text
        done = text.count("[tool:read_file]")
        if done < len(self.names):
            target = self.names[done]
            return {"text": "读 %s" % target,
                    "tool_calls": [{"name": "read_file", "args": target}]}
        if "stored sha256=" in text and "[tool:mem_fetch]" not in text:
            sha = text.split("stored sha256=")[1][:16]
            return {"text": "从记忆取回第一份原文",
                    "tool_calls": [{"name": "mem_fetch",
                                    "args": '{"sha256": "%s"}' % sha}]}
        return "三份文件已检查完毕。"


def _policy() -> Policy:
    return Policy(budget_tokens=8000, compact_interval=100, verbatim_keep=50)


def _mode() -> str:
    counter = make_counter(_policy())
    return str(getattr(counter.mode, "value", counter.mode))


def run_arm(with_memory: bool, tmpdir: str) -> dict:
    """跑一臂，返回该臂的测点字典。"""
    db = os.path.join(tmpdir, "wf_b.db" if with_memory else "wf_a.db")
    store = SqliteStore(db, store_id="wf", session_id="s1")
    session = Session.open(store=store, policy=_policy())
    memory = MemoryComponent(session) if with_memory else None
    tools: dict = {"read_file": lambda path: ARTIFACTS.get(str(path), "")}
    if memory is not None:
        tools.update(memory.tools())

    responder = _Responder()
    payload_tokens: list[int] = []
    raw_chars: list[int] = []
    markers = [content[:120] for content in ARTIFACTS.values()]
    try:
        def llm(payload):
            text = payload.text
            payload_tokens.append(int(payload.token_count))
            raw_chars.append(sum(
                len(content) for content, marker in zip(ARTIFACTS.values(), markers)
                if marker in text))
            return responder(payload)

        result = AgentLoop(session=session, llm=llm, tools=tools,
                           budget=Budget(max_steps=8), memory=memory).run(
            "检查三份文件并总结")
    finally:
        session.close()
        store.close()

    return {
        "arm": "B" if with_memory else "A",
        "stop_reason": result.stop_reason.value,
        "steps": len(result.steps),
        "total_input_tokens": sum(payload_tokens),
        "peak_step_tokens": max(payload_tokens) if payload_tokens else 0,
        "raw_artifact_chars_in_window": sum(raw_chars),
        "stored_results": sum(step.stored for step in result.steps),
        "fallback_results": sum(step.fallback for step in result.steps),
        "payload_tokens": payload_tokens,
    }


def run_both() -> dict:
    """在同一个临时目录里跑完 A/B 两臂，返回对照结果。"""
    tmp = tempfile.mkdtemp()
    try:
        arm_a = run_arm(False, tmp)
        arm_b = run_arm(True, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    total_a, total_b = arm_a["total_input_tokens"], arm_b["total_input_tokens"]
    saving = round((1.0 - total_b / total_a) * 100.0, 1) if total_a else 0.0
    return {
        "mode": _mode(),
        "scenario": {"artifacts": len(ARTIFACTS),
                     "artifact_chars": sum(len(c) for c in ARTIFACTS.values())},
        "A": arm_a,
        "B": arm_b,
        "token_saving_pct": saving,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="合成工作流两臂对照（记忆组件 vs 现状 loop）")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--out", default=None, help="把 JSON 写到该路径")
    args = ap.parse_args(argv)

    report = run_both()
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, sort_keys=True)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0

    print("mode=%s  场景：%d 份产物 / %d 字符" % (
        report["mode"], report["scenario"]["artifacts"],
        report["scenario"]["artifact_chars"]))
    print("%-4s %-6s %-6s %14s %12s %16s" % (
        "臂", "结束", "步数", "总输入token", "峰值步token", "窗口内原始字符"))
    for key in ("A", "B"):
        arm = report[key]
        print("%-4s %-6s %6d %14d %12d %16d" % (
            arm["arm"], arm["stop_reason"], arm["steps"],
            arm["total_input_tokens"], arm["peak_step_tokens"],
            arm["raw_artifact_chars_in_window"]))
    print("输入 token 降幅（B 相对 A，含 B 多一次查询往返）：%.1f%%"
          % report["token_saving_pct"])
    if report["mode"] != "exact":
        print("⚠️ mode=%s：估算口径，数字不与 mode=exact 的历史结果可比" % report["mode"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
