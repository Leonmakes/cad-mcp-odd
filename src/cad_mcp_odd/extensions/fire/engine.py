"""在二维房间和障碍边界内生成候选点。规则、用途和三维条件须由工程师复核。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from ...colors import resolve_color
from ...json_file import load_json_object
from ..geometry import (
    Box,
    Room,
    polygon_bbox,
)

RULES_PATH = Path(__file__).with_name("fire_rules.json")


# ==========================================================================
# 规则
# ==========================================================================
def _fields(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("规则、设备及分类配置应为 JSON 对象")
    return {k: v for k, v in raw.items() if not k.startswith("_")}


class _Rule(BaseModel):
    model_config = ConfigDict(
        extra="forbid", strict=True, allow_inf_nan=False, frozen=True, str_strip_whitespace=True
    )


class DeviceRule(_Rule):
    """设备参数。带下划线前缀的注释只在加载文件时忽略。"""

    key: str = Field(min_length=1)
    label: str = Field(min_length=1)
    cn_name: str = ""
    source: str = ""
    protect_area: float = Field(default=0, ge=0)
    protect_radius: float = Field(default=0, ge=0)
    correction_k: float = Field(default=1.0, gt=0)
    max_spacing: float = Field(default=0, ge=0)
    min_wall_distance: float = Field(default=500.0, ge=0)
    max_wall_distance: float = Field(default=0, ge=0)
    min_air_outlet_distance: float = Field(default=0, ge=0)
    corridor_spacing: float = Field(default=0, ge=0)
    corridor_end_ratio: float = Field(default=0.5, gt=0)
    corridor_end_max: float = Field(default=0, ge=0)
    only_corridors: bool = False
    only_public_areas: bool = False
    symbol_radius: float = Field(default=150.0, gt=0)
    color: int | str = "red"
    block_name: str | None = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def valid_settings(self) -> DeviceRule:
        if resolve_color(self.color) is None:
            raise ValueError("需要有效的颜色名或 0–256 之间的 ACI 索引")
        if any(ord(c) < 32 or c in '<>/\\":;?*|=,' for c in self.label):
            raise ValueError("设备标签不能包含图层名不支持的字符")
        if self.max_wall_distance and self.max_wall_distance < self.min_wall_distance:
            raise ValueError("max_wall_distance 不能小于 min_wall_distance")
        return self

    @classmethod
    def from_dict(cls, key: str, data: dict[str, Any]) -> DeviceRule:
        values = _fields(data)
        if "key" in values or key != key.strip():
            raise ValueError(f"设备标识应由外层键唯一指定 {key!r}")
        rule = cls(key=key, **values)
        if rule.protect_radius <= 0:
            raise ValueError(f"{key} 需要给出正数 protect_radius")
        return rule


class Classification(_Rule):
    corridor_aspect_ratio: float = Field(default=3.0, ge=1)
    corridor_max_width: float = Field(default=3600.0, gt=0)
    small_room_area: float = Field(default=6.0, ge=0)
    hall_area: float = Field(default=100.0, gt=0)

    @model_validator(mode="after")
    def area_range(self) -> Classification:
        if self.small_room_area >= self.hall_area:
            raise ValueError("small_room_area 必须小于 hall_area")
        return self


@dataclass
class RuleSet:
    devices: dict[str, DeviceRule]
    classification: Classification

    @classmethod
    def load(cls, path: str | Path | None = None) -> RuleSet:
        raw = _fields(load_json_object(Path(path or RULES_PATH)))
        unknown = raw.keys() - {"devices", "classification"}
        if unknown:
            raise ValueError(f"规则文件存在未知字段 {sorted(unknown)}")
        devices = {k: DeviceRule.from_dict(k, v) for k, v in _fields(raw.get("devices")).items()}
        if not devices:
            raise ValueError("至少需要一种设备")
        return cls(devices, Classification(**_fields(raw.get("classification", {}))))


# ==========================================================================
# 房间几何分类
# ==========================================================================
@dataclass
class RoomShape:
    """房间的几何画像 —— 布点逻辑的真正依据。"""

    area: float
    bbox: Box
    long_axis: float
    short_axis: float
    kind: str  # corridor / small / room / hall
    horizontal: bool = True  # 走道是横向还是纵向

    @property
    def aspect(self) -> float:
        return self.long_axis / self.short_axis if self.short_axis > 0 else 1.0


def classify(room: Room, rules: Classification) -> RoomShape:
    """按几何形状分类，完全不看房间名。"""
    bbox = polygon_bbox(room.polygon)
    w, h = bbox.width, bbox.height
    long_axis, short_axis = max(w, h), min(w, h)
    aspect = long_axis / short_axis if short_axis > 0 else 1.0

    if aspect >= rules.corridor_aspect_ratio and short_axis <= rules.corridor_max_width:
        kind = "corridor"
    elif room.area >= rules.hall_area:
        kind = "hall"
    elif room.area <= rules.small_room_area:
        kind = "small"
    else:
        kind = "room"

    return RoomShape(
        area=room.area,
        bbox=bbox,
        long_axis=long_axis,
        short_axis=short_axis,
        kind=kind,
        horizontal=w >= h,
    )


# ==========================================================================
# 布点结果
# ==========================================================================
@dataclass
class DevicePoint:
    device: str
    label: str
    x: float
    y: float
    room_index: int
    room_name: str = ""
    room_kind: str = ""
    wall_clearance: float = 0.0
    note: str = ""

    def to_dict(self, mm_per_unit: float = 1.0) -> dict[str, Any]:
        return {
            "device": self.device,
            "label": self.label,
            "x": self.x / mm_per_unit,
            "y": self.y / mm_per_unit,
            "room_index": self.room_index,
            "room_name": self.room_name,
            "room_kind": self.room_kind,
            "wall_clearance": self.wall_clearance / mm_per_unit,
            "note": self.note,
        }


@dataclass
class RoomPlan:
    room_index: int
    room_name: str
    kind: str
    area: float
    points: list[DevicePoint] = field(default_factory=list)
    required_count: int = 0
    max_gap: float = 0.0  # 房间内任一点到最近设备的最大距离
    covered: bool = False
    samples: int = 0
    warnings: list[str] = field(default_factory=list)


# ==========================================================================
# 排布算法
# ==========================================================================
# 对一次调用限制的是尝试落点的总次数，含落在障碍上、无法放置的网格。
MAX_CANDIDATES = 20_000


@dataclass
class CandidateBudget:
    remaining: int = MAX_CANDIDATES

    def reserve(self, count: int) -> None:
        if count > self.remaining:
            raise ValueError(f"候选点数量超过 {MAX_CANDIDATES}，请核对单位和间距或缩小 region")
        self.remaining -= count


def _intervals(total: float, unit: float) -> int:
    if unit <= 0 or not math.isfinite(unit) or total > unit * MAX_CANDIDATES:
        raise ValueError("候选点数量异常，请核对规则数值和图纸单位")
    return max(1, math.ceil(total / unit))


def required_count(area: float, rule: DeviceRule) -> int:
    """按规则中的有效保护面积折算数量，向上取整。"""
    if rule.protect_area <= 0:
        return 1
    return _intervals(area, rule.protect_area * rule.correction_k)


def _snap_inside(
    pt: tuple[float, float],
    room: Room,
    min_dist: float,
    *,
    step: float,
    rings: int = 6,
) -> tuple[float, float] | None:
    """把理想位置挪到合法位置：必须在房间内，且离墙不小于 min_dist。

    真实房间是不规则的，理论网格点常落在墙里或凹角外，直接放弃会漏点，
    所以在附近螺旋搜索一个合法位置。
    """
    if room.contains(pt) and room.clearance(pt) >= min_dist:
        return pt

    best: tuple[float, float] | None = None
    best_clear = -1.0
    for ring in range(1, rings + 1):
        radius = step * ring
        for k in range(8 * ring):
            angle = 2 * math.pi * k / (8 * ring)
            cand = (pt[0] + radius * math.cos(angle), pt[1] + radius * math.sin(angle))
            if not room.contains(cand):
                continue
            clear = room.clearance(cand)
            if clear >= min_dist:
                return cand
            if clear > best_clear:
                best_clear, best = clear, cand
    # 实在放不下（窄房间），退回最靠中间的位置，由 warning 提示
    return best


def layout_room(
    room: Room, shape: RoomShape, rule: DeviceRule, index: int, *, budget: CandidateBudget | None = None
) -> RoomPlan:
    """普通房间：按数量折算后做网格排布。"""
    plan = RoomPlan(room_index=index, room_name=room.name, kind=shape.kind, area=room.area)

    if rule.max_spacing > 0:
        # 喷淋这类按最大间距布置——间距是硬约束，不能靠面积折算
        cols = _intervals(shape.bbox.width, rule.max_spacing)
        rows = _intervals(shape.bbox.height, rule.max_spacing)
    else:
        n = required_count(room.area, rule)
        plan.required_count = n
        ratio = shape.bbox.width / shape.bbox.height if shape.bbox.height > 0 else 1.0
        cols = max(1, round(math.sqrt(n * ratio)))
        rows = max(1, math.ceil(n / cols))
    (budget or CandidateBudget()).reserve(rows * cols)
    plan.required_count = plan.required_count or rows * cols

    bbox = shape.bbox
    step = min(bbox.width / cols, bbox.height / rows) / 3 or 100.0
    for r in range(rows):
        for c in range(cols):
            ideal = (
                bbox.x1 + bbox.width * (c + 0.5) / cols,
                bbox.y1 + bbox.height * (r + 0.5) / rows,
            )
            pos = _snap_inside(ideal, room, rule.min_wall_distance, step=step)
            if pos is None:
                continue
            clearance = room.clearance(pos)
            note = "" if clearance >= rule.min_wall_distance else "离墙不足，需人工调整"
            plan.points.append(
                DevicePoint(
                    device=rule.key,
                    label=rule.label,
                    x=pos[0],
                    y=pos[1],
                    room_index=index,
                    room_name=room.name,
                    room_kind=shape.kind,
                    wall_clearance=clearance,
                    note=note,
                )
            )
    return plan


def layout_corridor(
    room: Room, shape: RoomShape, rule: DeviceRule, index: int, *, budget: CandidateBudget | None = None
) -> RoomPlan:
    """走道：沿中心线等距布置，端部距离不超过间距的一半。"""
    plan = RoomPlan(room_index=index, room_name=room.name, kind=shape.kind, area=room.area)

    spacing = rule.corridor_spacing or rule.protect_radius * 2 or 10000.0
    length = shape.long_axis
    n = _intervals(length, spacing)
    plan.required_count = n

    # 端部约束：有的规范给绝对值（如广播 12.5m），有的给比例（间距一半）
    end_limit = rule.corridor_end_max or spacing * rule.corridor_end_ratio
    if length / (2 * n) > end_limit:
        n = max(n, _intervals(length, 2 * end_limit))
        plan.required_count = n

    (budget or CandidateBudget()).reserve(n)
    bbox = shape.bbox
    step = min(bbox.width, bbox.height) / 4 or 100.0
    for i in range(n):
        t = (i + 0.5) / n
        if shape.horizontal:
            ideal = (bbox.x1 + bbox.width * t, (bbox.y1 + bbox.y2) / 2)
        else:
            ideal = ((bbox.x1 + bbox.x2) / 2, bbox.y1 + bbox.height * t)
        pos = _snap_inside(ideal, room, rule.min_wall_distance, step=step)
        if pos is None:
            continue
        clearance = room.clearance(pos)
        plan.points.append(
            DevicePoint(
                device=rule.key,
                label=rule.label,
                x=pos[0],
                y=pos[1],
                room_index=index,
                room_name=room.name,
                room_kind=shape.kind,
                wall_clearance=clearance,
                note="" if clearance >= rule.min_wall_distance else "离墙不足，需人工调整",
            )
        )
    return plan


def _coverage(
    room: Room,
    points: Sequence[DevicePoint],
    radius: float,
    samples: int = 12,
) -> tuple[float, bool, int]:
    """仅核对有效的内部抽样点，绝不以零次采样声明覆盖。"""
    if (
        not points
        or samples <= 0
        or radius <= 0
        or not math.isfinite(radius)
        or not all(room.contains((p.x, p.y)) for p in points)
    ):
        return 0.0, False, 0
    bbox = polygon_bbox(room.polygon)
    max_gap = 0.0
    count = 0
    for i in range(samples):
        for j in range(samples):
            pt = (
                bbox.x1 + bbox.width * (i + 0.5) / samples,
                bbox.y1 + bbox.height * (j + 0.5) / samples,
            )
            if not room.contains(pt):
                continue
            count += 1
            gap = min(math.hypot(pt[0] - p.x, pt[1] - p.y) for p in points)
            max_gap = max(max_gap, gap)
    return max_gap, count > 0 and max_gap <= radius, count


def check_coverage(
    room: Room,
    points: Sequence[DevicePoint],
    radius: float,
    *,
    samples: int = 12,
) -> tuple[float, bool]:
    gap, ok, _ = _coverage(room, points, radius, samples)
    return gap, ok


# ==========================================================================
# 主入口
# ==========================================================================
def place_devices(
    rooms: Sequence[Room],
    device: str,
    *,
    ruleset: RuleSet | None = None,
    skip_small: bool = True,
    mm_per_unit: float = 1.0,
    budget: CandidateBudget | None = None,
) -> dict[str, Any]:
    """给一批房间布置某类消防设备。"""
    rs = ruleset or RuleSet.load()
    if device not in rs.devices:
        raise ValueError(f"未知设备类型 {device}；可选: {', '.join(sorted(rs.devices))}")
    rule = rs.devices[device]

    budget = budget or CandidateBudget()
    plans: list[RoomPlan] = []
    for i, room in enumerate(rooms):
        if len(room.polygon) < 3:
            continue
        shape = classify(room, rs.classification)

        if rule.only_corridors and shape.kind != "corridor":
            continue
        if rule.only_public_areas and shape.kind not in ("corridor", "hall"):
            continue
        if skip_small and shape.kind == "small" and rule.key in ("smoke", "heat"):
            # 管井、壁橱这类小空间通常不设探测器
            continue

        plan = (
            layout_corridor(room, shape, rule, i, budget=budget)
            if shape.kind == "corridor"
            else layout_room(room, shape, rule, i, budget=budget)
        )
        # 搜索可能把多个网格点挪到同一点。不要把重复圆计成多台设备。
        unique = {(round(p.x, 1), round(p.y, 1)): p for p in plan.points}
        plan.points = list(unique.values())
        if len(plan.points) < plan.required_count:
            plan.warnings.append(f"候选点数 {len(plan.points)}，少于计划数 {plan.required_count}")
        plan.max_gap, plan.covered, plan.samples = _coverage(room, plan.points, rule.protect_radius)
        if not plan.samples:
            plan.warnings.append("缺少有效候选点、半径或房间内部样本，无法判断覆盖")
        elif not plan.covered:
            plan.warnings.append(
                f"抽样点最远距离 {plan.max_gap:.0f} mm，超过保护半径 {rule.protect_radius:.0f} mm"
            )
        if any(p.note for p in plan.points):
            plan.warnings.append("有设备离墙距离不足，需人工调整")
        plans.append(plan)

    points = [p for plan in plans for p in plan.points]
    problem = [p for p in plans if p.warnings]
    return {
        "result_type": "candidate_layout",
        "device": device,
        "label": rule.label,
        "cn_name": rule.cn_name,
        "source": rule.source,
        "unverified_rule_fields": {
            name: value
            for name in ("min_air_outlet_distance", "max_wall_distance", "block_name")
            if (value := getattr(rule, name))
        },
        "rooms_processed": len(plans),
        "points_placed": len(points),
        "rooms_with_warnings": len(problem),
        # 这里只验证二维房间多边形内的抽样覆盖，不包含梁、吊顶、风口、
        # 防火分区等工程约束，因此不能命名成笼统的 coverage_ok。
        # 没有适用房间/候选点时保持保守，不利用 all([]) 的真空真值误报成功。
        "coverage_2d": bool(plans) and all(p.covered for p in plans),
        "coverage_scope": "2d_room_geometry_only",
        "coverage_samples": sum(plan.samples for plan in plans),
        "compliance_verified": False,
        "by_kind": _count_by_kind(plans),
        "points": [p.to_dict(mm_per_unit) for p in points],
        "warnings": [
            {"room_index": p.room_index, "room": p.room_name, "issues": p.warnings} for p in problem
        ],
        "disclaimer": (
            "本结果是按选定规则生成的二维候选点位，"
            "未校核结构梁、吊顶、风口和防火分区；规则数值与候选点位"
            "均需持证工程师按现行规范核校后方可使用。"
        ),
    }


def _count_by_kind(plans: Sequence[RoomPlan]) -> dict[str, int]:
    out: dict[str, int] = {}
    for plan in plans:
        out[plan.kind] = out.get(plan.kind, 0) + len(plan.points)
    return out
