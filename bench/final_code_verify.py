# -*- coding: utf-8 -*-
"""功能验证第 1 步：基于一次真实运行的对话状态，请模型输出「当前最终完整可编译代码」。

用法：
  CTX_API_KEY=... python bench/final_code_verify.py \
      --result bench/results/2026-12-24-real-api-v6ast/deepseek-v4.1-flash-1214.json \
      --arms A,B --max-tokens 8192 \
      --out bench/results/2026-12-24-real-api-v6ast/verify/final_code_1214.json

只做两件事：重建两臂的最终 messages（与评测脚本完全同一格式），各追加一条
「输出当前最终完整代码」的 user 消息，调用 API 并按同单价记账。
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from real_api_eval import (  # noqa: E402
    DEFAULT_URL, MEMORY_GUIDE_AST, MEMORY_GUIDE_B, PRICES, SYSTEM_BASE,
    _cost, _post, _thinking_param, _usage,
)

FINAL_ASK_A = (
    "以上是前 20 轮的全部开发记录。请输出**当前最终版本的完整可编译代码**：一个完整的"
    "单文件 C++17 源文件（包含所有头文件、结构体、函数与 main，不得省略任何函数体，"
    "不得写「保持不变」「见上轮」「略」），并附 Makefile。\n"
    "格式：先给一个 ```cpp 完整代码块，再给一个 ```makefile 代码块（如无 Makefile 可省略），"
    "最后用 3-5 行说明 coordinator / worker / client 的启动参数示例。\n"
    "只输出代码与这几行说明。"
)

FINAL_ASK_B = (
    "以上是前 20 轮的全部开发记录（每轮为需求 + 归档摘要）。请依据这些归档摘要，"
    "输出**当前最终版本的完整可编译代码**：一个完整的单文件 C++17 源文件（包含所有头文件、"
    "结构体、函数与 main，不得省略任何函数体，不得写「保持不变」「见上轮」「略」），并附 Makefile。\n"
    "格式：先给一个 ```cpp 完整代码块，再给一个 ```makefile 代码块（如无 Makefile 可省略），"
    "最后用 3-5 行说明 coordinator / worker / client 的启动参数示例。\n"
    "只输出代码与这几行说明。"
)


def build_messages(result: dict, arm: str) -> list:
    assert result.get("b_compressor_mode") == "ast"
    if arm == "A":
        msgs = [{"role": "system", "content": SYSTEM_BASE}]
        for t in result["arms"]["A"]["turns"]:
            msgs.append({"role": "user", "content": t["user"]})
            msgs.append({"role": "assistant", "content": t["assistant_content"]})
        msgs.append({"role": "user", "content": FINAL_ASK_A})
        return msgs
    msgs = [{"role": "system", "content": SYSTEM_BASE + "\n\n" + MEMORY_GUIDE_AST}]
    for t in result["arms"]["B"]["turns"]:
        msgs.append({"role": "user",
                     "content": "【第%02d轮 · 需求】\n%s" % (t["turn"], t["user"])})
        msgs.append({"role": "user",
                     "content": "【第%02d轮 · 归档摘要（原文已省略）】\n%s"
                                % (t["turn"], t.get("summary") or "")})
    msgs.append({"role": "user",
                 "content": "【第21轮 · 当前需求】\n%s\n\n"
                            "请直接输出本轮的改动要点与 ```cpp 代码（不要写归档摘要）。"
                            % FINAL_ASK_B})
    return msgs


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--result", required=True)
    ap.add_argument("--arms", default="A,B")
    ap.add_argument("--max-tokens", type=int, default=8192)
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    key = os.environ.get("CTX_API_KEY", "")
    if not key:
        print("missing CTX_API_KEY", file=sys.stderr)
        return 2
    result = json.load(open(args.result, encoding="utf-8"))
    model = result["model"]
    assert model in PRICES

    out = {"model": model, "source_result": args.result, "arms": {}}
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    for arm in args.arms.split(","):
        msgs = build_messages(result, arm)
        resp = _post(args.url, key, {
            "model": model, "messages": msgs, "max_tokens": args.max_tokens,
            "temperature": 0.0, **_thinking_param(model),
        })
        if not resp.get("ok"):
            out["arms"][arm] = {"error": resp.get("error")}
            print(arm, "ERROR", resp.get("error"), flush=True)
            continue
        d = resp["data"]
        u = _usage(d)
        cost = _cost(model, u)
        choice = (d.get("choices") or [{}])[0]
        content = (choice.get("message") or {}).get("content") or ""
        out["arms"][arm] = {
            "messages_chars": sum(len(m["content"]) for m in msgs),
            "usage": {k: u[k] for k in ("prompt_tokens", "completion_tokens",
                                        "cached_tokens", "total_tokens")},
            "cost_cny": round(cost, 6), "elapsed": resp["elapsed"],
            "finish_reason": choice.get("finish_reason"),
            "content": content,
        }
        print("%s done: usage=%s cost=%.4f finish=%s chars=%d" % (
            arm, out["arms"][arm]["usage"], cost, choice.get("finish_reason"),
            len(content)), flush=True)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, indent=2)
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
