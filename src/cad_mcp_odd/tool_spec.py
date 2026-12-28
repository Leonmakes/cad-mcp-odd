"""所有工具共用的调用契约、定位信息和只读约束。"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel

from .errors import CadError, ErrorCode
from .inputs import BatchInput, BindingInput, FullBindingInput
from .service import CadService

Handler = Callable[[CadService, Any], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    model: type[BaseModel]
    handler: Handler
    #: 结果里承载图片的键（存在时额外产出一个 ImageContent）
    image_key: str | None = None
    # None 禁止；空字典允许；其他字典逐项限制混合读写工具，省略时使用安全值。
    read_only_args: dict[str, bool | None] | None = None
    required_modules: tuple[str, ...] = ()

    def restrict(self, arguments: dict[str, Any]) -> None:
        if self.read_only_args is None:
            raise CadError(ErrorCode.READ_ONLY, f"只读模式不允许调用 {self.name}")
        for key, safe in self.read_only_args.items():
            value = arguments.get(key)
            if value is not None and value is not safe:
                raise CadError(ErrorCode.READ_ONLY, f"只读模式不允许 {self.name} 使用该 {key} 参数")
            arguments[key] = safe

    @property
    def accepts_binding(self) -> bool:
        return self.name not in {
            "cad_connect",
            "cad_status",
            "cad_bind_session",
            "command_receipt",
            "document_operation_status",
            "diff_snapshots",
        }

    @property
    def requires_binding(self) -> bool:
        return self.name in {"close_document", "reopen_document", "drawing_snapshot"}

    @property
    def binding_model(self) -> type[BindingInput]:
        return FullBindingInput if self.requires_binding else BindingInput

    def input_schema(self, *, read_only: bool = False) -> dict[str, Any]:
        schema = self.model.model_json_schema()
        if self.model is BatchInput:
            # 单工具可省略 op，判别联合中的每一项都必须给出 op。
            for definition in schema["$defs"].values():
                if "op" in definition.get("properties", {}):
                    definition["properties"]["op"].pop("default", None)
                    definition["required"] = ["op", *definition.get("required", [])]
        if self.accepts_binding:
            schema["properties"]["expected_binding"] = {
                **self.binding_model.model_json_schema(),
                "description": "自动化测试应传入最近确认的 binding；拒绝旧 MCP 会话、其他进程或其他文档。整窗截图仅核对缓存绑定，document_verified 仍为 false。",
            }
            if self.requires_binding:
                schema.setdefault("required", []).append("expected_binding")
        if read_only and self.read_only_args:
            for key, safe in self.read_only_args.items():
                schema["properties"][key] = {"const": safe, "default": safe, "description": "只读模式固定值"}
        return schema
