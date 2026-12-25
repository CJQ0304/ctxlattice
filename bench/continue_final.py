# -*- coding: utf-8 -*-
"""把被 max_tokens 截断的「最终完整代码」续写完（一次或多次），合并为完整内容。

用法：
  CTX_API_KEY=... python bench/continue_final.py \
      --result bench/results/.../deepseek-v4.1-flash-1214.json \
      --final  bench/results/.../verify/final_code_1214.json \
      --arm B --max-tokens 8192 --rounds 2
"""
from __future__ import annotations

import argparse
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from real_api_eval import (  # noqa: E402
    DEFAULT_URL, PRICES, _cost, _post, _thinking_param, _usage,
)
from final_code_verify import build_messages  # noqa: E402

CONTINUE_ASK = (
    "继续从上次截断处输出剩余代码：直接从断点接着写，不要重复已输出内容，"
    "不要重新开头；写完后补上代码块结束标记（```）、Makefile 代码块与几行启动参数说明。"
)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--result", required=True)
    ap.add_argument("--final", required=True)
    ap.add_argument("--arm", required=True)
    ap.add_argument("--max-tokens", type=int, default=8192)
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    key = os.environ.get("CTX_API_KEY", "")
    if not key:
        print("missing CTX_API_KEY", file=sys.stderr)
        return 2
    res = json.load(open(args.result, encoding="utf-8"))
    fin = json.load(open(args.final, encoding="utf-8"))
    model = res["model"]
    arm = args.arm
    base_msgs = build_messages(res, arm)
    content = fin["arms"][arm]["content"]
    calls = []
    for rnd in range(args.rounds):
        msgs = base_msgs + [{"role": "assistant", "content": content},
                            {"role": "user", "content": CONTINUE_ASK}]
        resp = _post(args.url, key, {
            "model": model, "messages": msgs, "max_tokens": args.max_tokens,
            "temperature": 0.0, **_thinking_param(model),
        })
        if not resp.get("ok"):
            print("ERROR", resp.get("error"), file=sys.stderr)
            break
        d = resp["data"]
        u = _usage(d)
        choice = (d.get("choices") or [{}])[0]
        piece = (choice.get("message") or {}).get("content") or ""
        content += piece
        calls.append({"usage": u, "cost_cny": round(_cost(model, u), 6),
                      "finish_reason": choice.get("finish_reason"),
                      "chars": len(piece)})
        print("round", rnd + 1, "chars+", len(piece), "finish", choice.get("finish_reason"), flush=True)
        if choice.get("finish_reason") == "stop":
            break
    out = dict(fin)
    out["arms"][arm + "_continued"] = {
        "base": "final_code content + continuation",
        "content": content, "continuations": calls,
        "total_cost_cny": round(sum(c["cost_cny"] for c in calls), 6),
    }
    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
