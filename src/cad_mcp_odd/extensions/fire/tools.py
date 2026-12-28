"""消防扩展的工具入口。显式轮廓可离线预览，宿主房间来源由组合入口注入。"""

from __future__ import annotations

import asyncio
import os
from functools import partial
from typing import Annotated, Any

from pydantic import Field, model_validator

from ...inputs import _Input
from ...service import CadService
from ...session import pinned
from ...tool_spec import ToolSpec
from ..plan import FloorSelection, RoomProvider
from .layout import fire_pipeline
from .outlines import ExtractedRoom, RoomOutline, Unit, explicit_plan

ENV_RULES = "CAD_MCP_ODD_FIRE_RULES"
Outlines = Annotated[list[RoomOutline | ExtractedRoom], Field(min_length=1, max_length=1000)]


class FireOptions(_Input):
    devices: list[Annotated[str, Field(min_length=1)]] = Field(
        min_length=1,
        max_length=32,
        description="所选规则中的设备键。内置示例含 smoke、heat、sprinkler、speaker、exit_sign、emergency_light",
    )
    units: Unit = Field(
        default="mm", description="输入房间、返回坐标和回绘的长度单位。规则长度固定为 mm，面积固定为 m²"
    )
    draw: bool = Field(
        default=False,
        description="仅显式为 true 才画到候选图层，内置规则用 AI-消防-候选-*，自定义规则用 AI-Fire-Candidate-*",
    )
    rules_path: str | None = Field(
        default=None,
        min_length=1,
        description="本机 JSON 规则。优先于 CAD_MCP_ODD_FIRE_RULES。未指定则使用中国地区示例，需人工复核",
    )
    skip_small: bool | None = Field(
        default=None, description="是否跳过分为 small 的烟感和温感房间。内置示例默认跳过，自定义规则默认保留"
    )

    @model_validator(mode="after")
    def unique_devices(self) -> FireOptions:
        if len(set(self.devices)) != len(self.devices):
            raise ValueError("devices 不能重复")
        return self


class FireDevicesInput(FireOptions):
    rooms: Outlines = Field(description="房间外环和可选孔洞。只预览时无需 CAD")


class CombinedInput(FireOptions, FloorSelection):
    rooms: Outlines | None = Field(default=None, description="省略则读取当前图纸。传入轮廓时不再采集 CAD")

    @model_validator(mode="after")
    def one_source(self) -> CombinedInput:
        if self.rooms is None and self.units != "mm":
            raise ValueError("图纸采集仅适用毫米。其他单位请直接提供 rooms")
        if self.rooms is not None and self.model_fields_set & FloorSelection.model_fields.keys():
            raise ValueError("rooms 不能与图纸采集参数混用")
        return self


@pinned
async def _suggest(
    service: CadService,
    params: FireDevicesInput | CombinedInput,
    *,
    provider: RoomProvider | None,
    legacy: bool,
) -> dict[str, Any]:
    if params.draw:
        service._require_writable("回绘候选点位")
    plan = None
    if params.rooms is not None:
        plan = await asyncio.to_thread(explicit_plan, params.rooms, params.units)
    options = params.model_dump(exclude={"rooms"})
    options["rules_path"] = params.rules_path or os.getenv(ENV_RULES) or None
    if plan is not None and not params.draw:
        result = await asyncio.to_thread(fire_pipeline, None, plan=plan, **options)
    else:
        result = await service._on_document(
            lambda: fire_pipeline(service.controller, provider=provider, plan=plan, **options),
            label="消防候选布点",
            timeout=service.config.cad.call_timeout * 10,
            side_effects=params.draw,
        )
    if legacy:
        return {
            **result,
            "deprecated_tool": "place_fire_devices",
            "replacement_tool": "suggest_fire_device_layout",
        }
    return result


def fire_tools(provider: RoomProvider | None, modules: tuple[str, ...]) -> list[ToolSpec]:
    source = (
        "可传 rooms 离线计算，省略时读取当前图纸的毫米房间轮廓。"
        if provider
        else "必须传入 rooms，可在无 CAD 环境下预览。"
    )
    descriptions = {
        "suggest_fire_device_layout": source + "按所选地区规则生成二维候选点位。默认仅预览。"
        "抽样结果不能证明消防合规，须人工复核，compliance_verified 固定为 false。",
        "place_fire_devices": "已弃用的兼容别名，请使用 suggest_fire_device_layout。" + source,
    }
    return [
        ToolSpec(
            name=name,
            description=description,
            model=CombinedInput if provider else FireDevicesInput,
            handler=partial(_suggest, provider=provider, legacy=name == "place_fire_devices"),
            read_only_args={"draw": False},
            required_modules=modules,
        )
        for name, description in descriptions.items()
    ]
