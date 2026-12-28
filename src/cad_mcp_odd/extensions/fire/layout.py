"""从同一次房间采集生成多类候选点。显式要求时才在专用图层回绘。"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ...errors import CadError, ErrorCode
from ...ops import CircleOp
from ..plan import FloorPlan, RoomProvider
from .engine import CandidateBudget, RuleSet, classify, place_devices
from .outlines import MM_PER_UNIT, Unit

#: 候选点位必须与正式设计图层隔离，不能让圆圈草图看起来像已审核成果。
LAYER_PREFIX = "AI-消防-候选-"
CUSTOM_LAYER_PREFIX = "AI-Fire-Candidate-"


def build_review_metadata(
    devices: Sequence[str], results: dict[str, Any], *, layer_prefix: str = LAYER_PREFIX
) -> dict[str, Any]:
    """声明二维候选布点已检查什么、仍缺什么。

    当前流水线没有可靠采集结构梁、吊顶标高、风口或防火分区，因而无论
    二维覆盖结果如何都只能返回 review_required，不能声称合规。
    """
    missing = [
        "结构梁位置、梁高与梁底标高",
        "吊顶形式、吊顶高度及设备实际安装标高",
        "实际点位调整后的最大间距、最远墙距与连续区域覆盖",
    ]
    if any(device in {"smoke", "heat", "emergency_light"} for device in devices):
        missing.append("送风口、回风口及其他影响设备布置的机电构件")
    if "speaker" in devices:
        missing.append("防火分区边界及分区内的声场条件")
    if "exit_sign" in devices:
        missing.append("疏散路径、出口方向及袋形走道判定")

    return {
        "status": "review_required",
        "result_type": "candidate_layout",
        "verified_constraints": [
            "二维房间边界与几何分类",
            "候选点位于二维房间范围内",
            "到所识别墙边的距离与保护半径抽样",
        ],
        "missing_constraints": missing,
        "assumptions": [
            "房间用途未知时仅按二维面积和长宽比分类",
            "规则仅供候选点位计算，适用地区和工程条件需单独复核",
        ],
        "coverage_2d": bool(devices)
        and all(bool(results.get(device, {}).get("coverage_2d", False)) for device in devices),
        "compliance_verified": False,
        "candidate_layer_prefix": layer_prefix,
    }


def fire_pipeline(
    ctrl: Any,
    devices: Sequence[str],
    *,
    provider: RoomProvider | None = None,
    plan: FloorPlan | None = None,
    units: Unit = "mm",
    skip_small: bool | None = None,
    region: Sequence[float] | None = None,
    plan_index: int | None = None,
    resolution: float = 50.0,
    wall_dilate: float = 60.0,
    draw: bool = False,
    rules_path: str | None = None,
    min_area: float = 1.5,
    max_area: float = 400.0,
) -> dict[str, Any]:
    if not devices or len(set(devices)) != len(devices):
        raise CadError(ErrorCode.INVALID_ARGS, "设备种类不能为空或重复")
    ruleset = RuleSet.load(rules_path)
    unknown = [d for d in devices if d not in ruleset.devices]
    if unknown:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            f"未知设备类型: {', '.join(unknown)}",
            hint=f"可选: {', '.join(sorted(ruleset.devices))}",
        )

    if plan is None:
        if provider is None or units != "mm":
            raise CadError(ErrorCode.INVALID_ARGS, "请传入房间轮廓和对应单位，或选择按毫米采集的房间来源")
        plan = provider(
            ctrl,
            region=region,
            plan_index=plan_index,
            resolution=resolution,
            wall_dilate=wall_dilate,
            min_area=min_area,
            max_area=max_area,
        )
    rooms = plan.rooms
    if not rooms:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            "没有识别出任何房间",
            hint="请检查房间轮廓或平面采集范围。",
            details=plan.summary(),
        )

    kinds: dict[str, int] = {}
    for room in rooms:
        k = classify(room, ruleset.classification).kind
        kinds[k] = kinds.get(k, 0) + 1

    budget = CandidateBudget()
    factor = MM_PER_UNIT[units]
    if skip_small is None:
        skip_small = rules_path is None
    results = {
        key: place_devices(
            rooms, key, ruleset=ruleset, budget=budget, skip_small=skip_small, mm_per_unit=factor
        )
        for key in devices
    }
    layer_prefix = CUSTOM_LAYER_PREFIX if rules_path else LAYER_PREFIX
    ops: list[CircleOp] = []
    if draw:
        for key, result in results.items():
            rule = ruleset.devices[key]
            ops.extend(
                CircleOp(
                    center=[pt["x"], pt["y"]],
                    radius=rule.symbol_radius / factor,
                    layer=layer_prefix + rule.label,
                    color=rule.color,
                )
                for pt in result["points"]
            )
            result["drawn"] = len(result["points"])
        plan.draw(ctrl, ops)

    review = build_review_metadata(devices, results, layer_prefix=layer_prefix)
    if plan.metadata.get("harvest", {}).get("approximate_walls"):
        review["missing_constraints"].append("部分墙体按包围盒近似，请结合实际轮廓复核")
    if not plan.scan_complete:
        review["coverage_2d"] = False
        for result in results.values():
            result["coverage_2d"] = False
        review["verified_constraints"] = []
        review["missing_constraints"].append("采集存在缺口，无法确认全部二维房间边界")
    return {
        **review,
        **plan.summary(),
        "plan_index": plan_index,
        "rooms_found": len(rooms),
        "units": units,
        "area_units": "m2",
        "total_area": round(sum(room.area for room in rooms), 2),
        "rule_length_units": "mm",
        "rules_origin": "custom" if rules_path else "bundled_cn_example",
        "skip_small": skip_small,
        "room_kinds": kinds,
        "devices": results,
        "drawn_total": len(ops),
        "disclaimer": (
            "本结果仅为二维候选布点。当前未校核结构梁、"
            "吊顶、风口和防火分区；规则数值与候选点位均需持证工程师按现行规范核校。"
        ),
    }
