"""识别房间、报告命名依据并按需回绘外环、内环与标注。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from pydantic import Field

from ...ops import AnyOp, PolylineOp, TextOp
from ...service import CadService
from ...tool_spec import ToolSpec
from ..geometry import Room
from ..plan import FloorSelection
from .analysis import analyze

#: 识别结果的配色（ACI）：面积吻合=绿，可疑=黄，失败=红
COLOR_OK = 3
COLOR_SUSPECT = 2
COLOR_FAIL = 1


def rooms_pipeline(
    ctrl: Any,
    *,
    region: Sequence[float] | None = None,
    resolution: float = 50.0,
    wall_dilate: float = 60.0,
    draw: bool = False,
    layer: str = "AI-房间识别",
    plan_index: int | None = None,
    min_area: float = 1.5,
    max_area: float = 400.0,
) -> dict[str, Any]:
    plan = analyze(
        ctrl,
        region=region,
        plan_index=plan_index,
        resolution=resolution,
        wall_dilate=wall_dilate,
        min_area=min_area,
        max_area=max_area,
    )
    rooms = plan.rooms
    if draw:
        plan.draw(ctrl, room_ops(rooms, layer=layer))

    named = plan.metadata["rooms_named_by_area"] + plan.metadata["rooms_named_by_text"]
    errors = [abs(r.area - r.declared_area) / r.declared_area for r in rooms if r.declared_area]
    return {
        **plan.summary(),
        "plan_index": plan_index,
        "regions_found": len(rooms),
        "regions_named": named,
        "naming_rate": round(named / len(rooms), 3) if rooms else 0.0,
        "labels_available_whole_drawing": plan.metadata["harvest"]["room_labels"],
        "mean_area_error": round(sum(errors) / len(errors), 4) if errors else None,
        "total_area": round(sum(r.area for r in rooms), 2),
        "drawn": len(rooms) if draw else 0,
        "layer": layer if draw and rooms else None,
        "rooms": [r.to_dict() for r in rooms],
    }


def room_ops(rooms: list[Room], *, layer: str) -> list[AnyOp]:
    ops: list[AnyOp] = []
    for room in rooms:
        color = COLOR_OK if room.area_matches and not room.warnings else COLOR_SUSPECT
        if room.area_matches is False:
            color = COLOR_FAIL
        for ring in (room.polygon, *room.holes):
            ops.append(PolylineOp(points=[list(pt) for pt in ring], closed=True, layer=layer, color=color))
        ops.append(
            TextOp(
                position=list(room.anchor),
                text=f"{room.name} {room.area:.1f}㎡",
                height=min(600.0, max(200.0, room.area * 12)),
                layer=layer,
                color=color,
            )
        )
    return ops


class ExtractRoomsInput(FloorSelection):
    draw: bool = Field(default=False, description="显式启用才把识别结果画回图纸（彩色边界+名称面积标注）")
    layer: str = Field(default="AI-房间识别", description="回绘所用的图层")


async def _extract(service: CadService, params: ExtractRoomsInput) -> dict[str, Any]:
    return await service._on_document(
        lambda: rooms_pipeline(service.controller, **params.model_dump()),
        label="识别房间",
        timeout=service.config.cad.call_timeout * 8,
        side_effects=params.draw,
    )


def extraction_tool() -> ToolSpec:
    return ToolSpec(
        name="extract_rooms",
        model=ExtractRoomsInput,
        handler=_extract,
        required_modules=("tianzheng",),
        read_only_args={"draw": False},
        description=(
            "从天正墙体、洞口和房间标签提取房间外环、内环与面积。需要宿主能读取天正对象，"
            "坐标按毫米处理。先预览 plans_detected 和 plan_bounds，再按 plan_index 选择平面。"
            "仅 draw=true 回绘，采集不完整时拒绝回绘。"
        ),
    )
