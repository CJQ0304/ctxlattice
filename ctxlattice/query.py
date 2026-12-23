# -*- coding: utf-8 -*-
"""只读查询与取回 —— 模型面向三层键树（T 事物 → P 目的 → leaf R/E）的拉路径。

设计约束（见 docs/design/ARCHITECTURE.md 附录 C）：

* **严格只读**：只调用 ``store.snapshot()`` 与原子读取；不写库、不推进 ``rev``、
  不产生 turn。查询输出只是「读到的那份快照」的函数。
* **确定性**：同一快照 + 同一请求 + 同一计数器 → 逐字节相同。行序恒为
  T 号升序 → P 号升序 → 叶子存储序；表头 / 截断页脚格式固定。
* **有界**：输出总 token（含表头与页脚）永不超过 ``max_tokens``；超限按行
  （查询视图）或按字符（取回正文）截断，并在页脚给出准确省略量与继续查询提示。
* **不扫描 atom 正文**：``query`` 只匹配 T 名 / P 名 / 叶子文本（R 正文与 E 摘要）；
  E 正文按哈希用 ``fetch_event`` 取回，避免无界扫描。
* 依赖：``events`` / ``render`` / ``text`` / ``tokens`` / ``model`` / ``errors``。
  **不 import 存储实现**（只依赖 ``StorePort`` 协议与 ``store.snapshot()``）。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

from .errors import LatticeError
from .events import AtomStatus, fetch_by_sha
from .model import Leaf, Purpose, StoreSnapshot, Topic
from .policy import Policy
from .render import render_leaf, render_purpose, render_purpose_line, render_topic_line
from .text import fold_query, normalize, sanitize
from .tokens import TokenCounter, make_counter

if TYPE_CHECKING:
    from .store import StorePort

#: 单次查询允许的最小 token 预算。低于它连表头 + 页脚都放不下 —— 按 A4 构造/参数
#: 错误大声失败，而不是返回一份自相矛盾的截断结果。
MIN_QUERY_TOKENS = 128

_RE_TOPIC = re.compile(r"^T([1-9][0-9]*)$")
_RE_PURPOSE = re.compile(r"^T([1-9][0-9]*)/P([1-9][0-9]*)\.([1-9][0-9]*)$")
_RE_SHA16 = re.compile(r"^[0-9a-f]{16}$")


class QueryError(LatticeError):
    """查询请求非法（参数 / 路径 / 预算）。

    这是**调用方的程序错误**（模型写错参数同属此类）：消息单行、给出合法形态
    或可用编号，调用方（或模型）可据此纠正后重试。
    """


@dataclass(frozen=True, slots=True)
class QueryResult:
    """一次 ``query_tree`` 的完整结果。"""

    text: str               # 给模型看的文本（表头 + 正文 [+ 截断页脚]）
    level: str              # "skeleton" | "topic" | "purpose" | "search"
    path: str | None
    query: str | None
    rev: int
    hits: int | None        # search：自身命中的节点数（T / P / 叶文本）；其余 None
    truncated: bool
    shown_lines: int        # 正文实际输出行数（不含表头与页脚）
    total_lines: int        # 正文应有行数（截断前）
    token_count: int        # 整段 text 的 token 数（按传入计数器）


@dataclass(frozen=True, slots=True)
class FetchTextResult:
    """一次 ``fetch_event`` 的完整结果。"""

    sha16: str
    status: str             # "ok" | "binary" | "drift" | "missing" | "not_found"
    summary: str | None
    nbytes: int | None
    text: str | None
    offset: int             # 字符偏移（解码后文本）
    next_offset: int | None
    truncated: bool
    token_count: int


# ---------------------------------------------------------------------------
# 公开入口
# ---------------------------------------------------------------------------
def parse_path(path: str) -> tuple[int, str | None]:
    """解析路径：``"T4"`` → ``(4, None)``；``"T4/P4.1"`` → ``(4, "4.1")``。"""
    if not isinstance(path, str):
        raise QueryError("path 必须是字符串，实测 %s" % type(path).__name__)
    text = path.strip()
    m = _RE_TOPIC.match(text)
    if m:
        return int(m.group(1)), None
    m = _RE_PURPOSE.match(text)
    if m:
        return int(m.group(1)), "%s.%s" % (m.group(2), m.group(3))
    raise QueryError("path 格式非法：%s；合法形态为 T4 或 T4/P4.1"
                     % sanitize(text, 60))


def query_tree(
    store: "StorePort",
    *,
    path: str | None = None,
    query: str | None = None,
    max_tokens: int = 1024,
    counter: TokenCounter | None = None,
) -> QueryResult:
    """按路径或关键词只读查询三层键树（骨架 → 主题 → 目的 → 搜索）。"""
    limit = _check_budget(max_tokens, "max_tokens")
    counter = _resolve_counter(counter)
    path_arg = _clean_path(path)
    query_arg = _clean_query(query)
    if path_arg is not None and query_arg is not None:
        raise QueryError("path 与 query 只能给一个（给了 path=%s 和 query=%s）"
                         % (sanitize(path_arg, 40), sanitize(query_arg, 40)))

    snap = store.snapshot()
    rev = snap.rev

    if query_arg is not None:
        header, body, hits = _search_view(snap, rev, query_arg)
        level = "search"
        shown_path = None
        shown_query = query_arg
    elif path_arg is None:
        header, body, hits = _skeleton_view(snap, rev)
        level = "skeleton"
        shown_path = None
        shown_query = None
    else:
        topic_num, purpose_num = parse_path(path_arg)
        if purpose_num is None:
            header, body = _topic_view(snap, rev, topic_num)
            level = "topic"
            shown_path = "T%d" % topic_num
        else:
            header, body = _purpose_view(snap, rev, topic_num, purpose_num)
            level = "purpose"
            shown_path = "T%d/P%s" % (topic_num, purpose_num)
        hits = None
        shown_query = None

    footer_fmt = "[mem] truncated: shown=%d/%d lines; narrow with path= or query="
    text, truncated, shown_lines, total_lines = _fit_lines(
        header, body, footer_fmt, counter, limit)
    return QueryResult(
        text=text,
        level=level,
        path=shown_path,
        query=shown_query,
        rev=rev,
        hits=hits,
        truncated=truncated,
        shown_lines=shown_lines,
        total_lines=total_lines,
        token_count=counter.count(text),
    )


def fetch_event(
    store: "StorePort",
    sha16: str,
    *,
    offset: int = 0,
    max_tokens: int = 1024,
    counter: TokenCounter | None = None,
) -> FetchTextResult:
    """按 16 位 sha16 取回 E 节点原文（校验哈希，支持字符偏移分页）。"""
    if not isinstance(sha16, str) or not _RE_SHA16.match(sha16):
        raise QueryError("sha256 必须是 16 位小写十六进制，实测 %s"
                         % sanitize(str(sha16), 32))
    limit = _check_budget(max_tokens, "max_tokens")
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise QueryError("offset 必须是 ≥0 的整数，实测 %r" % (offset,))
    counter = _resolve_counter(counter)

    snap = store.snapshot()
    leaf = _find_event(snap.topics, sha16)
    if leaf is None:
        line = "[mem] fetch sha256=%s status=not_found" % sha16
        return FetchTextResult(
            sha16=sha16, status="not_found", summary=None, nbytes=None, text=line,
            offset=offset, next_offset=None, truncated=False,
            token_count=counter.count(line))

    summary = leaf.text
    nbytes = leaf.nbytes if leaf.nbytes is not None else 0
    result = fetch_by_sha(store, sha16)
    if result is None:                    # 理论上不会发生（刚定位到），诚实兜底
        line = "[mem] fetch sha256=%s status=not_found" % sha16
        return FetchTextResult(
            sha16=sha16, status="not_found", summary=None, nbytes=None, text=line,
            offset=offset, next_offset=None, truncated=False,
            token_count=counter.count(line))

    header = "[mem] fetch sha256=%s status=%s bytes=%d summary=%s" % (
        sha16, result.status.value, nbytes, summary)

    if result.status is not AtomStatus.OK:
        # DRIFT / MISSING：只有首行 + 一行净化过的说明（不得把漂移内容当原文给模型）
        detail = "[mem] detail: %s" % sanitize(result.desc, 200)
        text = header + "\n" + detail
        return FetchTextResult(
            sha16=sha16, status=result.status.value, summary=summary, nbytes=nbytes,
            text=text, offset=offset, next_offset=None, truncated=False,
            token_count=counter.count(text))

    data = result.data if result.data is not None else b""
    try:
        content = data.decode("utf-8")
    except UnicodeDecodeError:
        text = "[mem] fetch sha256=%s status=binary bytes=%d summary=%s" % (
            sha16, nbytes, summary)
        return FetchTextResult(
            sha16=sha16, status="binary", summary=summary, nbytes=nbytes,
            text=text, offset=offset, next_offset=None, truncated=False,
            token_count=counter.count(text))

    total_chars = len(content)
    if offset > total_chars:
        raise QueryError("offset=%d 超出内容长度 %d（sha256=%s）"
                         % (offset, total_chars, sha16))
    text, truncated, shown_chars = _fit_chars(
        header, content, offset, total_chars, counter, limit)
    next_offset = (offset + shown_chars) if truncated else None
    return FetchTextResult(
        sha16=sha16, status="ok", summary=summary, nbytes=nbytes, text=text,
        offset=offset, next_offset=next_offset, truncated=truncated,
        token_count=counter.count(text))


def _resolve_counter(counter: TokenCounter | None) -> TokenCounter:
    if counter is None:
        return make_counter(Policy())
    if not callable(getattr(counter, "count", None)):
        raise QueryError("counter 必须提供 count(text)，实测 %s" % type(counter).__name__)
    return counter


def _check_budget(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise QueryError("%s 必须是整数，实测 %r" % (name, value))
    if value < MIN_QUERY_TOKENS:
        raise QueryError("%s 必须 ≥%d，实测 %d" % (name, MIN_QUERY_TOKENS, value))
    return value


def _clean_path(path: object) -> str | None:
    if path is None:
        return None
    if not isinstance(path, str):
        raise QueryError("path 必须是字符串或 None，实测 %s" % type(path).__name__)
    text = path.strip()
    return text or None


def _clean_query(query: object) -> str | None:
    if query is None:
        return None
    if not isinstance(query, str):
        raise QueryError("query 必须是字符串或 None，实测 %s" % type(query).__name__)
    text = normalize(query)
    if not text:
        raise QueryError("query 不能是空白串")
    return text


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------
def _skeleton_view(snap: StoreSnapshot, rev: int) -> tuple[str, list[str], None]:
    n_purposes = sum(len(t.purposes) for t in snap.topics)
    header = "[mem] rev=%d level=skeleton topics=%d purposes=%d" % (
        rev, len(snap.topics), n_purposes)
    body: list[str] = []
    for topic in snap.topics:
        body.append(render_topic_line(topic))
        for purpose in topic.purposes:
            body.append(render_purpose_line(purpose))
    return header, body, None


def _find_topic(snap: StoreSnapshot, topic_num: int) -> Topic:
    for topic in snap.topics:
        if topic.num == topic_num:
            return topic
    available = "、".join("T%d" % t.num for t in snap.topics) or "（空）"
    raise QueryError("path 不存在：T%d（库中可用：%s）" % (topic_num, available))


def _topic_view(snap: StoreSnapshot, rev: int, topic_num: int) -> tuple[str, list[str]]:
    topic = _find_topic(snap, topic_num)
    header = "[mem] rev=%d level=topic path=T%d" % (rev, topic_num)
    body = [render_topic_line(topic)]
    for purpose in topic.purposes:
        n_r = sum(1 for leaf in purpose.leaves if leaf.kind == "R")
        n_e = sum(1 for leaf in purpose.leaves if leaf.kind == "E")
        body.append("  " + render_purpose(purpose) + " (R=%d/E=%d)" % (n_r, n_e))
    return header, body


def _purpose_view(
    snap: StoreSnapshot, rev: int, topic_num: int, purpose_num: str
) -> tuple[str, list[str]]:
    topic = _find_topic(snap, topic_num)
    found: Purpose | None = None
    for purpose in topic.purposes:
        if purpose.num == purpose_num:
            found = purpose
            break
    if found is None:
        available = "、".join("P%s" % p.num for p in topic.purposes) or "（空）"
        raise QueryError("path 不存在：T%d/P%s（该事物下可用：%s）"
                         % (topic_num, purpose_num, available))
    header = "[mem] rev=%d level=purpose path=T%d/P%s leaves=%d" % (
        rev, topic_num, purpose_num, len(found.leaves))
    body = [render_topic_line(topic), render_purpose_line(found)]
    for leaf in found.leaves:
        body.append("    " + render_leaf(leaf))
    return header, body


def _search_view(
    snap: StoreSnapshot, rev: int, query: str
) -> tuple[str, list[str], int]:
    needle = fold_query(query)
    hits = 0
    body: list[str] = []
    for topic in snap.topics:
        topic_hit = needle in fold_query(topic.name)
        purposes_out: list[tuple[Purpose, bool, list[Leaf]]] = []
        for purpose in topic.purposes:
            purpose_hit = needle in fold_query(purpose.name)
            leaf_hits = [leaf for leaf in purpose.leaves
                         if needle in fold_query(leaf.text)]
            if purpose_hit or leaf_hits:
                purposes_out.append((purpose, purpose_hit, leaf_hits))
        if not topic_hit and not purposes_out:
            continue
        body.append(render_topic_line(topic))
        if topic_hit:
            hits += 1
        for purpose, purpose_hit, leaf_hits in purposes_out:
            body.append(render_purpose_line(purpose))
            if purpose_hit:
                hits += 1
            for leaf in leaf_hits:
                body.append("    " + render_leaf(leaf))
                hits += 1
    header = '[mem] rev=%d level=search query="%s" hits=%d' % (
        rev, sanitize(query, 60), hits)
    return header, body, hits


def _find_event(topics: Sequence[Topic], sha16: str) -> Leaf | None:
    for topic in topics:
        for purpose in topic.purposes:
            for leaf in purpose.leaves:
                if leaf.kind == "E" and leaf.sha16 == sha16:
                    return leaf
    return None


# ---------------------------------------------------------------------------
# 预算内截断（确定性）
# ---------------------------------------------------------------------------
def _fit_lines(
    header: str,
    body: Sequence[str],
    footer_fmt: str,
    counter: TokenCounter,
    max_tokens: int,
) -> tuple[str, bool, int, int]:
    """把表头 + 正文行装进 ``max_tokens``；装不下就按行截断并附固定页脚。

    返回 ``(text, truncated, shown_lines, total_lines)``。保证
    ``counter.count(text) <= max_tokens``；连 0 行 + 页脚都放不下 → ``QueryError``。
    """
    total = len(body)
    full = header + ("\n" + "\n".join(body) if body else "")
    if counter.count(full) <= max_tokens:
        return full, False, total, total

    def candidate(k: int) -> str:
        parts = [header] + list(body[:k]) + [footer_fmt % (k, total)]
        return "\n".join(parts)

    # 单调性：k 增大 → 正文只增不减、页脚数字位数不降 → token 数非减。
    lo, hi = 0, total - 1
    best_k = -1
    best_text = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        text = candidate(mid)
        if counter.count(text) <= max_tokens:
            best_k, best_text = mid, text
            lo = mid + 1
        else:
            hi = mid - 1
    if best_k < 0:
        raise QueryError("max_tokens=%d 太小：连表头与截断页脚都放不下" % max_tokens)
    return best_text, True, best_k, total


def _fit_chars(
    header: str,
    content: str,
    offset: int,
    total_chars: int,
    counter: TokenCounter,
    max_tokens: int,
) -> tuple[str, bool, int]:
    """从 ``offset`` 起取一个能装进 ``max_tokens`` 的最大字符前缀（含页脚）。"""
    remaining = content[offset:]
    full = header + "\n" + remaining
    if counter.count(full) <= max_tokens:
        return full, False, len(remaining)

    def candidate(k: int) -> str:
        footer = "[mem] truncated: offset=%d shown=%d/%d chars; next offset=%d" % (
            offset, k, total_chars, offset + k)
        return "\n".join([header, remaining[:k], footer])

    lo, hi = 1, len(remaining) - 1
    best_k = 0
    best_text = ""
    while lo <= hi:
        mid = (lo + hi) // 2
        text = candidate(mid)
        if counter.count(text) <= max_tokens:
            best_k, best_text = mid, text
            lo = mid + 1
        else:
            hi = mid - 1
    if best_k < 1:
        raise QueryError(
            "max_tokens=%d 太小：放不下该取回的 1 个字符 + 页脚（sha256=%s）"
            % (max_tokens, header.split("sha256=")[1].split(" ")[0]))
    return best_text, True, best_k


__all__ = [
    "FetchTextResult",
    "MIN_QUERY_TOKENS",
    "QueryError",
    "QueryResult",
    "fetch_event",
    "parse_path",
    "query_tree",
]
