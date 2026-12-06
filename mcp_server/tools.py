# -*- coding: utf-8 -*-
"""三个 MCP tool 的**纯函数**实现 —— 不依赖 ``mcp`` 包。

为什么把它们和协议层分开：``mcp`` 是可选依赖，而"工具到底干了什么"不该因为没装
它就没人验。这个文件只 import ``ctxlattice`` 的**公开面** + 标准库，所以
``tests/test_mcp_tools.py`` 可以离线跑，且跑的就是协议层调用的那几个函数。

三条纪律：

1. **服务端不自造 ``session_id``。** 会话 id 由 ``SqliteStore`` 按 ``store_id`` 派生
   （``s-<store_id>``），工具只把它**报回去**。自造一个随机 id 的后果是每次调用都
   落在一条新会话上，而报告里看起来只是"轨迹有点碎"。
2. 每个 tool 自己开库、自己关库：MCP 是长驻进程，但**一次调用一个连接**，
   免得把 ``BEGIN IMMEDIATE`` 的写锁跨请求持有（R4）。
3. 不碰 ``sqlite3``、不碰 ``ctxlattice.store_sqlite`` 的内部符号 —— 换存储实现时，
   这三个函数的调用点不需要跟着改。

⚠️ **P9 的检出窗口在这里不存在**：每个 tool 调用都新建一个 ``Session``，而
``_check_foreign_driver`` 需要"同一条 Session 里两次观察"才成立。所以本模块与
本地 SDK 交替写同一条会话时，两条对话会静默混进同一条 ``turn`` 链、且没有信号。
处置在部署侧：**MCP 服务必须是该 store 的唯一写者**（本地 SDK 换一个 ``store_id``）。
`tests/test_mcp_tools.py` 里有两条用例分别钉住"会混且无信号"与"长驻 Session 仍能检出"。
"""

from __future__ import annotations

from typing import Sequence

from ctxlattice import Policy, Session, SqliteStore, to_otlp_fields

#: 默认 policy。MCP 场景下"一轮一调用"，边界频率取默认值即可 ——
#: 这里**不**暴露 policy 参数：把策略调参放进 LLM 可达的接口里，
#: 等于让模型决定自己的成本口径。
DEFAULT_POLICY = Policy()


def _open(db_path: str, store_id: str, *, session_id: str | None = None) -> SqliteStore:
    """开库。注意 ``open()`` 会补种子行（``store`` / ``session`` / ``num_alloc``）：

    所以"只读"的 tool 在**新库**上也会留下这几行元数据 —— 它们不改任何既有行，
    但"连一个字节都没写"这句话不成立于全新路径。
    """
    return SqliteStore(db_path, store_id=store_id, session_id=session_id)


def _close(store: SqliteStore, session: Session | None) -> None:
    if session is not None:
        session.close()
    store.close()


def memory_write(db_path: str, store_id: str, lines: Sequence[str]) -> dict:
    """把模型给出的 T/P/R/E 增量写进键树。

    返回 ``{"session_id", "store_id", "changed"}``。``changed=False`` 说明这批增量
    与库里已有的内容**等价**（重复行 / no-op 归并），``rev`` 不前进 —— 这是设计
    意图，不是失败。

    增量非法（层级顺序写错、编号被指定……）→ ``AttributionError`` 直接抛出：
    那是**调用方的程序错误**，把它转成"写入成功"会让模型永远学不会正确格式。
    """
    store = _open(db_path, store_id)
    session = Session.open(store=store, policy=DEFAULT_POLICY)
    try:
        stat = session.attribute(list(lines))
        return {
            "session_id": store.session_id,
            "store_id": store_id,
            "changed": bool(stat is not None and stat.changed),
        }
    finally:
        _close(store, session)


def memory_assemble(db_path: str, store_id: str, user_text: str) -> dict:
    """装配一轮 payload 并**真的发出一轮**（``send()``）。

    ⚠️ **有副作用**：``send()`` 会 append 一轮（U 段必然是新的 user 行），所以这个
    tool 不是只读的。工具描述里写死这一点，免得模型把它当"预览"反复调用 ——
    每调一次，transcript 就长一轮。

    返回 ``{"session_id", "tokens", "sha16", "degraded", "boundary"}``：
    ``sha16`` 是 payload 字节的指纹（同一输入应当逐字节相同），``degraded``
    说明这一轮不在设计路径上（原因见 ``session.degradation_log()``）。
    """
    store = _open(db_path, store_id)
    session = Session.open(store=store, policy=DEFAULT_POLICY)
    try:
        payload = session.send(user_text)
        return {
            "session_id": store.session_id,
            "tokens": payload.token_count,
            "sha16": payload.sha16,
            "degraded": payload.degraded,
            "boundary": payload.boundary,
        }
    finally:
        _close(store, session)


def trace_query(db_path: str, session_id: str, store_id: str = "default") -> dict:
    """读一条会话的轨迹树，返回 OTLP 形状的 ``{"trace_id", "spans"}``。

    只读 ``span`` 表：**不进** ``rev``、不进装配、不产生任何 ``turn``。
    排序是存储层定的 ``ORDER BY start_tick, rowid``（同一 tick 内按发芽次序），
    所以同一个库两次查询的结果一致。

    ``store_id`` 只在"打开库"这一步用到（``SqliteStore`` 要它来定位键树）。
    给一个与调用方不一致的值**不会**读到别人的键树 —— 这个函数只读 span，而
    ``span`` 是按 ``session_id`` 挂的；但 ``open()`` 会补一行种子（``ON CONFLICT
    DO NOTHING``，不改任何既有行）。所以还是把真实的 ``store_id`` 传进来最干净。
    """
    store = _open(db_path, store_id, session_id=session_id)
    store.open()
    try:
        spans = store.read_spans(session_id)
    finally:
        store.close()
    fields = [to_otlp_fields(span) for span in spans]
    return {
        "trace_id": fields[0]["trace_id"] if fields else None,
        "spans": fields,
    }


__all__ = ["memory_assemble", "memory_write", "trace_query"]
