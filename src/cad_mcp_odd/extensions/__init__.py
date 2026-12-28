"""可选工具的唯一组合入口。通用服务器不加载本包。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..tool_spec import ToolSpec

if TYPE_CHECKING:
    from ..catalog_en import EnglishCatalog


def extension_tools(modules: tuple[str, ...]) -> list[ToolSpec]:
    tools = []
    provider = None
    if "tianzheng" in modules:
        from importlib.util import find_spec

        if not all(find_spec(name) for name in ("numpy", "scipy")):
            raise ImportError(
                '天正模块需要 NumPy 和 SciPy。请安装 "cad-mcp-odd[tianzheng]" 或仅启用 core / fire'
            )
        from .tianzheng.analysis import analyze
        from .tianzheng.tools import extraction_tool

        tools.append(extraction_tool())
        provider = analyze
    if "fire" in modules:
        from .fire.tools import fire_tools

        tools.extend(fire_tools(provider, modules))
    return tools


def add_english_help(catalog: EnglishCatalog, modules: tuple[str, ...]) -> None:
    if "tianzheng" in modules:
        from .tianzheng.catalog_en import describe as describe_extraction

        describe_extraction(catalog)
    if "fire" in modules:
        from .fire.catalog_en import describe as describe_fire

        describe_fire(catalog, has_provider="tianzheng" in modules)
