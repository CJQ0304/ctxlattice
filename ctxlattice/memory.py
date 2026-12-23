# -*- coding: utf-8 -*-
"""记忆组件门面 —— 把「AI 工作流上下文」确定性地写进键树，并让模型按需查回来。

职责与边界（见 docs/design/ARCHITECTURE.md 附录 C）：

* **确定性摄取**：``ingest_artifact()`` 把内容按内容寻址写成 ``<db>.atoms/<sha16>``，
  再生成一条 ``E`` 行经 ``Session.attribute()`` 写进预留子树
  （``T 工作流上下文 → P <kind> → E``）。不依赖模型判断「记不记」。
* **工具结果外置**：``handle_tool_result()`` 在工具结果超过 ``inline_threshold``
  字节时把它换成一行回执；写入失败 **fail-open 回原文**（不丢内容）。
* **只读查询**：``query()`` / ``fetch()`` 委托 ``query.py``（严格只读、确定性、有界）。
* **三个模型工具**：``tools()`` 返回 ``mem_query`` / ``mem_fetch`` / ``mem_write``
  （入参是单个 JSON 字符串，契合 ``AgentLoop`` 的 ``Callable[[str], str]`` 契约）；
  ``mem_write`` 拒绝写预留主题（防止模型归因污染机器观察通道）。
* **不做的**：不做语义理解、不调用 LLM、不新增 schema、不改装配语义。

依赖：``query`` / ``events`` / ``store`` / ``text`` / ``tokens`` / ``policy`` /
``attribution`` / ``errors`` / ``model``。``Session`` 仅在类型标注里引用。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Sequence

from .attribution import parse_delta
from .errors import AttributionError, LatticeError
from .events import relativize
from .model import DeltaKind, MergeStat
from .policy import Policy
from .query import (
    MIN_QUERY_TOKENS,
    FetchTextResult,
    QueryError,
    QueryResult,
    fetch_event,
    query_tree,
)
from .store import write_atom
from .text import check_summary, check_tag, check_text, normalize, sanitize, sha16_bytes
from .tokens import TokenCounter, make_counter

if TYPE_CHECKING:
    from .session import Session

#: 工作流产物的预留主题名。**只由确定性摄取写入**（``mem_write`` / MCP
#: ``memory_write`` 都会拒绝写这个 T 行）。
WORKFLOW_TOPIC = "工作流上下文"

#: 三个记忆工具名（loop 对这些名字的结果**不做二次外置**）。
_TOOL_NAMES = ("mem_query", "mem_fetch", "mem_write")

_MAX_SUMMARY = 64
_MAX_KIND_TAIL = 80
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")

#: 供调用方放进 system 提示（S 段）的固定说明文本（字节不随会话变化）。
MEMORY_GUIDE = (
    "[memory] Tool outputs larger than the inline threshold are stored in the memory "
    "tree and replaced by a one-line receipt.\n"
    "Use mem_query {\"path\":\"T4\"} to browse (no args = skeleton), "
    "{\"query\":\"keyword\"} to search,\n"
    "and mem_fetch {\"sha256\":\"<16hex>\",\"offset\":0} to read a stored artifact "
    "(paged). Receipts are pointers, not content."
)


@dataclass(frozen=True, slots=True)
class IngestReceipt:
    """一次摄取的结论（只记事实）。"""

    stored: bool
    sha16: str
    nbytes: int
    path: str | None
    summary: str
    changed: bool
    reason: str | None = None


@dataclass(frozen=True, slots=True)
class ToolResultText:
    """工具结果外置后的回灌文本（``text`` 不含 ``[tool:name]`` 前缀）。"""

    text: str
    stored: bool
    inline: bool
    fallback: bool


# ---------------------------------------------------------------------------
# 文本净化（确定性；只为让摘要能被单行渲染且不伪造行结构）
# ---------------------------------------------------------------------------
def _clean_summary_text(text: str) -> str:
    """压成单行合法摘要片段：去控制字符 / U+FFFD / 半角方括号 / 半角竖线。"""
    out = _CTRL_RE.sub(" ", str(text)).replace("\ufffd", " ")
    for ch in "|[]":
        out = out.replace(ch, " ")
    return normalize(out)


def _safe_kind(tool: object) -> str:
    """把任意工具名净化成合法、有界的 ``kind`` 片段（空则退为 ``工具``）。"""
    text = _clean_summary_text("" if tool is None else str(tool))
    if len(text) > _MAX_KIND_TAIL:
        text = text[:_MAX_KIND_TAIL].rstrip()
    return text or "工具"


def _first_line(data: bytes) -> str:
    decoded = data.decode("utf-8", errors="replace")
    for line in decoded.splitlines():
        cleaned = _clean_summary_text(line)
        if cleaned:
            return cleaned
    return ""


def _summarize(prefix: str, data: bytes) -> str:
    """默认摘要：``prefix + 首行``（≤64 字符），空内容/非法则退为 ``bytes=N``。"""
    head = _first_line(data)
    pre = _clean_summary_text(prefix)
    text = normalize(("%s %s" % (pre, head)) if pre else head)
    if len(text) > _MAX_SUMMARY:
        text = text[:_MAX_SUMMARY].rstrip() + "..."
    if not text:
        text = "bytes=%d" % len(data)
    try:
        check_summary(text, "ingest 的摘要")
    except AttributionError:
        text = "bytes=%d" % len(data)
    return text


# ---------------------------------------------------------------------------
# 预留主题守卫（组件工具与 MCP memory_write 共用同一条）
# ---------------------------------------------------------------------------
def assert_writable_lines(lines: Sequence[str], *, workflow_topic: str = WORKFLOW_TOPIC) -> None:
    """模型写入口的**预留主题守卫**：增量里出现 ``T {workflow_topic}`` → ``QueryError``。

    预留主题只由确定性摄取通道写入；不拦的话，模型可以把归因写进「工作流上下文」，
    机器观察通道与语义主题就混了。非法行仍由 ``parse_delta`` 抛 ``AttributionError``
    （沿用既有口径：那是调用方的程序错误）。
    """
    topic_norm = normalize(workflow_topic)
    for op in parse_delta(list(lines)):
        if op.kind is DeltaKind.T and normalize(op.text) == topic_norm:
            raise QueryError(
                "预留主题「%s」只由确定性摄取写入，模型归因（mem_write / memory_write）"
                "不可写它" % topic_norm)


def _parse_args(raw: object, allowed: Sequence[str]) -> dict:
    """解析工具入参：空串 = ``{}``；其余必须是 JSON 对象，键白名单。"""
    text = "" if raw is None else str(raw)
    if text.strip() == "":
        obj: object = {}
    else:
        try:
            obj = json.loads(text)
        except ValueError as exc:
            raise QueryError(
                "参数不是合法 JSON（%s）；需要 JSON 对象，允许的键：%s"
                % (sanitize(str(exc), 60), ", ".join(allowed))) from exc
    if not isinstance(obj, dict):
        raise QueryError("参数必须是 JSON 对象，允许的键：%s" % ", ".join(allowed))
    unknown = sorted(str(k) for k in obj if k not in allowed)
    if unknown:
        raise QueryError("未知参数：%s（允许的键：%s）"
                         % (", ".join(unknown), ", ".join(allowed)))
    return obj


# ---------------------------------------------------------------------------
# 组件
# ---------------------------------------------------------------------------
class MemoryComponent:
    """记忆组件门面：绑定一个 ``Session``（写路径）与它的 ``store``（读路径）。"""

    def __init__(
        self,
        session: "Session",
        *,
        workflow_topic: str = WORKFLOW_TOPIC,
        inline_threshold: int = 256,
        query_max_tokens: int = 1024,
        step_budget_tokens: int = 2048,
        counter: TokenCounter | None = None,
    ) -> None:
        for method in ("attribute", "inspect"):
            if not callable(getattr(session, method, None)):
                raise LatticeError(
                    "MemoryComponent 的 session 必须提供 %s()，实测 %s"
                    % (method, type(session).__name__))
        if not isinstance(workflow_topic, str) or not workflow_topic.strip():
            raise LatticeError("MemoryComponent.workflow_topic 必须是非空字符串")
        topic_norm = normalize(workflow_topic)
        check_text(topic_norm, "MemoryComponent.workflow_topic")
        for name, value, floor in (
            ("inline_threshold", inline_threshold, 0),
            ("query_max_tokens", query_max_tokens, MIN_QUERY_TOKENS),
            ("step_budget_tokens", step_budget_tokens, MIN_QUERY_TOKENS),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or value < floor:
                raise LatticeError(
                    "MemoryComponent.%s 必须是 ≥%d 的整数，实测 %r"
                    % (name, floor, value))
        if counter is not None and not callable(getattr(counter, "count", None)):
            raise LatticeError(
                "MemoryComponent 的 counter 必须提供 count(text)，实测 %s"
                % type(counter).__name__)

        self._session = session
        self.workflow_topic = topic_norm
        self.inline_threshold = inline_threshold
        self.query_max_tokens = query_max_tokens
        self.step_budget_tokens = step_budget_tokens
        self._counter: TokenCounter = counter if counter is not None else make_counter(Policy())

    # -- 标识 -------------------------------------------------------------
    @property
    def tool_names(self) -> tuple[str, ...]:
        return _TOOL_NAMES

    def count_tokens(self, text: str) -> int:
        """按本组件的计数器数 token（loop 的每步记忆输出预算用）。"""
        return self._counter.count(text)

    def _store(self):
        store = getattr(self._session, "store", None)
        if store is None:
            raise LatticeError("MemoryComponent 需要 Session.store（只读存储引用）")
        return store

    # -- 写路径 -----------------------------------------------------------
    def ingest_artifact(
        self, *, kind: str, content: bytes | str,
        summary: str | None = None, tag: str | None = None,
    ) -> IngestReceipt:
        """把一段工作流产物写进键树（确定性的 atom + E 节点）。

        * 无 ``atom_dir`` 的存储 → ``StoreError``（配置错误，直接抛给调用方）；
        * 存储不可写（``attribute()`` 返回 None）→ ``IngestReceipt(stored=False,
          reason="store_unwritable")``；
        * 非法行（kind / summary / tag）→ ``AttributionError``（调用方程序错误）。
        """
        if not isinstance(kind, str) or not kind.strip():
            raise AttributionError("ingest 的 kind 必须是非空字符串")
        kind_n = normalize(kind)
        check_text(kind_n, "ingest 的 kind")
        if isinstance(content, str):
            data = content.encode("utf-8")
        elif isinstance(content, (bytes, bytearray)):
            data = bytes(content)
        else:
            raise AttributionError(
                "ingest 的 content 必须是 str 或 bytes，实测 %s"
                % type(content).__name__)
        if summary is None:
            summary_text = _summarize(kind_n, data)
        else:
            if not isinstance(summary, str):
                raise AttributionError("ingest 的 summary 必须是字符串或 None")
            summary_text = normalize(summary)
            check_summary(summary_text, "ingest 的 summary")
        check_tag(tag, "ingest 的 tag")
        return self._ingest(kind=kind_n, data=data, summary=summary_text, tag=tag)

    def _ingest(
        self, *, kind: str, data: bytes, summary: str, tag: str | None
    ) -> IngestReceipt:
        sha = sha16_bytes(data)
        store = self._store()
        atom_dir = getattr(store, "atom_dir", None)
        atom_path = write_atom(atom_dir, data)      # 无 atom_dir → StoreError（大声）
        src = relativize(store, os.path.abspath(atom_path))
        tag_part = "" if tag is None else " [%s]" % tag
        lines = [
            "T " + self.workflow_topic,
            "P " + kind,
            "E %s | src:%s | bytes:%d | sha256:%s%s"
            % (summary, src, len(data), sha, tag_part),
        ]
        stat = self._session.attribute(lines)
        if stat is None:
            return IngestReceipt(
                stored=False, sha16=sha, nbytes=len(data), path=None,
                summary=summary, changed=False, reason="store_unwritable")
        return IngestReceipt(
            stored=True, sha16=sha, nbytes=len(data),
            path=self._locate_path(kind), summary=summary,
            changed=bool(stat.changed))

    def _locate_path(self, kind: str) -> str | None:
        """在快照里按归一化名找到 ``T/P`` 路径；读不到就 None（不影响已落库事实）。"""
        try:
            snap = self._session.inspect()
        except Exception:                       # noqa: BLE001 - 路径只是回执里的便利字段
            return None
        for topic in snap.topics:
            if normalize(topic.name) != self.workflow_topic:
                continue
            for purpose in topic.purposes:
                if normalize(purpose.name) == kind:
                    return "T%d/P%s" % (topic.num, purpose.num)
            break
        return None

    def handle_tool_result(self, tool: str, args: str, result: str) -> ToolResultText:
        """工具结果外置：超过阈值 → 回执；否则原文；任何失败 → fail-open 回原文。"""
        result_text = "" if result is None else str(result)
        data = result_text.encode("utf-8")
        if len(data) <= self.inline_threshold:
            return ToolResultText(text=result_text, stored=False, inline=True,
                                  fallback=False)
        try:
            safe_tool = _safe_kind(tool)
            args_clean = _clean_summary_text("" if args is None else str(args))
            args_head = args_clean[:24].rstrip()
            prefix = ("%s(%s)" % (safe_tool, args_head)) if args_head else safe_tool
            summary = _summarize(prefix, data)
            kind = normalize("工具 " + safe_tool)
            check_text(kind, "ingest 的 kind")
            receipt = self._ingest(kind=kind, data=data, summary=summary, tag=None)
        except Exception:                       # noqa: BLE001 - 记忆层故障不打断工具循环
            return ToolResultText(text=result_text, stored=False, inline=True,
                                  fallback=True)
        if not receipt.stored:
            return ToolResultText(text=result_text, stored=False, inline=True,
                                  fallback=True)
        path_text = receipt.path or "?"
        text = "stored sha256=%s path=%s bytes=%d | read: mem_fetch sha256=%s" % (
            receipt.sha16, path_text, receipt.nbytes, receipt.sha16)
        return ToolResultText(text=text, stored=True, inline=False, fallback=False)

    def remember(self, lines: Sequence[str]) -> MergeStat | None:
        """语义归因：委托 ``Session.attribute()``（校验 / 归并 / 落库口径不变）。"""
        return self._session.attribute(list(lines))

    # -- 读路径 -----------------------------------------------------------
    def query(
        self, *, path: str | None = None, query: str | None = None,
        max_tokens: int | None = None,
    ) -> QueryResult:
        limit = self._clamp(max_tokens)
        return query_tree(self._store(), path=path, query=query,
                          max_tokens=limit, counter=self._counter)

    def fetch(
        self, sha16: str, *, offset: int = 0, max_tokens: int | None = None
    ) -> FetchTextResult:
        limit = self._clamp(max_tokens)
        return fetch_event(self._store(), sha16, offset=offset,
                           max_tokens=limit, counter=self._counter)

    def _clamp(self, max_tokens: int | None) -> int:
        if max_tokens is None:
            return self.query_max_tokens
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int):
            raise QueryError("max_tokens 必须是整数，实测 %r" % (max_tokens,))
        if max_tokens < MIN_QUERY_TOKENS:
            raise QueryError("max_tokens 必须 ≥%d，实测 %d"
                             % (MIN_QUERY_TOKENS, max_tokens))
        return min(max_tokens, self.query_max_tokens)

    # -- 工具层 -----------------------------------------------------------
    def tools(self) -> dict[str, Callable[[str], str]]:
        """返回三个工具闭包（入参为单个字符串，JSON 对象文本；空串 = ``{}``）。"""
        return {
            "mem_query": self._tool_query,
            "mem_fetch": self._tool_fetch,
            "mem_write": self._tool_write,
        }

    def _tool_query(self, args: str) -> str:
        payload = _parse_args(args, ("path", "query", "max_tokens"))
        path = payload.get("path")
        query = payload.get("query")
        max_tokens = payload.get("max_tokens")
        if path is not None and not isinstance(path, str):
            raise QueryError("参数 path 必须是字符串")
        if query is not None and not isinstance(query, str):
            raise QueryError("参数 query 必须是字符串")
        if max_tokens is not None and (
                isinstance(max_tokens, bool) or not isinstance(max_tokens, int)):
            raise QueryError("参数 max_tokens 必须是整数")
        return self.query(path=path, query=query, max_tokens=max_tokens).text

    def _tool_fetch(self, args: str) -> str:
        payload = _parse_args(args, ("sha256", "offset", "max_tokens"))
        sha16 = payload.get("sha256")
        if not isinstance(sha16, str):
            raise QueryError(
                "参数 sha256 必须给出（16 位小写十六进制，来自回执或 E 行）")
        offset = payload.get("offset", 0)
        max_tokens = payload.get("max_tokens")
        if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
            raise QueryError("参数 offset 必须是 ≥0 的整数")
        if max_tokens is not None and (
                isinstance(max_tokens, bool) or not isinstance(max_tokens, int)):
            raise QueryError("参数 max_tokens 必须是整数")
        return self.fetch(sha16, offset=offset, max_tokens=max_tokens).text

    def _tool_write(self, args: str) -> str:
        payload = _parse_args(args, ("lines",))
        lines = payload.get("lines")
        if (not isinstance(lines, list) or not lines
                or not all(isinstance(x, str) for x in lines)):
            raise QueryError(
                '参数 lines 必须是非空字符串数组，例如 {"lines": ["T 主题", "P 目的", "R 要求"]}')
        assert_writable_lines(lines, workflow_topic=self.workflow_topic)
        stat = self.remember(lines)
        if stat is None:
            return "写入失败：存储暂不可写"
        return "changed=%s; %s" % ("true" if stat.changed else "false",
                                   "; ".join(stat.as_notes()))


__all__ = [
    "IngestReceipt",
    "MEMORY_GUIDE",
    "MemoryComponent",
    "ToolResultText",
    "WORKFLOW_TOPIC",
    "assert_writable_lines",
]
