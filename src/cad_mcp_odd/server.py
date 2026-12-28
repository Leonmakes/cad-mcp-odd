"""MCP Python SDK 2.x 的工具注册、参数校验、调度与结构化结果编码。"""

from __future__ import annotations

import json
import logging
import sys
from typing import Any

import mcp.types as types
from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.stdio import stdio_server
from pydantic import ValidationError

from .config import AppConfig, load_config
from .errors import CadError, ErrorCode, classify, extract_hresults
from .inputs import CloseDocumentInput, ReopenDocumentInput
from .service import CadService
from .tool_spec import ToolSpec
from .tools import build_registry

logger = logging.getLogger(__name__)


def setup_logging(config: AppConfig) -> None:
    """日志一律走 stderr —— stdout 是 MCP 的 JSON-RPC 通道，写脏了会直接断连。"""
    handlers: list[logging.Handler] = [logging.StreamHandler(sys.stderr)]
    if config.log_file:
        config.log_file.parent.mkdir(parents=True, exist_ok=True)
        handlers.append(logging.FileHandler(config.log_file, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, config.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s | %(message)s",
        handlers=handlers,
        force=True,
    )


def _json_text(payload: dict[str, Any]) -> types.TextContent:
    text = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ": "))
    text.encode("utf-8")  # 孤立的 UTF-16 代理字符不能进入 stdio
    return types.TextContent(type="text", text=text)


def _encoding_failure(possible_write: bool) -> types.CallToolResult:
    error = CadError(
        ErrorCode.INTERNAL,
        "结果无法编码成有效的 UTF-8 JSON",
        hint="请核实实际结果，避免重发已提交的操作。",
        details={"outcome_unknown": possible_write},
    )
    return types.CallToolResult(
        content=[_json_text({"ok": False, "error": error.to_dict()})],
        is_error=True,
    )


def _fail(error: CadError) -> types.CallToolResult:
    try:
        return types.CallToolResult(
            content=[_json_text({"ok": False, "error": error.to_dict()})], is_error=True
        )
    except (TypeError, ValueError, RecursionError):
        return _encoding_failure(bool(error.details.get("outcome_unknown", True)))


def _validation_error(exc: ValidationError, tool: str) -> CadError:
    problems = [
        {
            "field": ".".join(str(p) for p in err["loc"]) or "(root)",
            "problem": err["msg"],
        }
        for err in exc.errors()[:10]
    ]
    return CadError(
        ErrorCode.INVALID_ARGS,
        f"工具 {tool} 的参数不合法",
        hint="按 details.problems 修正参数后重试；字段名和类型要与工具 schema 完全一致。",
        details={"problems": problems},
    )


async def _dispatch(
    spec: ToolSpec, service: CadService, arguments: dict[str, Any] | None
) -> types.CallToolResult:
    if not set(spec.required_modules).issubset(service.config.modules):
        return _fail(CadError(ErrorCode.INVALID_ARGS, "当前会话未启用所需模块"))
    arguments = dict(arguments or {})
    expected = None
    if service.config.read_only:
        try:
            spec.restrict(arguments)
        except CadError as exc:
            return _fail(exc)
    if spec.requires_binding and "expected_binding" not in arguments:
        return _fail(CadError(ErrorCode.INVALID_ARGS, f"{spec.name} 必须提供完整 expected_binding"))
    try:
        if spec.accepts_binding and "expected_binding" in arguments:
            expected = spec.binding_model.model_validate(arguments.pop("expected_binding")).model_dump()
        params = spec.model.model_validate(arguments)
    except ValidationError as exc:
        return _fail(_validation_error(exc, spec.name))

    binding_token = None
    try:
        if expected is not None:
            # 原文档已重开时，只有已登记的请求可走生命周期模块的完整签名比对。
            replay = (
                isinstance(params, (CloseDocumentInput, ReopenDocumentInput))
                and params.request_id in service.documents.records
            )
            if not replay:
                service._assert_target(expected, service._binding or {})
            binding_token = service._request_binding.set(expected)
        result = await spec.handler(service, params)
    except CadError as exc:
        logger.warning("工具 %s 失败: %s", spec.name, exc.message)
        return _fail(exc)
    except ValueError as exc:
        return _fail(CadError(ErrorCode.INVALID_ARGS, f"{spec.name} 参数或数据不合法：{exc}"))
    except OSError as exc:
        return _fail(CadError(ErrorCode.IO_ERROR, f"{spec.name} 文件读写失败：{exc}"))
    except Exception as exc:
        logger.exception("工具 %s 抛出未预期异常", spec.name)
        if extract_hresults(exc):
            return _fail(classify(exc, context=spec.name))
        return _fail(
            CadError(
                ErrorCode.INTERNAL,
                f"{spec.name} 内部错误：{exc}",
                details={"outcome_unknown": spec.read_only_args != {}},
            )
        )
    finally:
        if binding_token is not None:
            service._request_binding.reset(binding_token)

    try:
        return _encode_result(spec, result)
    except (TypeError, ValueError, RecursionError):
        logger.exception("工具 %s 的结果无法编码", spec.name)
        return _encoding_failure(spec.read_only_args != {})


def _encode_result(spec: ToolSpec, result: dict[str, Any]) -> types.CallToolResult:
    if not isinstance(result, dict):
        raise TypeError("工具结果必须是对象")
    # 处理器自己判定失败（例如单图元绘制未成功）
    if result.get("ok") is False:
        return types.CallToolResult(content=[_json_text(result)], is_error=True)

    contents: list[types.ContentBlock] = []
    if spec.image_key and result.get(spec.image_key):
        contents.append(
            types.ImageContent(
                type="image",
                data=result[spec.image_key],
                mime_type=result.get("mime_type", "image/png"),
            )
        )
        meta = {k: v for k, v in result.items() if k != spec.image_key}
        contents.append(_json_text({"ok": True, **meta}))
    else:
        contents.append(_json_text({"ok": True, **result}))
    return types.CallToolResult(content=contents)


def list_catalog(config: AppConfig, registry: dict[str, ToolSpec]) -> list[types.Tool]:
    """Only localize the descriptions on fresh schemas. Never mutate the registry or policy."""
    english = None
    if config.tool_language == "en":
        from .catalog_en import EnglishCatalog

        english = EnglishCatalog(config.modules)
    listed = []
    for spec in registry.values():
        if config.read_only and spec.read_only_args is None:
            continue
        schema = spec.input_schema(read_only=config.read_only)
        description = english.describe(spec, schema) if english else spec.description
        listed.append(
            types.Tool(
                name=spec.name,
                description=description,
                input_schema=schema,
                annotations=types.ToolAnnotations(
                    read_only_hint=(config.read_only or spec.read_only_args == {})
                    and spec.name not in {"drawing_snapshot", "cad_bind_session"},
                ),
            )
        )
    return listed


def _instructions(config: AppConfig) -> str:
    if config.tool_language == "en":
        if config.read_only:
            return (
                "Read-only CAD access. Attach to a running host only. No switching, zooming or edits. "
                "Snapshots write local evidence files."
            )
        return (
            "Use cad_connect to confirm the target before CAD work. Pass the returned binding as "
            "expected_binding. Use cad_batch for multiple operations. Check actual changes using "
            "queries, snapshots or captures. An idle host does not prove success. "
            "Do not repeat operations with unknown outcomes."
        )
    if config.read_only:
        return "只读模式。仅附着现有 CAD，不切换、不缩放、不改图。快照会写入本地证据目录。"
    return (
        "先用 cad_connect 核对目标，后续调用传 expected_binding。多个操作使用 cad_batch。"
        "命令提交或空闲不代表成功；用实体查询、快照或截图检查实际结果。结果未知时不要自动重发。"
    )


def create_server(config: AppConfig, service: CadService) -> Server:
    registry = build_registry(config.modules)
    listed = list_catalog(config, registry)

    async def on_list_tools(
        ctx: ServerRequestContext, params: types.PaginatedRequestParams | None
    ) -> types.ListToolsResult:
        return types.ListToolsResult(tools=listed)

    async def on_call_tool(
        ctx: ServerRequestContext, params: types.CallToolRequestParams
    ) -> types.CallToolResult:
        spec = registry.get(params.name)
        if spec is None:
            return _fail(
                CadError(
                    ErrorCode.INVALID_ARGS,
                    f"未知工具: {params.name}",
                    hint=f"可用工具: {', '.join(sorted(t.name for t in listed))}",
                )
            )
        return await _dispatch(spec, service, params.arguments)

    return Server(
        config.server_name,
        version=config.server_version,
        instructions=_instructions(config),
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )


async def serve(config: AppConfig | None = None) -> None:
    config = config or load_config()
    setup_logging(config)
    logger.info(
        "启动 %s v%s（目标 CAD: %s）",
        config.server_name,
        config.server_version,
        config.cad.display_name,
    )

    service = CadService(config)
    server = create_server(config, service)

    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        service.close()
        logger.info("服务器已停止")
