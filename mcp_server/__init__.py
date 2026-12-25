# -*- coding: utf-8 -*-
"""MCP 服务端（**可选额外包**）。

核心 SDK 与 ``mcp_server.tools`` 都不需要 ``mcp`` 包 —— 只有"把这五个 tool 挂到
MCP 协议上、起一个 stdio 服务"这一步需要它。所以：

* ``tools.py`` 是纯函数，离线可测；
* 本文件里的 ``build_server()`` 才去 import ``mcp``，缺了就抛一句**能照着做**的话。

为什么不在模块顶层 import ``mcp``：那会让 ``mcp_server.tools`` 也变成"必须装 mcp
才能 import"，而"没装依赖时工具本身是否还正确"恰恰是最该被离线验的部分
（``tests/test_mcp_tools.py`` 就是跑在没有 ``mcp`` 的环境里的）。
"""

from __future__ import annotations

from .tools import memory_assemble as _memory_assemble
from .tools import memory_fetch as _memory_fetch
from .tools import memory_query as _memory_query
from .tools import memory_write as _memory_write
from .tools import trace_query as _trace_query

#: 缺依赖时给出的那句话：**能照着做**，不是"Something went wrong"。
MISSING_MCP_HINT = (
    "MCP 服务端需要可选依赖 mcp。请安装：pip install 'ctxlattice[mcp]'"
    "（或 pip install 'mcp>=1.0'）。"
    "注意：核心 SDK 与 mcp_server.tools 里的五个纯函数**不需要**它 —— "
    "只有把工具挂到 MCP 协议上时才需要。"
)


def _import_fastmcp():
    """取 ``mcp.server.fastmcp.FastMCP``，并把 ImportError 译成人话。"""
    try:
        from mcp.server.fastmcp import FastMCP     # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(MISSING_MCP_HINT) from exc
    return FastMCP


def mcp_available() -> bool:
    """可选依赖在不在。给 ``__main__`` 用：**先判依赖，再解析参数**。

    不调 ``build_server()`` 来试探：那会连带把五个 tool 注册一遍，而"依赖在不在"
    这个问题不该有副作用。
    """
    try:
        from mcp.server.fastmcp import FastMCP     # noqa: F401
    except ImportError:
        return False
    return True


def build_server(db_path: str, store_id: str = "default"):
    """构造一个只挂五个 tool 的 MCP 服务端（未安装 ``mcp`` 时抛 ImportError）。

    五个 tool 的**描述**是接口的一部分，尤其是 ``memory_assemble`` 那一句
    "会产生一轮、有副作用"：模型按描述决定要不要重试，描述漏了它就会把
    transcript 刷长。

    **P9 靠"进程内复用同一个 Session"才检出得来。** ``_writes_halted`` 挂在
    ``Session`` 上，若每个 tool 调用都新建一个 Session，它就等于每次被清零 ——
    两个驱动交替写时四条轮次会全部成功、``concurrent_driver`` 一次都不出现，
    而库里每一行都合法（发号是串行的、轮次连续）。所以 ``mcp_server.tools``
    按 ``(库绝对路径, store_id)`` 维持长驻 Session 与每键一把锁：停写位跨调用有效，
    之后的调用会报 ``store_writable=False`` 且 ``degrade_reason="concurrent_driver"``。

    这仍然**不是**"库层面的互斥"：本服务只能保护自己的进程。所以部署上仍需
    **这个服务是该 store 的唯一写者** —— 本地 SDK 请换一个 ``store_id``
    （会话 id 由它派生：``s-<store_id>``），别指向同一个库里的同一个 store。
    """
    FastMCP = _import_fastmcp()
    server = FastMCP("ctxlattice")

    @server.tool()
    def memory_write(lines: list[str]) -> dict:
        """把结构化的 T/P/R/E 增量写进这份记忆库（一行一个节点，缩进表示层级）。

        返回 {"session_id", "store_id", "changed"}；changed=False 表示这批增量与
        库里已有内容等价（重复或 no-op），不算失败。增量格式错会直接报错。
        预留主题「工作流上下文」只由确定性摄取写入：写它的 T 行会被拒绝。
        """
        return _memory_write(db_path, store_id, lines)

    @server.tool()
    def memory_query(path: str | None = None, query: str | None = None,
                     max_tokens: int = 1024) -> dict:
        """只读查三层键树（T 事物 → P 目的 → R 要求 / E 事件）：无参 = 骨架；
        path="T4" 看目的；path="T4/P4.1" 看叶子；query="关键词" 搜索（只匹配名字/摘要/正文）。

        返回 {"text", "level", "path", "query", "rev", "hits", "truncated",
        "shown_lines", "total_lines", "token_count", "store_writable", "degrade_reason"}。
        只读：不写库、不建库（库不存在时 text 说明尚无记忆）。输出有 token 上限；
        被截断时 text 末尾有 "[mem] truncated: ..." 提示，可按提示缩小查询范围。
        参数非法（path 不存在、path 与 query 同时给、max_tokens < 128）会报错。
        """
        return _memory_query(db_path, store_id, path=path, query=query,
                             max_tokens=max_tokens)

    @server.tool()
    def memory_fetch(sha16: str, offset: int = 0, max_tokens: int = 1024) -> dict:
        """按 16 位 sha16（回执或 E 行里的指纹）只读取回 E 节点原文并校验哈希。

        返回 {"sha256", "status", "summary", "bytes", "text", "offset", "next_offset",
        "truncated", "token_count", "store_writable", "degrade_reason"}；
        status ∈ {ok, binary, drift, missing, not_found}。drift 表示原文与登记指纹不符
        （此时不给正文）；被截断时按 next_offset 继续取。只读。
        """
        return _memory_fetch(db_path, store_id, sha16, offset=offset,
                             max_tokens=max_tokens)

    @server.tool()
    def memory_assemble(user_text: str) -> dict:
        """装配并**发出一轮**：返回这一轮输入包的 token 数、指纹、是否降级、是否边界。

        注意：本工具**有副作用** —— 它会 append 一轮对话（不是预览）。连续调用会带
        missing_assistant 标记，因为上一轮的回复从未登记（本服务没有"登记回复"的
        tool），那是诚实的记录而不是错误。返回的 sha16 是输入包字节的指纹：同一份
        历史 + 同一句 user_text 应当得到同一个 sha16。store_writable=False 表示本会话
        已停写（degrade_reason 说明原因，concurrent_driver 即"同一会话有第二个驱动"）。
        """
        return _memory_assemble(db_path, store_id, user_text)

    @server.tool()
    def trace_query(session_id: str) -> dict:
        """读一条会话的轨迹树（只读，不产生任何轮次、不写库）：返回 {trace_id, spans}。

        spans 是 OTLP 形状的节点列表，按 (start_tick, 发芽次序) 排序；
        kind ∈ {turn, llm_call, tool_call, compaction}，status=unclosed 表示
        "开始了但没有结论"（进程在 span 内被杀），它是正确的记录，不是超时。
        只有被记录器写过的 span 才有得读；本服务自己不产 span。
        trace_id 永远由 session_id 派生（与有没有轨迹无关），库不存在时返回空轨迹
        且**不会建库**；v1 老库（没有 span 表）会报错 —— 那不是"没有轨迹"。
        """
        return _trace_query(db_path, session_id, store_id)

    return server


__all__ = ["MISSING_MCP_HINT", "build_server", "mcp_available"]
