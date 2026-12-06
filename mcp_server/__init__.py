# -*- coding: utf-8 -*-
"""MCP 服务端（**可选额外包**）。

核心 SDK 与 ``mcp_server.tools`` 都不需要 ``mcp`` 包 —— 只有"把这三个 tool 挂到
MCP 协议上、起一个 stdio 服务"这一步需要它。所以：

* ``tools.py`` 是纯函数，离线可测；
* 本文件里的 ``build_server()`` 才去 import ``mcp``，缺了就抛一句**能照着做**的话。

为什么不在模块顶层 import ``mcp``：那会让 ``mcp_server.tools`` 也变成"必须装 mcp
才能 import"，而"没装依赖时工具本身是否还正确"恰恰是最该被离线验的部分
（``tests/test_mcp_tools.py`` 就是跑在没有 ``mcp`` 的环境里的）。
"""

from __future__ import annotations

from .tools import memory_assemble as _memory_assemble
from .tools import memory_write as _memory_write
from .tools import trace_query as _trace_query

#: 缺依赖时给出的那句话：**能照着做**，不是"Something went wrong"。
MISSING_MCP_HINT = (
    "MCP 服务端需要可选依赖 mcp。请安装：pip install 'ctxlattice[mcp]'"
    "（或 pip install 'mcp>=1.0'）。"
    "注意：核心 SDK 与 mcp_server.tools 里的三个纯函数**不需要**它 —— "
    "只有把工具挂到 MCP 协议上时才需要。"
)


def _import_fastmcp():
    """取 ``mcp.server.fastmcp.FastMCP``，并把 ImportError 译成人话。"""
    try:
        from mcp.server.fastmcp import FastMCP     # type: ignore[import-not-found]
    except ImportError as exc:
        raise ImportError(MISSING_MCP_HINT) from exc
    return FastMCP


def build_server(db_path: str, store_id: str = "default"):
    """构造一个只挂三个 tool 的 MCP 服务端（未安装 ``mcp`` 时抛 ImportError）。

    三个 tool 的**描述**是接口的一部分，尤其是 ``memory_assemble`` 那一句
    "会产生一轮、有副作用"：模型按描述决定要不要重试，描述漏了它就会把
    transcript 刷长。

    ⚠️ **P9 在这个形状下的检出窗口不存在**（这是已知缺口，不是 bug）。会话层的
    ``_check_foreign_driver`` 靠"同一条 Session 里两次观察"成立，而本服务的
    每个 tool 调用都新建一个 ``Session``，``_writes_halted`` 随它一起销毁。于是两个
    驱动（MCP + 本地 SDK）交替写同一条会话时，两条对话会**静默地混进同一条 turn
    链**，一次 ``concurrent_driver`` 都不会出现；库里每一行都合法、payload 也照常
    产出。`tests/test_mcp_tools.py` 用两条用例钉住了这件事（会混、且无信号）以及
    "长驻 Session 的形状仍然检得出来"。

    => **这个服务必须是该 store 的唯一写者。** 本地 SDK 请换一个 ``store_id``
    （会话 id 由它派生：``s-<store_id>``），不要指向同一个库里的同一个 store。
    """
    FastMCP = _import_fastmcp()
    server = FastMCP("ctxlattice")

    @server.tool()
    def memory_write(lines: list[str]) -> dict:
        """把结构化的 T/P/R/E 增量写进这份记忆库（一行一个节点，缩进表示层级）。

        返回 {"session_id", "store_id", "changed"}；changed=False 表示这批增量与
        库里已有内容等价（重复或 no-op），不算失败。增量格式错会直接报错。
        """
        return _memory_write(db_path, store_id, lines)

    @server.tool()
    def memory_assemble(user_text: str) -> dict:
        """装配并**发出一轮**：返回这一轮输入包的 token 数、指纹、是否降级、是否边界。

        注意：本工具**有副作用** —— 它会 append 一轮对话（不是预览）。
        返回的 sha16 是输入包字节的指纹：同一份历史 + 同一句 user_text 应当得到
        同一个 sha16；不同就说明这一轮不在设计路径上（看 degraded）。
        """
        return _memory_assemble(db_path, store_id, user_text)

    @server.tool()
    def trace_query(session_id: str) -> dict:
        """读一条会话的轨迹树（只读，不产生任何轮次）：返回 {trace_id, spans}。

        spans 是 OTLP 形状的节点列表，按 (start_tick, 发芽次序) 排序；
        kind ∈ {turn, llm_call, tool_call, compaction}，status=unclosed 表示
        "开始了但没有结论"（进程在 span 内被杀），它是正确的记录，不是超时。
        不会产生轮次或 span；首次打开一个新库时会补必需的种子行。
        """
        return _trace_query(db_path, session_id, store_id)

    return server


__all__ = ["MISSING_MCP_HINT", "build_server"]
