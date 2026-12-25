# -*- coding: utf-8 -*-
"""真实 API 双臂测试：A=全量历史，B=记忆组件（子代理压缩摘要入上下文 + 只追加 + ctx 存原文）。

API key 只从环境变量读取，不写入任何文件或输出。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from ctxlattice import MemoryComponent, Policy, Session, SqliteStore  # noqa: E402
from ctxlattice.render import render_leaf, render_purpose_line, render_topic_line  # noqa: E402

try:
    from bench.ast_digest import digest_reply  # noqa: E402
except ImportError:  # 直接运行 bench/real_api_eval.py 时
    from ast_digest import digest_reply  # noqa: E402

DEFAULT_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions"

PRICES = {
    # CNY per 1M tokens: input, output, cached-input
    "qwen4-35b-a3b": {"in": 0.4, "out": 2.4, "cache": 0.02},
    "deepseek-v4.1-flash-1214": {"in": 2.0, "out": 8.0, "cache": 0.04},
    "deepseek-v4.1-flash-1017": {"in": 2.0, "out": 8.0, "cache": 0.04},
    "glm-5.4": {"in": 8.0, "out": 28.0, "cache": 2.0},
    "kimi-k3.1-pro": {"in": 13.0, "out": 68.0, "cache": 1.3},
    "qwen4-max": {"in": 10.0, "out": 30.0, "cache": 0.5},
}

SYSTEM_BASE = (
    "你是一名 C++ 分布式系统工程师。请使用 C++17 标准库实现，不依赖第三方库。\n"
    "这是一场连续的多轮开发对话：每轮都在上一轮已有成果的基础上继续修改和扩展，"
    "不要从零重写与上一轮无关的新项目。\n"
    "回复必须精炼：只写本轮改动要点（不超过 5 条）和本轮新增/修改的 C++ 代码片段；"
    "禁止重复上一轮未改动的代码，除非用户明确要求完整代码清单。"
    "每轮代码片段尽量控制在 120 行以内；代码用 ```cpp 代码块给出；使用中文说明。"
)

MEMORY_GUIDE_B = (
    "[记忆说明]\n"
    "本会话的历史以「每轮两条 user 消息」的形式提供：一是该轮「用户需求」，二是压缩子代理整理的"
    "「该轮归档摘要」（保留改动要点、关键类型/函数签名、协议字段、已知限制；原文全文不在上下文里）。\n"
    "你的职责不变：依据这些归档摘要与既有接口继续开发，保持函数名、结构体名、协议字段一致，"
    "不要推倒重写；摘要缺少某个细节时，选择与既有接口兼容的保守实现并简要说明假设。\n"
    "每一轮必须像普通开发一样回复：改动要点 + ```cpp 代码片段；不要输出任何「归档摘要/工作记忆」"
    "格式的内容（那是系统的记录，不是你的输出格式）。"
)


MEMORY_GUIDE_AST = (
    "[记忆说明]\n"
    "本会话的历史以「每轮两条 user 消息」的形式提供：一是该轮「用户需求」，二是确定性的"
    "「该轮归档摘要」——由规则生成的改动要点 + 代码骨架（保留 include、struct/class 字段、"
    "函数签名与关键字符串，函数体以 `{ /* 省 N 行 */ }` 省略；原文全文不在上下文里）。\n"
    "你的职责不变：依据这些归档摘要与既有接口继续开发，保持函数名、结构体名、协议字段一致，"
    "不要推倒重写；摘要缺少某个函数体细节时，选择与既有签名/改动要点兼容的保守实现并简要说明假设。"
    "每一轮必须像普通开发一样回复：改动要点 + ```cpp 代码片段；不要输出任何「归档摘要/工作记忆」"
    "格式的内容（那是系统的记录，不是你的输出格式）。"
)


COMPRESSOR_GUIDE = (
    "你是上下文压缩子代理：把给定的一轮「用户需求 + 助手回复」压成供后续轮次继续开发使用的工作记忆摘要。\n"
    "必须保留：本轮新增/修改的要点；关键类型、结构体、函数名与签名；协议字段与消息格式；"
    "端口、常量与默认值；已知限制、待办与注意事项。\n"
    "可以删去：解释性文字、重复样板、整段完整代码（代码只记接口与关键逻辑）。\n"
    "输出纯文本（可用短列表），不超过约 450 字，不要用 Markdown 代码块，不要输出分析过程。"
)


MEM_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "mem_query",
            "description": "浏览或搜索三层键树记忆（T 事物 -> P 目的 -> R/E 叶子）。无参数返回骨架；path 返回分支；query 搜索。",
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "如 T1 或 T1/P1.2"},
                    "query": {"type": "string", "description": "关键词搜索"},
                    "max_tokens": {"type": "integer", "description": "返回 token 上限"},
                },
                "required": [],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "mem_fetch",
            "description": "按 sha256 一次取回记忆中存储的完整原文；仅当返回页脚标明 truncated 时才用 offset 按提示继续。",
            "parameters": {
                "type": "object",
                "properties": {
                    "sha256": {"type": "string", "description": "16 位十六进制指纹"},
                    "offset": {"type": "integer", "description": "字符偏移，默认 0"},
                    "max_tokens": {"type": "integer", "description": "返回 token 上限"},
                },
                "required": ["sha256"],
            },
        },
    },
]

USER_TURNS = [
    "用 C++17 从零编写一个初步的简单分布式系统。先给出一个单文件可编译的最小骨架：1 个 coordinator 节点 + 至少 2 个 worker 节点，节点之间用本地 TCP socket 通信。给出完整代码和编译、运行命令。",
    "在上一轮代码的基础上，加入节点注册：worker 启动后向 coordinator 注册自己的 node_id 和监听地址，coordinator 维护成员表。更新代码并说明改动。",
    "在上一轮代码的基础上，给节点间消息定义简单的文本协议（一行一条命令，字段用空格分隔），包含消息类型与请求 id；更新代码并说明协议格式。",
    "在上一轮代码的基础上，加入心跳：worker 定期发送心跳，coordinator 记录最后活跃时间并打印在线节点列表。更新代码。",
    "在上一轮代码的基础上，加入简单的故障检测：coordinator 如果超过 3 个心跳周期未收到某个 worker 的心跳，就把它标记为失效并移除。更新代码。",
    "在上一轮代码的基础上，加入一个简单的任务队列：coordinator 可以把任务（任务 id + 命令字符串）分发给某个 worker。更新代码。",
    "在上一轮代码的基础上，worker 收到任务后执行一个模拟任务（例如 sleep 一小段时间并生成结果），通过协议把结果回传给 coordinator。更新代码。",
    "在上一轮代码的基础上，coordinator 增加结果收集与任务状态表（pending/running/done），支持查询任务状态。更新代码。",
    "在上一轮代码的基础上，加入简单的轮询负载均衡：coordinator 选择当前任务数最少的在线 worker 分发任务。更新代码。",
    "在上一轮代码的基础上，加入任务重试：如果被分配的 worker 在任务完成前被判定失效，coordinator 把任务重新放回队列并分配。更新代码。",
    "在上一轮代码的基础上，把网络读写封装成非阻塞或多线程处理，保证 coordinator 可同时服务多个 worker（只用 C++ 标准库）。更新代码。",
    "在上一轮代码的基础上，加入线程安全保护（mutex/atomic），避免成员表、任务表并发读写的数据竞争。更新代码。",
    "在上一轮代码的基础上，加入优雅退出：收到 SIGINT 或命令后，coordinator 通知 worker 停止、回收资源并退出。更新代码。",
    "在上一轮代码的基础上，加入基础日志：关键事件带时间戳和节点 id 打印到 stderr/stdout，便于排查问题。更新代码。",
    "在上一轮代码的基础上，加入一个简单的客户端命令（或命令行入口参数），可以提交任务并等待或查询结果。更新代码。",
    "在上一轮代码的基础上，加入错误处理：端口占用、连接失败、消息格式错误、未知任务 id 等情况要有明确处理与错误信息。更新代码。",
    "在上一轮代码的基础上，补充简单的故障注入演示：说明如何通过 kill 一个 worker 来观察故障检测和任务重试。更新代码/脚本。",
    "在上一轮代码的基础上，加入一个最小的构建脚本或 Makefile/CMakeLists.txt，使项目能一条命令编译出 coordinator 和 worker（或单二进制不同参数）。更新代码。",
    "在上一轮代码的基础上，检查并修复之前代码中的编译错误、竞态或逻辑问题；给出更新的完整可编译代码清单。",
    "在上一轮代码的基础上，补充 README：说明系统架构、协议、构建与运行步骤、如何提交任务与观察故障转移；并给出最终完整代码文件名清单。",
]


def _sanitize(text: str) -> str:
    return "".join(ch if (ch.isalnum() or ch in "-_.") else "_" for ch in text)


def _projection_lines(memory: MemoryComponent) -> list[str]:
    snap = memory._store().snapshot()
    lines: list[str] = []
    for topic in snap.topics:
        lines.append(render_topic_line(topic))
        for purpose in topic.purposes:
            lines.append(render_purpose_line(purpose))
            for leaf in purpose.leaves:
                lines.append("    " + render_leaf(leaf))
    return lines


def _render_memory_index(memory: MemoryComponent) -> str:
    lines = _projection_lines(memory)
    return "\n".join(lines) if lines else "（记忆为空）"


#: E 行摘要上限（与 ctxlattice.text.MAX_SUMMARY 一致，留 3 字符给省略号）。
_MAX_SUMMARY_CHARS = 197
_CTRL_CHARS = "".join(chr(c) for c in range(0x20)) + "\x7f"


def _full_summary(text: str) -> str:
    """把一段文本压成单行合法摘要（≤200 字符，含省略号）。

    规则（确定性）：空白压成单空格；半角 ``| []`` 换成全角（E 行禁半角竖线/方括号）；
    截到 197 字符并加 ``…``。空文本退为 ``(空)``。
    """
    s = " ".join(str(text).split())
    for ch in _CTRL_CHARS:
        s = s.replace(ch, " ")
    for a, b in (("|", "｜"), ("[", "［"), ("]", "］")):
        s = s.replace(a, b)
    s = s.strip()
    if len(s) > _MAX_SUMMARY_CHARS:
        s = s[:_MAX_SUMMARY_CHARS].rstrip() + "…"
    return s or "(空)"


def _post(url: str, key: str, body: dict, timeout: int = 180) -> dict:
    data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    last_err = None
    for attempt in range(3):
        req = urllib.request.Request(
            url, data=data, method="POST",
            headers={"Authorization": "Bearer " + key,
                     "Content-Type": "application/json",
                     "Accept": "application/json"})
        try:
            t0 = time.time()
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", "replace")
                return {"ok": True, "data": json.loads(raw),
                        "elapsed": round(time.time() - t0, 3), "retries": attempt}
        except urllib.error.HTTPError as exc:
            body_txt = exc.read().decode("utf-8", "replace")
            last_err = {"status": exc.code, "body": body_txt[:800]}
            if exc.code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            return {"ok": False, "error": last_err, "elapsed": 0.0, "retries": attempt}
        except Exception as exc:  # noqa: BLE001
            last_err = {"status": None, "body": repr(exc)[:400]}
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
                continue
            return {"ok": False, "error": last_err, "elapsed": 0.0, "retries": attempt}
    return {"ok": False, "error": last_err, "elapsed": 0.0, "retries": 3}


def _usage(d: dict) -> dict:
    u = d.get("usage") or {}
    details = u.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens")
    if cached is None:
        cached = u.get("prompt_cache_hit_tokens", 0) or 0
    return {
        "prompt_tokens": int(u.get("prompt_tokens", 0)),
        "completion_tokens": int(u.get("completion_tokens", 0)),
        "cached_tokens": int(cached),
        "total_tokens": int(u.get("total_tokens", 0)),
        "raw_usage": u,
    }


def _cost(model: str, usage: dict) -> float:
    p = PRICES[model]
    prompt = usage["prompt_tokens"]
    cached = min(usage["cached_tokens"], prompt)
    return ((prompt - cached) * p["in"] + cached * p["cache"]
            + usage["completion_tokens"] * p["out"]) / 1_000_000.0


def _thinking_param(model: str) -> dict:
    if model == "glm-5.4":
        return {}
    return {"enable_thinking": False}


class BudgetExceeded(Exception):
    pass


class State:
    def __init__(self, model: str, budget: float):
        self.model = model
        self.budget = budget
        self.spent = 0.0
        self.turns = {"A": [], "B": []}

    def add_call(self, result: dict, max_tokens: int, model: str | None = None) -> dict:
        if not result.get("ok"):
            return {"error": result.get("error")}
        d = result["data"]
        u = _usage(d)
        cost = _cost(model or self.model, u)
        self.spent += cost
        if self.spent >= self.budget * 0.95:
            # do not raise before returning this call; caller records it, next loop stops
            pass
        return {"usage": {k: u[k] for k in ("prompt_tokens", "completion_tokens",
                                            "cached_tokens", "total_tokens")},
                "cost_cny": round(cost, 6), "elapsed": result["elapsed"],
                "retries": result.get("retries", 0),
                "finish_reason": (d.get("choices") or [{}])[0].get("finish_reason"),
                "content": (d.get("choices") or [{}])[0].get("message", {}).get("content") or "",
                "message": (d.get("choices") or [{}])[0].get("message", {}),
                "raw_usage": u["raw_usage"]}

    def guard(self) -> None:
        if self.spent >= self.budget * 0.90:
            raise BudgetExceeded("cost %.4f CNY >= guard %.4f" % (self.spent, self.budget * 0.90))


def _turn_record_a(state: State, url: str, key: str, model: str,
                   messages: list, user_text: str, turn: int,
                   max_tokens: int) -> dict:
    messages.append({"role": "user", "content": user_text})
    resp = _post(url, key, {"model": model, "messages": messages,
                            "max_tokens": max_tokens, "temperature": 0.0,
                            **_thinking_param(model)})
    rec = {"turn": turn, "user": user_text, "api_calls": []}
    if not resp.get("ok"):
        rec["error"] = resp.get("error")
        return rec
    item = state.add_call(resp, max_tokens)
    rec["api_calls"].append({k: v for k, v in item.items() if k != "message"})
    msg = item["message"]
    content = item.get("content") or ""
    rec["assistant_content"] = content
    messages.append({"role": "assistant", "content": content})
    return rec


def _make_memory():
    tmp = tempfile.mkdtemp(prefix="ctxlattice_real_")
    db = os.path.join(tmp, "memory.db")
    store = SqliteStore(db, store_id="real", session_id="s1")
    session = Session.open(store=store,
                           policy=Policy(budget_tokens=8000, compact_interval=100,
                                         verbatim_keep=50),
                           system=SYSTEM_BASE)
    memory = MemoryComponent(session, query_max_tokens=8192)
    return tmp, store, session, memory


def _read_atom_text(memory: MemoryComponent, sha16: str) -> str:
    """按 sha16 读回 E 节点保存的原文全文（atoms/<sha16>）。"""
    store = memory._store()
    atom_dir = getattr(store, "atom_dir", None)
    if not atom_dir or not sha16:
        return ""
    try:
        with open(os.path.join(atom_dir, sha16), "rb") as fh:
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return ""


def _render_ctx_full(memory: MemoryComponent) -> str:
    """把键树里保存的历史上下文按 ctx 形态渲染为全文。

    不带索引/摘要/sha 指针：每条历史（每轮的「用户指令」与「助手回复」）按三层键树
    的 T/P 结构顺序展开，正文取原子全文。确定性、逐轮判别前缀稳定。
    """
    snap = memory._store().snapshot()
    lines: list[str] = []
    for topic in snap.topics:
        lines.append(render_topic_line(topic))
        for purpose in topic.purposes:
            lines.append(render_purpose_line(purpose))
            for leaf in purpose.leaves:
                if leaf.kind == "E":
                    lines.append(_read_atom_text(memory, leaf.sha16 or ""))
                else:
                    lines.append(leaf.text)
    return "\n".join(lines)


def _compress_turn(state: State, url: str, key: str, model: str, turn: int,
                   user_text: str, reply_text: str,
                   summary_max_tokens: int = 600) -> tuple[str, dict]:
    """入口压缩：用**当前同一个模型**的独立子代理（上下文隔离）把「需求 + 回复」压成工作记忆摘要。

    返回 (summary_text, info)。失败时回退到确定性的 _full_summary（字面截断）。
    子代理调用按同一模型单价单独记账（token、费用），计入本场预算。
    """
    src = "【第%02d轮 用户需求】\n%s\n\n【第%02d轮 助手回复】\n%s" % (
        turn, user_text, turn, reply_text)
    resp = _post(url, key, {
        "model": model,
        "messages": [{"role": "system", "content": COMPRESSOR_GUIDE},
                     {"role": "user", "content": src}],
        "max_tokens": summary_max_tokens, "temperature": 0.0,
        **_thinking_param(model)})
    if not resp.get("ok"):
        return _full_summary(reply_text), {"error": resp.get("error")}
    item = state.add_call(resp, summary_max_tokens, model=model)
    summary = (item.get("content") or "").strip()
    info = {k: v for k, v in item.items() if k != "message"}
    if not summary:
        return _full_summary(reply_text), dict(info, fallback="empty_summary")
    return summary, info


def _turn_record_b(state: State, url: str, key: str, model: str,
                   memory: MemoryComponent, user_text: str, turn: int,
                   max_tokens: int, history: list,
                   summary_max_tokens: int = 600,
                   compressor_mode: str = "llm") -> dict:
    """B 臂：入口压缩 + 只追加（S/F/R 语义的纯追加形态）。

    每轮 messages = [system(含记忆说明)] + 历史每轮 (user=需求, user=归档摘要)
    + [user=本轮需求]；上一轮的 messages 是本轮 messages 的消息前缀（append-only），
    主上下文里从未出现过原文全文。主模型回复后：
      * compressor_mode="llm"：用当前模型的独立子代理压缩（v5b，计费）；
      * compressor_mode="ast"：用本地确定性结构压缩 digest_reply（零模型、零 token、0 元）。
    摘要供下一轮追加；同时把当轮需求与回复原文写入 ctx 键树（atom + E 节点）。
    """
    guide = MEMORY_GUIDE_AST if compressor_mode == "ast" else MEMORY_GUIDE_B
    rec = {"turn": turn, "user": user_text, "api_calls": [], "tool_calls": []}
    messages = [{"role": "system", "content": SYSTEM_BASE + "\n\n" + guide}]
    for h in history:
        messages.append({"role": "user",
                         "content": "【第%02d轮 · 需求】\n%s" % (h["turn"], h["user"])})
        messages.append({"role": "user",
                         "content": "【第%02d轮 · 归档摘要（原文已省略）】\n%s"
                                    % (h["turn"], h["summary"])})
    messages.append({"role": "user",
                     "content": "【第%02d轮 · 当前需求】\n%s\n\n"
                                "请直接输出本轮的改动要点与 ```cpp 代码（不要写归档摘要）。"
                                % (turn, user_text)})
    rec["history_turns"] = [h["turn"] for h in history]
    rec["context_summary_tokens"] = sum(h.get("summary_tokens", 0) for h in history)

    resp = _post(url, key, {"model": model, "messages": messages,
                            "max_tokens": max_tokens, "temperature": 0.0,
                            **_thinking_param(model)})
    if not resp.get("ok"):
        rec["error"] = resp.get("error")
        return rec
    item = state.add_call(resp, max_tokens)
    rec["api_calls"].append({k: v for k, v in item.items() if k != "message"})
    final = item.get("content") or ""
    rec["assistant_content"] = final

    # 入口压缩：当轮「需求 + 回复」→ 工作记忆摘要（供下一轮追加进主上下文）
    if final and compressor_mode == "ast":
        t0 = time.time()
        summary = digest_reply(final)
        comp = {"mode": "ast", "local": True, "calls": 0,
                "elapsed": round(time.time() - t0, 4), "cost_cny": 0.0}
    elif final:
        summary, comp = _compress_turn(state, url, key, model, turn, user_text,
                                       final, summary_max_tokens)
    else:
        summary, comp = "", {"skipped": "empty_reply"}
    rec["summary"] = summary
    rec["summary_tokens"] = memory.count_tokens(summary) if summary else 0
    rec["compressor"] = comp

    # 写入 ctx 键树：原文全文进 atom，E 节点摘要沿用确定性 200 字截断。
    ingest = []
    try:
        ingest.append(memory.ingest_artifact(
            kind="用户指令 第%02d轮" % turn, content=user_text,
            summary=_full_summary(user_text)).stored)
    except Exception as exc:  # noqa: BLE001
        ingest.append("user_failed:%s" % type(exc).__name__)
    if final:
        try:
            ingest.append(memory.ingest_artifact(
                kind="助手回复 第%02d轮" % turn, content=final,
                summary=_full_summary(final)).stored)
        except Exception as exc:  # noqa: BLE001
            ingest.append("assistant_failed:%s" % type(exc).__name__)
    rec["ingest_stored"] = ingest
    return rec


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", required=True)
    ap.add_argument("--turns", type=int, default=20)
    ap.add_argument("--max-tokens", type=int, default=32768)
    ap.add_argument("--budget", type=float, default=10.0)
    ap.add_argument("--url", default=DEFAULT_URL)
    ap.add_argument("--out", required=True)
    ap.add_argument("--summary-max-tokens", type=int, default=600)
    ap.add_argument("--compressor", choices=("llm", "ast"), default="llm",
                    help="B 臂入口压缩器：llm=同模型子代理(v5b) / ast=本地确定性结构压缩(零token)")
    args = ap.parse_args(argv)

    key = os.environ.get("CTX_API_KEY", "")
    if not key:
        print("missing CTX_API_KEY", file=sys.stderr)
        return 2
    if args.model not in PRICES:
        print("unknown model pricing: %s" % args.model, file=sys.stderr)
        return 2

    state = State(args.model, args.budget)
    messages_a: list = [{"role": "system", "content": SYSTEM_BASE}]
    tmp, store, session, memory = _make_memory()
    b_history: list = []
    result = {
        "model": args.model,
        "api_url": args.url,
        "turns_planned": args.turns,
        "budget_cny": args.budget,
        "pricing_cny_per_million": PRICES[args.model],
        "max_tokens": args.max_tokens,
        "temperature": 0.0,
        "system_a": SYSTEM_BASE,
        "b_context": ("ast_deterministic_skeleton_append_only (compressor=local rules, "
                      "cost=0)" if args.compressor == "ast" else
                      "subagent_summary_append_only (compressor=same_model, "
                      "max_summary_tokens=%d)" % args.summary_max_tokens),
        "b_compressor_mode": args.compressor,
        "arms": {"A": {"turns": []}, "B": {"turns": []}},
        "aborted": None,
    }

    def dump():
        os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
        result["spent_cny"] = round(state.spent, 6)
        with open(args.out, "w", encoding="utf-8") as fh:
            json.dump(result, fh, ensure_ascii=False, indent=2)

    try:
        for i in range(args.turns):
            turn = i + 1
            user_text = USER_TURNS[i % len(USER_TURNS)]
            state.guard()
            try:
                rec_a = _turn_record_a(state, args.url, key, args.model,
                                       messages_a, user_text, turn, args.max_tokens)
            except BudgetExceeded as exc:
                result["aborted"] = "budget_before_turn_%d_A: %s" % (turn, exc)
                break
            result["arms"]["A"]["turns"].append(rec_a)
            dump()
            state.guard()
            try:
                rec_b = _turn_record_b(state, args.url, key, args.model,
                                       memory, user_text, turn, args.max_tokens,
                                       b_history, args.summary_max_tokens,
                                       compressor_mode=args.compressor)
            except BudgetExceeded as exc:
                result["aborted"] = "budget_before_turn_%d_B: %s" % (turn, exc)
                break
            result["arms"]["B"]["turns"].append(rec_b)
            b_history.append({"turn": turn, "user": user_text,
                              "summary": rec_b.get("summary") or "",
                              "summary_tokens": rec_b.get("summary_tokens", 0)})
            dump()
            print("turn %2d done spent=%.4f CNY A=%s B=%s" % (
                turn, state.spent,
                rec_a.get("assistant_content", "")[:12].replace("\n", " "),
                rec_b.get("assistant_content", "")[:12].replace("\n", " ")),
                flush=True)
            if state.spent >= args.budget * 0.90:
                result["aborted"] = "budget_guard_after_turn_%d" % turn
                break
    finally:
        try:
            session.close()
            store.close()
        except Exception:  # noqa: BLE001
            pass
        shutil.rmtree(tmp, ignore_errors=True)
        dump()

    for arm in ("A", "B"):
        rows = result["arms"][arm]["turns"]
        calls = [c for r in rows for c in r.get("api_calls", []) if "usage" in c]
        pt = sum(c["usage"]["prompt_tokens"] for c in calls)
        ct = sum(c["usage"]["completion_tokens"] for c in calls)
        cc = sum(c["usage"]["cached_tokens"] for c in calls)
        cost = sum(c["cost_cny"] for c in calls)
        result["arms"][arm]["summary"] = {
            "turns_completed": len(rows), "api_calls": len(calls),
            "prompt_tokens": pt, "completion_tokens": ct,
            "cached_tokens": cc, "total_tokens": pt + ct,
            "cost_cny": round(cost, 6),
            "tool_calls": sum(len(r.get("tool_calls", [])) for r in rows),
            "fetch_calls": sum(r.get("fetch_calls", 0) for r in rows),
        }
        comp_calls = [r["compressor"] for r in rows
                      if isinstance(r.get("compressor"), dict)
                      and "usage" in r["compressor"]]
        if comp_calls:
            cpt = sum(c["usage"]["prompt_tokens"] for c in comp_calls)
            cct = sum(c["usage"]["completion_tokens"] for c in comp_calls)
            ccc = sum(c["usage"]["cached_tokens"] for c in comp_calls)
            ccost = sum(c["cost_cny"] for c in comp_calls)
            result["arms"][arm]["summary"]["compressor"] = {
                "calls": len(comp_calls), "prompt_tokens": cpt,
                "cached_tokens": ccc, "completion_tokens": cct,
                "cost_cny": round(ccost, 6),
            }
        elif arm == "B" and args.compressor == "ast":
            result["arms"][arm]["summary"]["compressor"] = {
                "mode": "ast", "calls": 0, "cost_cny": 0.0,
                "summary_tokens": sum(r.get("summary_tokens", 0) for r in rows),
                "digest_elapsed": round(sum(
                    (r.get("compressor") or {}).get("elapsed", 0.0) for r in rows), 4),
            }
    dump()
    print(json.dumps({"model": args.model, "spent_cny": round(state.spent, 6),
                      "aborted": result["aborted"],
                      "A": result["arms"]["A"].get("summary"),
                      "B": result["arms"]["B"].get("summary")},
                     ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
