# -*- coding: utf-8 -*-
"""``python -m mcp_server --db <path> --store <id>``。

只做参数解析与启动；三个 tool 的实现与协议注册都在 ``mcp_server`` 包里。
参数用显式开关而不是位置参数：起服务时敲错一个路径的代价是"服务起在别处"，
而 stdio 服务起错之后**没有任何输出**，看不出错在哪。

**先查依赖、再解析参数**：``argparse`` 会为缺少 ``--db`` 打一段 usage，而用户真正
需要看的是"没装 mcp，该 pip install 什么"。裸跑 ``python -m mcp_server`` 时，usage
只会把人引到"参数又写错了"上去 —— 那不是问题所在。
"""

from __future__ import annotations

import argparse
import sys

from . import MISSING_MCP_HINT, build_server, mcp_available


def main(argv: list[str] | None = None) -> int:
    if not mcp_available():
        # 缺依赖时**无论带不带参数**都先给这句人话，退出码 2（依赖/配置错误）。
        print(MISSING_MCP_HINT, file=sys.stderr)
        return 2

    parser = argparse.ArgumentParser(
        prog="python -m mcp_server",
        description="把 ctxlattice 的三个 tool 挂到一个 MCP stdio 服务上。")
    parser.add_argument("--db", required=True, help="SQLite 库文件路径（不存在则新建）")
    parser.add_argument("--store", default="default",
                        help="store_id（键树的作用域根），默认 default")
    args = parser.parse_args(argv)

    try:
        server = build_server(args.db, args.store)
    except ImportError as exc:
        # 人话已经在 build_server 里写好；这里不重复包装，免得同一条信息出现两遍。
        print(exc, file=sys.stderr)
        return 2
    server.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
