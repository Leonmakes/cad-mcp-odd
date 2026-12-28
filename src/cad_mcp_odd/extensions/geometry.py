"""房间轮廓和二维几何运算。坐标使用毫米，面积使用平方米，不依赖 CAD 和科学计算库。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field

#: 面积核对容差：算出来的面积与声明面积相差超过这个比例就判定为可疑
AREA_TOLERANCE = 0.25


@dataclass(frozen=True)
class Box:
    """轴对齐矩形，单位与图纸一致。"""

    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def width(self) -> float:
        return abs(self.x2 - self.x1)

    @property
    def height(self) -> float:
        return abs(self.y2 - self.y1)

    @property
    def center(self) -> tuple[float, float]:
        return ((self.x1 + self.x2) / 2, (self.y1 + self.y2) / 2)

    def overlaps(self, other: Box) -> bool:
        return not (self.x2 < other.x1 or self.x1 > other.x2 or self.y2 < other.y1 or self.y1 > other.y2)

    def contains(self, point: tuple[float, float]) -> bool:
        return self.x1 <= point[0] <= self.x2 and self.y1 <= point[1] <= self.y2

    def normalised(self) -> Box:
        return Box(min(self.x1, self.x2), min(self.y1, self.y2), max(self.x1, self.x2), max(self.y1, self.y2))


@dataclass
class Room:
    """提取结果。"""

    name: str
    polygon: list[tuple[float, float]]
    area: float  # 平方米，由栅格实测
    declared_area: float | None = None
    anchor: tuple[float, float] = (0.0, 0.0)
    handle: str = ""
    cell_count: int = 0
    touched_border: bool = False  # 淹到了计算范围边界 ⇒ 很可能漏水
    warnings: list[str] = field(default_factory=list)
    holes: list[list[tuple[float, float]]] = field(default_factory=list)

    def contains(self, point: tuple[float, float]) -> bool:
        """严格内点。墙边界与所有内环均不可用。"""
        return (
            point_in_polygon(point, self.polygon)
            and not any(point_in_polygon(point, ring) for ring in self.holes)
            and self.clearance(point) > 1e-7
        )

    def clearance(self, point: tuple[float, float]) -> float:
        """到外墙及所有内部障碍边界的最短距离。"""
        return min(distance_to_boundary(point, ring) for ring in (self.polygon, *self.holes))

    @property
    def area_matches(self) -> bool | None:
        """缺少可比的声明面积时，明确区分未知与核验通过。"""
        if not self.declared_area or self.declared_area <= 0 or not math.isfinite(self.declared_area):
            return None
        return abs(self.area - self.declared_area) / self.declared_area <= AREA_TOLERANCE

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "area": round(self.area, 2),
            "declared_area": self.declared_area,
            "area_matches": self.area_matches,
            "anchor": [round(v, 1) for v in self.anchor],
            "handle": self.handle,
            "vertex_count": len(self.polygon),
            "polygon": [[round(x, 1), round(y, 1)] for x, y in self.polygon],
            "holes": [[[round(x, 1), round(y, 1)] for x, y in ring] for ring in self.holes],
            "warnings": self.warnings,
        }


def point_in_polygon(pt: tuple[float, float], poly: Sequence[tuple[float, float]]) -> bool:
    """射线法判断点是否在多边形内。用于把文字标注归属到房间。"""
    if len(poly) < 3:
        return False
    x, y = pt
    inside = False
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        if (y1 > y) != (y2 > y):
            t = (y - y1) / (y2 - y1) if y2 != y1 else 0.0
            if x < x1 + t * (x2 - x1):
                inside = not inside
    return inside


def distance_to_boundary(pt: tuple[float, float], poly: Sequence[tuple[float, float]]) -> float:
    """点到多边形边界的最短距离。用于保证探测器离墙足够远。"""
    if len(poly) < 2:
        return 0.0
    px, py = pt
    best = float("inf")
    n = len(poly)
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        dx, dy = x2 - x1, y2 - y1
        seg2 = dx * dx + dy * dy
        if seg2 == 0:
            d = math.hypot(px - x1, py - y1)
        else:
            t = max(0.0, min(1.0, ((px - x1) * dx + (py - y1) * dy) / seg2))
            d = math.hypot(px - (x1 + t * dx), py - (y1 + t * dy))
        best = min(best, d)
    return best


def polygon_centroid(poly: Sequence[tuple[float, float]]) -> tuple[float, float]:
    """多边形形心。退化时退回顶点平均值。"""
    n = len(poly)
    if n == 0:
        return (0.0, 0.0)
    if n < 3:
        return (sum(p[0] for p in poly) / n, sum(p[1] for p in poly) / n)
    cx = cy = a2 = 0.0
    for i in range(n):
        x1, y1 = poly[i]
        x2, y2 = poly[(i + 1) % n]
        cross = x1 * y2 - x2 * y1
        a2 += cross
        cx += (x1 + x2) * cross
        cy += (y1 + y2) * cross
    if abs(a2) < 1e-9:
        return (sum(p[0] for p in poly) / n, sum(p[1] for p in poly) / n)
    return (cx / (3 * a2), cy / (3 * a2))


def polygon_bbox(poly: Sequence[tuple[float, float]]) -> Box:
    xs = [p[0] for p in poly]
    ys = [p[1] for p in poly]
    return Box(min(xs), min(ys), max(xs), max(ys))


def polygon_area(points: Sequence[tuple[float, float]]) -> float:
    """鞋带公式，返回绝对面积（图形单位平方）。"""
    n = len(points)
    if n < 3:
        return 0.0
    # 先移至局部坐标，避免总图大坐标相乘后相消丢失小房间的面积。
    ox, oy = points[0]
    return (
        abs(
            math.fsum(
                (points[i][0] - ox) * (points[i + 1][1] - oy) - (points[i + 1][0] - ox) * (points[i][1] - oy)
                for i in range(1, n - 1)
            )
        )
        / 2.0
    )
