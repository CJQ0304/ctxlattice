# -*- coding: utf-8 -*-
"""五个 MCP tool 的**纯函数**实现 —— 不依赖 ``mcp`` 包。

为什么把它们和协议层分开：``mcp`` 是可选依赖，而"工具到底干了什么"不该因为没装
它就没人验。这个文件只 import ``ctxlattice`` 的**公开面** + 标准库，所以
``tests/test_mcp_tools.py`` 可以离线跑，且跑的就是协议层调用的那几个函数。

四条纪律：

1. **服务端不自造 ``session_id``。** 会话 id 由 ``SqliteStore`` 按 ``store_id`` 派生
   （``s-<store_id>``），工具只把它**报回去**。自造一个随机 id 的后果是每次调用都
   落在一条新会话上，而报告里看起来只是"轨迹有点碎"。
2. **进程内复用长驻 ``Session``**（按 ``(库绝对路径, store_id)``，每键一把锁）。
   这不是性能优化，是 P9 能否被检出的**前提**：``_writes_halted`` 挂在 Session 上，
   每次调用新建一个 Session 就等于每次都把它清零 —— 两个驱动交错写时那四条轮次会
   全部成功、``concurrent_driver`` 一次都不出现，而库里每一行都合法。复用之后停写位
   跨调用有效（``tests/test_mcp_tools.py`` 有两组用例盯着，含"改动前"的对照）。
3. **只读取数用 ``read_only=True`` 的存储**：``file:…?mode=ro``，不迁移、不建种子行、
   写事务直接拒。否则一次"查询"会顺手建出 ``store`` / ``session`` 两行，而调用方以为
   自己什么都没改。
4. 不碰 ``sqlite3``、不碰 ``ctxlattice.store_sqlite`` 的内部符号 —— 换存储实现时，
   这三个函数的调用点不需要跟着改。

返回值统一带 **``store_writable``** 与 **``degrade_reason``**：前者是
``Session.stats()`` 里真实存在的字段（``_halt_writes`` 会把它置 False），后者取自
本轮的 ``payload.degrade_reason``（装配类 tool）或事件流水的最后一条（其它 tool）。
**刻意不叫 ``writes_halted``**：那个名字在公开面上不存在，而 ``store_writable=False``
还包括"库坏了 / 磁盘满 / 连接只读"这些与 P9 无关的原因 —— 要分清是哪一种只能看
``degrade_reason``（``concurrent_driver`` 就是停写那条）。
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass, field
from typing import Sequence

from ctxlattice import (
    Policy,
    QueryError,
    Session,
    SqliteStore,
    assert_writable_lines,
    derive_trace_id,
    fetch_event,
    make_counter,
    query_tree,
    to_otlp_fields,
)

#: 默认 policy。MCP 场景下"一轮一调用"，边界频率取默认值即可 ——
#: 这里**不**暴露 policy 参数：把策略调参放进 LLM 可达的接口里，
#: 等于让模型决定自己的成本口径。
DEFAULT_POLICY = Policy()

#: 只读查询用的计数器（惰性建一次：exact 模式下加载编码器不便宜）。
_COUNTER = None


def _counter():
    global _COUNTER
    if _COUNTER is None:
        _COUNTER = make_counter(DEFAULT_POLICY)
    return _COUNTER


def _read_state(db_path: str, store_id: str) -> dict:
    """只读旁路顺带报告写侧健康：有长驻会话就带上它的 ``store_writable`` /
    ``degrade_reason``，没有就是 ``None``（与 ``trace_query`` 同法）。"""
    entry = _peek(db_path, store_id)
    state: dict = {"store_writable": None, "degrade_reason": None}
    if entry is not None:
        with entry.lock:
            state = _state(entry.session)
    return state


# ---------------------------------------------------------------------------
# 长驻会话注册表（P9 检出窗口的前提）
# ---------------------------------------------------------------------------
@dataclass
class _Entry:
    """一条 ``(库, store)`` 的长驻会话。``lock`` 是**每键一把**：只串行化同一份库。"""

    store: SqliteStore
    session: Session
    lock: threading.Lock = field(default_factory=threading.Lock)


_REGISTRY: dict[tuple[str, str], _Entry] = {}
#: 只保护字典本身（建 / 取），**不覆盖** tool 的执行 —— 否则不同库之间也会互相等。
_REGISTRY_LOCK = threading.Lock()


def _key(db_path: str, store_id: str) -> tuple[str, str]:
    """``(绝对路径, store_id)``。用绝对路径：同一份库的两种写法不该建出两个驱动。"""
    return (os.path.abspath(os.fspath(db_path)), str(store_id))


def _entry(db_path: str, store_id: str) -> _Entry:
    """取（或建）这条 ``(库, store)`` 的长驻会话。**写路径**用。"""
    key = _key(db_path, store_id)
    with _REGISTRY_LOCK:
        entry = _REGISTRY.get(key)
        if entry is None:
            store = SqliteStore(db_path, store_id=store_id)
            # 建失败就什么都不缓存：下一次调用照旧大声失败，不缓存半个驱动。
            session = Session.open(store=store, policy=DEFAULT_POLICY)
            entry = _Entry(store=store, session=session)
            _REGISTRY[key] = entry
        return entry


def _peek(db_path: str, store_id: str) -> _Entry | None:
    """只看有没有，不建。读路径用它：读不该顺手造一个驱动出来。"""
    with _REGISTRY_LOCK:
        return _REGISTRY.get(_key(db_path, store_id))


def close_all() -> None:
    """关掉进程内所有长驻会话（测试与进程退出时用）。

    生产上不必显式调：stdio 服务随进程结束，SQLite 会把未提交的事务回滚。
    但**测试必须**调 —— 否则上一条用例的会话还挂在同一个库文件上，下一条用例看到的
    就不是"刚打开的那份库"。
    """
    with _REGISTRY_LOCK:
        entries = list(_REGISTRY.values())
        _REGISTRY.clear()
    for entry in entries:
        entry.session.close()
        entry.store.close()


def _state(session: Session, *, payload=None) -> dict:
    """``store_writable`` + ``degrade_reason``：两份**实际存在**的公开字段。

    装配类 tool 直接用 ``payload.degrade_reason``（逐轮精确）；其余 tool 退回
    "事件流水的最后一条"—— 那是同一件事的较粗粒度版本。写在这里而不是每个 tool
    各拍一份，免得三个出口各说各话。
    """
    reason = None
    if payload is not None:
        reason = payload.degrade_reason
    else:
        log = session.degradation_log()
        if log:
            last = log[-1].reason
            reason = getattr(last, "value", str(last))
    return {
        "store_writable": bool(session.stats().store_writable),
        "degrade_reason": reason,
    }


# ---------------------------------------------------------------------------
# 五个 tool
# ---------------------------------------------------------------------------
def memory_write(db_path: str, store_id: str, lines: Sequence[str]) -> dict:
    """把模型给出的 T/P/R/E 增量写进键树。

    返回 ``{"session_id", "store_id", "changed", "store_writable", "degrade_reason"}``。
    ``changed=False`` 说明这批增量与库里已有内容**等价**（重复行 / no-op 归并），
    ``rev`` 不前进 —— 这是设计意图，不是失败。

    增量非法（层级顺序写错、编号被指定……）→ ``AttributionError`` 直接抛出：
    那是**调用方的程序错误**，把它转成"写入成功"会让模型永远学不会正确格式。

    **预留主题守卫**：增量里出现 ``T 工作流上下文`` → ``QueryError`` 拒绝 ——
    预留主题只由确定性摄取通道写入；模型经 MCP 也不能往里写归因。
    """
    assert_writable_lines(list(lines))
    entry = _entry(db_path, store_id)
    with entry.lock:
        stat = entry.session.attribute(list(lines))
        state = _state(entry.session)
    return {
        "session_id": entry.store.session_id,
        "store_id": store_id,
        "changed": bool(stat is not None and stat.changed),
        **state,
    }


def memory_assemble(db_path: str, store_id: str, user_text: str) -> dict:
    """装配一轮 payload 并**真的发出一轮**（``send()``）。

    ⚠️ **有副作用**：``send()`` 会 append 一轮（U 段必然是新的 user 行），所以这个
    tool 不是只读的。工具描述里写死这一点，免得模型把它当"预览"反复调用 ——
    每调一次，transcript 就长一轮。

    ⚠️ 连续调用会带 ``missing_assistant``：上一轮的回复**从未登记**（本服务没有
    "登记回复"的 tool），于是下一轮按 F10 插入固定标记并如实标降级。这是诚实的记录，
    不是错误 —— 但它会盖住别的原因，所以报告要连 ``degrade_reason`` 一起看。

    返回 ``{"session_id", "tokens", "sha16", "degraded", "boundary",
    "store_writable", "degrade_reason"}``；``sha16`` 是 payload 字节的指纹
    （同一输入应当逐字节相同）。
    """
    entry = _entry(db_path, store_id)
    with entry.lock:
        payload = entry.session.send(user_text)
        state = _state(entry.session, payload=payload)
    return {
        "session_id": entry.store.session_id,
        "tokens": payload.token_count,
        "sha16": payload.sha16,
        "degraded": payload.degraded,
        "boundary": payload.boundary,
        **state,
    }


def memory_query(
    db_path: str, store_id: str, path: str | None = None,
    query: str | None = None, max_tokens: int = 1024,
) -> dict:
    """只读查三层键树：无参 = 骨架；``path`` = 主题 / 目的；``query`` = 关键词搜索。

    **只读**：用 ``read_only=True`` 的连接读（不建库、不迁移、不写、不产轮次）；
    库不存在 → ``text="[mem] 尚无记忆（库不存在）"``、``rev=None``（不建库、不抛）。
    输出总 token（含表头与截断页脚）不超过 ``max_tokens``（下限 128）。
    参数非法（path 不存在 / path 与 query 同时给 / 太小的 max_tokens）→ ``QueryError``。
    """
    state = _read_state(db_path, store_id)
    if not os.path.exists(os.fspath(db_path)):
        text = "[mem] 尚无记忆（库不存在）"
        return {
            "text": text, "level": "skeleton", "path": None, "query": None,
            "rev": None, "hits": None, "truncated": False, "shown_lines": 0,
            "total_lines": 0, "token_count": _counter().count(text), **state,
        }
    store = SqliteStore(db_path, store_id=store_id, read_only=True)
    store.open()
    try:
        result = query_tree(store, path=path, query=query,
                            max_tokens=max_tokens, counter=_counter())
    finally:
        store.close()
    return {
        "text": result.text, "level": result.level, "path": result.path,
        "query": result.query, "rev": result.rev, "hits": result.hits,
        "truncated": result.truncated, "shown_lines": result.shown_lines,
        "total_lines": result.total_lines, "token_count": result.token_count,
        **state,
    }


def memory_fetch(
    db_path: str, store_id: str, sha16: str, offset: int = 0,
    max_tokens: int = 1024,
) -> dict:
    """按 16 位 ``sha16`` 取回 E 节点原文（校验哈希；``offset`` 支持字符分页）。

    **只读**（同上）。``sha16`` 格式非法 → ``QueryError``；格式合法但库里没有 →
    ``status="not_found"``（不抛）。取回内容与登记指纹不符 → ``status="drift"``，
    此时正文不给（``text`` 只有表头与说明行）。库不存在 → ``status="not_found"``。
    """
    if (not isinstance(sha16, str) or len(sha16) != 16
            or any(ch not in "0123456789abcdef" for ch in sha16)):
        raise QueryError("sha256 必须是 16 位小写十六进制，实测 %r" % (sha16,))
    state = _read_state(db_path, store_id)
    if not os.path.exists(os.fspath(db_path)):
        return {
            "sha256": sha16, "status": "not_found", "summary": None, "bytes": None,
            "text": None, "offset": offset, "next_offset": None,
            "truncated": False, "token_count": 0, **state,
        }
    store = SqliteStore(db_path, store_id=store_id, read_only=True)
    store.open()
    try:
        result = fetch_event(store, sha16, offset=offset,
                             max_tokens=max_tokens, counter=_counter())
    finally:
        store.close()
    return {
        "sha256": result.sha16, "status": result.status, "summary": result.summary,
        "bytes": result.nbytes, "text": result.text, "offset": result.offset,
        "next_offset": result.next_offset, "truncated": result.truncated,
        "token_count": result.token_count, **state,
    }


def trace_query(db_path: str, session_id: str, store_id: str = "default") -> dict:
    """读一条会话的轨迹树，返回 OTLP 形状的 ``{"trace_id", "spans"}``。

    **只读**：用 ``read_only=True`` 打开（``file:…?mode=ro``：不迁移、不建种子行、
    写事务直接拒），所以"查一下轨迹"不会顺手改库。只有记录器写过的 span 才有得读 ——
    本服务自己不产 span。

    ``trace_id`` **永远派生**（``sha256("ctxspan1" + session_id)``），不看库里有没有
    行：它只依赖 ``session_id``，所以"库不存在 / 库在但没有这个会话 / 有轨迹"三种情形
    给出的是**同一个** trace_id。返回 ``None`` 等于让同一个会话两次查询得到两个不同的
    头，那句"trace_id 是派生量"在边界上就不成立。

    库文件不存在 → 空轨迹（不建库、不抛）。"查一个还没建的库"与"查一个不存在的会话"
    是同一类诚实的空结果；顺手 CREATE 一个库才是真的错。

    ⚠️ 库存在但是 **v1 老库**（没有 ``span`` 表）→ 抛 ``StoreError``：那不是
    "没有轨迹"，是"这个库的结构里根本没有轨迹这一层"，两者不该混成同一个返回值。

    排序由存储层定（``ORDER BY start_tick, rowid``：同一 tick 内按发芽次序），
    所以同一个库两次查询的结果一致。

    若本进程正握着这条 ``(库, store)`` 的长驻会话，返回值会带上它的
    ``store_writable`` / ``degrade_reason``（否则两个字段为 ``None``）：
    "写那边已经停了吗"是查轨迹时最该顺便回答的问题。
    """
    fields: list[dict] = []
    if os.path.exists(os.fspath(db_path)):
        store = SqliteStore(db_path, store_id=store_id, session_id=session_id,
                            read_only=True)
        store.open()
        try:
            fields = [to_otlp_fields(span) for span in store.read_spans(session_id)]
        finally:
            store.close()

    entry = _peek(db_path, store_id)
    state: dict = {"store_writable": None, "degrade_reason": None}
    if entry is not None:
        with entry.lock:
            state = _state(entry.session)
    return {
        "trace_id": derive_trace_id(session_id),
        "spans": fields,
        **state,
    }


__all__ = ["DEFAULT_POLICY", "close_all", "memory_assemble", "memory_fetch",
           "memory_query", "memory_write", "trace_query"]
