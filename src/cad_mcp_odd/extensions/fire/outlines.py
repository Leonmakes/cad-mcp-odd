"""Validate explicit room geometry without loading a CAD host or a geometry backend."""

from __future__ import annotations

import math
from collections.abc import Sequence
from itertools import combinations
from typing import Annotated, Literal

from pydantic import Field

from ...inputs import _Input
from ..geometry import Room, point_in_polygon, polygon_area
from ..plan import FloorPlan

Unit = Literal["mm", "m", "in", "ft"]
MM_PER_UNIT = {"mm": 1.0, "m": 1000.0, "in": 25.4, "ft": 304.8}
XY = tuple[float, float]
Ring = list[XY]
InputPoint = Annotated[list[float], Field(min_length=2, max_length=2)]
InputRing = Annotated[list[InputPoint], Field(min_length=3, max_length=2049)]


def _cross(a: XY, b: XY, c: XY) -> float:
    return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0])


def _ring(raw: list[list[float]], factor: float) -> Ring:
    points = [(x * factor, y * factor) for x, y in raw]
    if points[0] == points[-1]:
        points.pop()
    if any(not math.isfinite(v) or abs(v) > 1e12 for p in points for v in p):
        raise ValueError("房间坐标超出可计算范围，请检查单位和原点")
    if len(set(points)) != len(points) or polygon_area(points) <= 1e-7:
        raise ValueError("轮廓存在重复点或零面积")
    for i, b in enumerate(points):
        a, c = points[i - 1], points[(i + 1) % len(points)]
        if _cross(a, b, c) == 0 and (b[0] - a[0]) * (c[0] - b[0]) + (b[1] - a[1]) * (c[1] - b[1]) < 0:
            raise ValueError("相邻边不能折返重叠")
    return points


def _validate_rings(outer: Ring, holes: list[Ring]) -> None:
    # 先在 X 轴剔除无关线段，保留同一环内相邻边的正常端点。
    edges = []
    for group, ring in enumerate([outer, *holes]):
        for i, b in enumerate(ring):
            a = ring[i - 1]
            edges.append((min(a[0], b[0]), max(a[0], b[0]), group, a, b))
    edges.sort()
    active: list[tuple[float, int, XY, XY]] = []
    for lo, hi, group, a, b in edges:
        active = [e for e in active if e[0] >= lo]
        for _, other, c, d in active:
            if group == other and (a in (c, d) or b in (c, d)):
                continue
            if max(a[1], b[1]) < min(c[1], d[1]) or max(c[1], d[1]) < min(a[1], b[1]):
                continue
            if _cross(a, b, c) * _cross(a, b, d) <= 0 and _cross(c, d, a) * _cross(c, d, b) <= 0:
                raise ValueError("轮廓不得自交，外环和孔洞之间也不得相交或相切")
        active.append((hi, group, a, b))
    if any(not point_in_polygon(h[0], outer) for h in holes):
        raise ValueError("孔洞必须在房间外环内部")
    for h1, h2 in combinations(holes, 2):
        if point_in_polygon(h1[0], h2) or point_in_polygon(h2[0], h1):
            raise ValueError("孔洞不能互相嵌套")


class RoomOutline(_Input):
    name: str = Field(default="", max_length=256)
    polygon: InputRing = Field(description="二维外环 [[x,y], ...]，首尾可重复一次")
    holes: list[InputRing] = Field(default_factory=list, max_length=128, description="不允许落点的封闭内环")

    def to_room(self, factor: float, index: int) -> Room:
        if sum(len(ring) for ring in (self.polygon, *self.holes)) > 4096:
            raise ValueError("单个房间最多 4096 个轮廓点，请简化边界")
        polygon = _ring(self.polygon, factor)
        holes = [_ring(h, factor) for h in self.holes]
        _validate_rings(polygon, holes)
        area = (polygon_area(polygon) - math.fsum(polygon_area(h) for h in holes)) / 1e6
        if not math.isfinite(area) or area <= 0:
            raise ValueError("房间有效面积必须为正")
        return Room(name=self.name or f"Room {index}", polygon=polygon, holes=holes, area=area)


class ExtractedRoom(RoomOutline):
    """完整的毫米房间记录。仅使用轮廓和名称，重新计算面积与内孔。"""

    area: float
    area_matches: bool | None
    declared_area: float | None
    anchor: InputPoint
    handle: str
    vertex_count: int
    warnings: list[str]


def explicit_plan(rooms: Sequence[RoomOutline], units: Unit) -> FloorPlan:
    factor = MM_PER_UNIT[units]
    result = []
    for index, outline in enumerate(rooms, 1):
        try:
            if isinstance(outline, ExtractedRoom) and units != "mm":
                raise ValueError("完整房间记录只能按毫米读取。已换算单位时请只传 name、polygon 与 holes")
            result.append(outline.to_room(factor, index))
        except ValueError as exc:
            raise ValueError(f"rooms[{index - 1}] {exc}") from exc
    return FloorPlan(result, source="rooms")
