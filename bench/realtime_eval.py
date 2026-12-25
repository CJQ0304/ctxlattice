# -*- coding: utf-8 -*-
"""实时记忆组件端到端评测（独立脚本，2026-12-23）。

对每个场景分别跑 A 臂（现状 AgentLoop：工具结果原文进下一步）与 B 臂
（同一 loop + MemoryComponent），用同一确定性 responder 驱动，记录每步 payload
token 与窗口内原始产物字符。

用法::

    python bench/realtime_eval.py
    python bench/realtime_eval.py --json --out bench/results/<日期>-fresh/realtime.json
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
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


def _policy() -> Policy:
    # 拉长边界间隔，保证评测窗口内不触发 F 重建，只测逐工具调用的实时外置。
    return Policy(budget_tokens=8000, compact_interval=100, verbatim_keep=50)


def _mode() -> str:
    counter = make_counter(_policy())
    return str(getattr(counter.mode, "value", counter.mode))


def _code(tag: str, lines: int) -> str:
    return "".join(
        "def %s_%03d(x):\n    value = x * %d + %d\n    return value\n"
        % (tag, i, i + 2, i) for i in range(lines))


FILES = {
    "small.txt": _code("sm", 2),
    "medium.txt": _code("md", 6),
    "medium2.txt": _code("md2", 12),
    "large2k.txt": _code("l2", 34),
    "large6k.txt": _code("l6", 102),
    "doc_a.txt": _code("doca", 30),
    "doc_b.txt": _code("docb", 30),
    "doc_c.txt": _code("docc", 30),
}


def _responder(scenario: str):
    if scenario == "plain_no_tool":
        return lambda payload: "直接回答完成。"

    if scenario.startswith("single:"):
        fname = scenario.split(":", 1)[1]

        def respond_single(payload):
            text = payload.text
            if "[tool:read_file]" not in text:
                return {"text": "读取文件",
                        "tool_calls": [{"name": "read_file", "args": fname}]}
            return "已读取，回答完毕。"
        return respond_single

    if scenario == "multi_fetch":
        names = ("doc_a.txt", "doc_b.txt", "doc_c.txt")

        def respond_multi(payload):
            text = payload.text
            done = text.count("[tool:read_file]")
            if done < len(names):
                return {"text": "读取 %s" % names[done],
                        "tool_calls": [{"name": "read_file", "args": names[done]}]}
            if ("stored sha256=" in text
                    and "[tool:mem_fetch]" not in text):
                sha = text.split("stored sha256=")[1][:16]
                return {"text": "按回执取回第一份原文",
                        "tool_calls": [{"name": "mem_fetch",
                                        "args": '{"sha256": "%s"}' % sha}]}
            return "已完成核对。"
        return respond_multi

    raise ValueError("unknown scenario: %s" % scenario)


SCENARIOS = (
    ("plain_no_tool", "无工具", ()),
    ("single:small.txt", "1 个工具结果 108B（≤256B，不外置）", ("small.txt",)),
    ("single:medium.txt", "1 个工具结果 324B", ("medium.txt",)),
    ("single:medium2.txt", "1 个工具结果 666B", ("medium2.txt",)),
    ("single:large2k.txt", "1 个工具结果 1886B", ("large2k.txt",)),
    ("single:large6k.txt", "1 个工具结果 5700B", ("large6k.txt",)),
    ("multi_fetch", "3 个产物各 1722B + 取回 1 份", ("doc_a.txt", "doc_b.txt", "doc_c.txt")),
)


def _run_arm(scenario: str, with_memory: bool, files: tuple, tmpdir: str) -> dict:
    db = os.path.join(tmpdir, "a.db" if not with_memory else "b.db")
    store = SqliteStore(db, store_id="fresh", session_id="s1")
    session = Session.open(store=store, policy=_policy())
    memory = MemoryComponent(session) if with_memory else None
    tools = {"read_file": lambda path: FILES.get(str(path), "")}
    if memory is not None:
        tools.update(memory.tools())

    responder = _responder(scenario)
    payload_tokens: list = []
    raw_chars: list = []
    contents = [FILES[name] for name in files]

    try:
        def llm(payload):
            text = payload.text
            payload_tokens.append(int(payload.token_count))
            raw_chars.append(sum(
                len(content) for content in contents if content in text))
            return responder(payload)

        result = AgentLoop(session=session, llm=llm, tools=tools,
                           budget=Budget(max_steps=10), memory=memory).run(
            "读取相关材料并回答")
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
        "inline_results": sum(step.inline for step in result.steps),
        "fallback_results": sum(step.fallback for step in result.steps),
        "payload_tokens": payload_tokens,
    }


def run_scenario(scenario: str, files: tuple) -> dict:
    tmp = tempfile.mkdtemp()
    try:
        a = _run_arm(scenario, False, files, tmp)
        b = _run_arm(scenario, True, files, tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    total_a, total_b = a["total_input_tokens"], b["total_input_tokens"]
    saving = round((1.0 - total_b / total_a) * 100.0, 2) if total_a else 0.0
    raw_a = a["raw_artifact_chars_in_window"]
    raw_b = b["raw_artifact_chars_in_window"]
    raw_saving = round((1.0 - raw_b / raw_a) * 100.0, 2) if raw_a else 0.0
    return {
        "scenario": scenario,
        "A": a,
        "B": b,
        "token_saving_pct": saving,
        "raw_chars_saving_pct": raw_saving,
    }


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="实时记忆组件端到端评测")
    ap.add_argument("--json", action="store_true", help="只输出 JSON")
    ap.add_argument("--out", default=None, help="把 JSON 写到该路径")
    args = ap.parse_args(argv)

    rows = []
    for scenario, label, files in SCENARIOS:
        r = run_scenario(scenario, files)
        r["label"] = label
        rows.append(r)

    report = {"mode": _mode(), "scenarios": rows}
    if args.out:
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(report, fh, ensure_ascii=False, indent=2, sort_keys=True)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
        return 0

    print("mode=%s" % report["mode"])
    print("%-34s %4s %8s %8s %10s %10s %10s" % (
        "场景", "臂", "步数", "总token", "峰值token", "原始字符", "外置数"))
    for r in rows:
        for key in ("A", "B"):
            arm = r[key]
            print("%-34s %4s %8d %8d %10d %10d %10d" % (
                r["label"] if key == "A" else "", key, arm["steps"],
                arm["total_input_tokens"], arm["peak_step_tokens"],
                arm["raw_artifact_chars_in_window"], arm["stored_results"]))
        print("  → 总输入降幅 %.2f%%；窗口内原始字符降幅 %.2f%%" % (
            r["token_saving_pct"], r["raw_chars_saving_pct"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
