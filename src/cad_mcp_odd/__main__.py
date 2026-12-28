"""命令行入口: python -m cad_mcp_odd"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys

from .config import load_config
from .server import serve
from .version import __version__


def main() -> int:
    parser = argparse.ArgumentParser(prog="cad-mcp-odd", description="面向 AI 的 CAD 控制 MCP 服务器")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("-c", "--config", help="JSON 配置文件路径")
    parser.add_argument(
        "--cad-type",
        choices=["autocad", "gcad", "gstarcad", "zwcad"],
        help="目标 CAD 类型（覆盖配置文件）",
    )
    parser.add_argument("--log-level", help="日志级别，如 DEBUG / INFO / WARNING")
    parser.add_argument(
        "--read-only", action="store_true", help="仅允许读图、预览和会话快照；不启动或修改 CAD"
    )
    parser.add_argument(
        "--modules", metavar="NAMES", help="core（默认）、fire、tianzheng、tianzheng,fire 或 all"
    )
    parser.add_argument(
        "--tool-language", choices=["zh", "en"], help="工具清单与输入说明的语言 / MCP tool descriptions"
    )
    parser.add_argument("--list-tools", action="store_true", help="以 JSON 列出当前工具后退出，不连接 CAD")
    args = parser.parse_args()

    overrides: dict = {}
    if args.modules is not None:
        overrides["modules"] = args.modules
    if args.tool_language:
        overrides["tool_language"] = args.tool_language
    if args.read_only:
        overrides["read_only"] = True
    if args.cad_type:
        overrides["cad"] = {"type": args.cad_type}
    if args.log_level:
        overrides["log_level"] = args.log_level.upper()

    try:
        config = load_config(args.config, overrides=overrides or None)
    except (OSError, ValueError) as exc:
        parser.error(f"配置加载失败 {exc}")

    try:
        if args.list_tools:
            from .tools import build_registry

            tools = build_registry(config.modules)
            print(
                json.dumps(
                    {
                        "version": __version__,
                        "tool_language": config.tool_language,
                        "modules": config.modules,
                        "read_only": config.read_only,
                        "tools": [
                            s.name
                            for s in tools.values()
                            if not config.read_only or s.read_only_args is not None
                        ],
                    }
                )
            )
            return 0
        asyncio.run(serve(config))
    except ImportError as exc:
        parser.error(f"模块加载失败 {exc}")
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
