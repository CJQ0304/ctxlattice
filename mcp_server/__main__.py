# -*- coding: utf-8 -*-
"""``python -m mcp_server --db <path> --store <id>``。

只做参数解析与启动；三个 tool 的实现与协议注册都在 ``mcp_server`` 包里。
参数用显式开关而不是位置参数：起服务时敲错一个路径的代价是"服务起在别处"，
而 stdio 服务起错之后**没有任何输出**，看不出错在哪。
"""

from __future__ import annotations

import argparse
import sys

from . import MISSING_MCP_HINT, build_server


def main(argv: list[str] | None = None) -> int:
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
