# -*- coding: utf-8 -*-
"""A 方案：确定性的 C++ 回复结构压缩（本地零模型、零 token、纯标准库）。

输入一轮助手回复（Markdown 散文 + 代码块），输出供后续轮次继续开发用的
「改动要点 + 代码骨架 + 关键字符串」摘要：

* 散文：保留（空白归一、限长）；
* ```cpp 代码块：去掉函数体（换成 ``{ /* 省 N 行 */ }``），保留
  #include/宏、struct/class/enum 的字段与方法签名、全局常量、函数签名；
* 从被删函数体里收集不重复的字符串字面量（协议词、错误消息），放在
  「关键字符串」一行，避免协议细节丢失；
* 非 C++ 代码块（bash/makefile/cmake/markdown）：按类型限长保留。

性质：纯函数、逐字节确定（同输入两次输出一致，含中文），不触发任何 API 调用。
原文全文照旧由 MemoryComponent.ingest_artifact 写入 ctx 键树（atom + E）。
"""

from __future__ import annotations

import re

__all__ = ["digest_reply", "digest_sha256", "raw_code_blocks"]

_CPP_LANGS = {"cpp", "c++", "cc", "cxx", "c", "h", "hh", "hpp", "hxx"}
_NONCPP_LIMITS = {"bash": 420, "sh": 420, "shell": 420, "makefile": 420,
                  "cmake": 420, "markdown": 360, "md": 360, "text": 320,
                  "plaintext": 320}

_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.S)
_QUALIFIERS = re.compile(
    r"(?:\s*(?:const|volatile|noexcept|override|final|mutable|constexpr|"
    r"&&|&))+\s*$")
_ARROW_RET = re.compile(r"\)\s*->\s*[^(){};]*$")
_CONTAINER = re.compile(r"\b(struct|class|union|namespace)\b")
_ENUM = re.compile(r"\benum\b")
_FUNC_TAIL = re.compile(r"\)\s*(?:(?:const|volatile|noexcept|override|final|mutable|"
                        r"constexpr|&&|&)\s*)*$")
_STRING_RE = re.compile(r'"(?:\\.|[^"\\\n])*"')


def raw_code_blocks(text: str) -> list[tuple[str, str]]:
    """返回文本里的 fenced 代码块 [(lang, body)]，顺序与出现一致。"""
    return [(m.group(1).strip(), m.group(2)) for m in _FENCE_RE.finditer(text)]


def _norm(text: str) -> str:
    lines = [ln.rstrip() for ln in text.replace("\r\n", "\n").replace("\r", "\n").split("\n")]
    out: list[str] = []
    blank = False
    for ln in lines:
        if not ln.strip():
            if not blank and out:
                out.append("")
            blank = True
        else:
            out.append(ln)
            blank = False
    while out and not out[-1].strip():
        out.pop()
    while out and not out[0].strip():
        out.pop(0)
    return "\n".join(out)


def _clip(text: str, limit: int) -> str:
    text = text.strip()
    if len(text) <= limit:
        return text
    cut = text[:limit]
    nl = cut.rfind("\n")
    if nl >= limit // 2:
        cut = cut[:nl]
    return cut.rstrip() + "…"


def _mask(src: str) -> str:
    """把注释、字符串/字符字面量、预处理行替换成空格（保留换行与长度）。

    这样花括号/圆括号的配对只在真正的代码结构上计算。
    """
    n = len(src)
    out = list(src)
    i = 0
    line_start = True
    while i < n:
        c = src[i]
        if c == "\n":
            line_start = True
            i += 1
            continue
        if line_start and c in " \t":
            i += 1
            continue
        if line_start and c == "#":
            j = src.find("\n", i)
            if j < 0:
                j = n
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        line_start = False
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            j = src.find("\n", i)
            if j < 0:
                j = n
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            j = n if j < 0 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        if c == '"':
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == '"':
                    j += 1
                    break
                j += 1
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
            continue
        if c == "'":
            j = i + 1
            while j < n:
                if src[j] == "\\":
                    j += 2
                    continue
                if src[j] == "'":
                    j += 1
                    break
                j += 1
            for k in range(i, j):
                out[k] = " "
            i = j
            continue
        i += 1
    return "".join(out)


def _match_brace(clean: str, open_idx: int) -> int:
    depth = 0
    i = open_idx
    n = len(clean)
    while i < n:
        c = clean[i]
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _is_func_header(header: str) -> bool:
    h = header.strip()
    if not h:
        return False
    if _ARROW_RET.search(h):
        return True
    h2 = _QUALIFIERS.sub("", h)
    return bool(_FUNC_TAIL.search(h2))


def _body_lines(body: str) -> int:
    return sum(1 for ln in body.split("\n") if ln.strip())


def _keep_literal(lit: str) -> bool:
    """过滤空白/换行/单标点等噪声字面量（" "、":"、"\n"、"?", "@"）。"""
    inner = lit[1:-1].strip()
    core = re.sub(r"\\[nrt\\\"'0]", "", inner).strip()
    if len(core) < 2:
        return False
    if all(ch in " \t\r\n:-_.,;|/@#*+=<>[]{}()!?" for ch in core):
        return False
    return True


def _collect_strings(code: str, limit_n: int = 16, limit_chars: int = 240) -> list[str]:
    """收集代码中的字符串字面量（跳过 #include 行），按首次出现去重限长。"""
    found: list[str] = []
    seen: set[str] = set()
    total = 0
    for ln in code.split("\n"):
        if ln.lstrip().startswith("#"):
            continue
        for m in _STRING_RE.finditer(ln):
            lit = m.group(0)
            if lit in seen or not _keep_literal(lit):
                continue
            seen.add(lit)
            if len(lit) > 44:
                lit = lit[:40] + '…"'
            if len(found) >= limit_n or total + len(lit) > limit_chars:
                return found
            found.append(lit)
            total += len(lit)
    return found


def _mask_spans(src: str) -> list[tuple[int, int, int]]:
    """返回被省略函数体的区间 [(start_brace, end_brace, omitted_lines)]。"""
    clean = _mask(src)
    n = len(clean)
    spans: list[tuple[int, int, int]] = []
    stmt_start = 0
    i = 0
    while i < n:
        c = clean[i]
        if c == ";":
            stmt_start = i + 1
            i += 1
            continue
        if c == "}":
            stmt_start = i + 1
            i += 1
            continue
        if c == "{":
            close = _match_brace(clean, i)
            if close < 0:
                i += 1
                continue
            header = clean[stmt_start:i]
            h = header.strip()
            if _is_func_header(header):
                body = src[i + 1:close]
                spans.append((i, close, max(1, _body_lines(body))))
                i = close + 1
                stmt_start = i
                continue
            if _CONTAINER.search(h) and "=" not in h.split("(")[0]:
                # struct/class/union/namespace：保留外框，继续扫描内部成员
                i += 1
                stmt_start = i
                continue
            # enum、初始化列表或其他块：整体保留（不深入扫描）
            i = close + 1
            stmt_start = i
            continue
        i += 1
    return spans


def _cpp_skeleton(code: str) -> tuple[str, list[str]]:
    spans = _mask_spans(code)
    if spans:
        parts: list[str] = []
        prev = 0
        for start, close, nlines in spans:
            parts.append(code[prev:start])
            parts.append("{ /* 省 %d 行 */ }" % nlines)
            prev = close + 1
        parts.append(code[prev:])
        skeleton = "".join(parts)
    else:
        skeleton = code
    skeleton = _norm(skeleton)
    skeleton = re.sub(r"\n{3,}", "\n\n", skeleton)
    return skeleton, _collect_strings(code)


def _digest_code(lang: str, body: str) -> tuple[str, list[str]]:
    if lang.lower() in _CPP_LANGS:
        sk, strs = _cpp_skeleton(body)
        return ("// [cpp]\n" + sk) if sk.strip() else "", strs
    limit = _NONCPP_LIMITS.get(lang.lower(), 300)
    txt = _clip(_norm(body), limit)
    return ("// [%s]\n%s" % (lang or "text", txt)) if txt else "", []


def digest_reply(reply: str) -> str:
    """把一轮助手回复压成确定性的结构化摘要（零 token）。"""
    text = (reply or "").replace("\r\n", "\n").replace("\r", "\n")
    blocks = raw_code_blocks(text)
    prose_parts: list[str] = []
    last = 0
    for m in _FENCE_RE.finditer(text):
        prose_parts.append(text[last:m.start()])
        last = m.end()
    prose_parts.append(text[last:])
    prose = _norm("\n".join(prose_parts))
    if not blocks and not prose:
        return ""

    out: list[str] = []
    if prose:
        out.append("【改动要点】\n" + _clip(prose, 650))
    code_lines: list[str] = []
    strings: list[str] = []
    seen: set[str] = set()
    for lang, body in blocks:
        piece, strs = _digest_code(lang, body)
        if piece:
            code_lines.append(piece)
        for s in strs:
            if s not in seen:
                seen.add(s)
                strings.append(s)
    if code_lines:
        out.append("【代码结构】\n" + "\n\n".join(code_lines))
    if strings:
        if len(strings) > 16:
            strings = strings[:16]
        line = " ".join(strings)
        if len(line) > 240:
            line = line[:240].rstrip() + '…"'
        out.append("【关键字符串】\n" + line)
    if not out:
        out.append(_clip(_norm(text), 600))
    return "\n\n".join(out)


def digest_sha256(reply: str) -> str:
    import hashlib
    return hashlib.sha256(digest_reply(reply).encode("utf-8")).hexdigest()[:16]
