# -*- coding: utf-8 -*-
"""代码量去重复核：把「A/B 代码字符总数」里的重复输出拆出来。

    python bench/code_dedup.py            # 读 2026-12-25-real-api-v6ast 三场
    python bench/code_dedup.py --dir bench/results/2026-12-25-real-api-v6ast

背景：REAL-API-AST-REPORT.md 的「代码量对照」只统计三反引号块内字符总数。
该口径把「每轮把上一轮未改动的代码原样重贴」也算成新代码 —— kimi A 臂
每轮重贴整份单文件程序（第 4–16 轮行级重贴率 84%–96%），453,831 字符里
约 85% 是重复行。本脚本给出同一批输出的去重口径，供报告对照引用。

三个指标（只认 assistant_content 里的围栏代码块，纯标准库、逐字节确定）：
  1. total_chars   —— 20 轮代码块字符总数（与报告「代码量对照」同口径）
  2. uniq_chars    —— 全部代码行 strip 后去重，唯一行的字符总数
  3. reuse_rate    —— 每轮代码行中「在上一轮代码行集合里原样出现过」的比例，
                      再对轮次取平均（第 1 轮无上一轮，不参与）
"""
from __future__ import annotations

import argparse
import json
import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_DIR = os.path.join(ROOT, "bench", "results", "2026-12-25-real-api-v6ast")
MODELS = ["deepseek-v4.1-flash-1214", "qwen4-35b-a3b", "kimi-k3.1-pro"]

FENCE = re.compile(r"```[a-zA-Z0-9_+-]*\n(.*?)```", re.S)


def code_blocks(text: str) -> str:
    return "\n".join(FENCE.findall(text))


def lines(text: str) -> list[str]:
    return [l.strip() for l in text.splitlines() if l.strip()]


def arm_stats(turns: list[dict]) -> dict:
    codes = [code_blocks(t.get("assistant_content") or "") for t in turns]
    total = sum(len(c) for c in codes)
    uniq = set()
    for c in codes:
        uniq.update(lines(c))
    uniq_chars = sum(len(l) for l in uniq)
    reuse = []
    for prev, cur in zip(codes, codes[1:]):
        cur_lines = lines(cur)
        if not cur_lines:
            reuse.append(0.0)
            continue
        prev_set = set(lines(prev))
        reuse.append(sum(1 for l in cur_lines if l in prev_set) / len(cur_lines))
    return {
        "total_chars": total,
        "uniq_chars": uniq_chars,
        "uniq_ratio": (uniq_chars / total) if total else 0.0,
        "reuse_rate": (sum(reuse) / len(reuse)) if reuse else 0.0,
    }


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", default=DEFAULT_DIR)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    out = {}
    for m in MODELS:
        p = os.path.join(args.dir, m + ".json")
        with open(p, encoding="utf-8") as f:
            d = json.load(f)
        out[m] = {arm: arm_stats(d["arms"][arm]["turns"]) for arm in ("A", "B")}

    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    print("| 模型 | A 总字符 | B 总字符 | A 去重后 | B 去重后 | A 重贴率 | B 重贴率 | 去重后 B/A |")
    print("|---|---:|---:|---:|---:|---:|---:|---:|")
    for m in MODELS:
        a, b = out[m]["A"], out[m]["B"]
        print("| %s | %s | %s | %s | %s | %.0f%% | %.0f%% | %.0f%% |" % (
            m, f"{a['total_chars']:,}", f"{b['total_chars']:,}",
            f"{a['uniq_chars']:,}", f"{b['uniq_chars']:,}",
            a["reuse_rate"] * 100, b["reuse_rate"] * 100,
            (b["uniq_chars"] / a["uniq_chars"] * 100) if a["uniq_chars"] else 0.0,
        ))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
