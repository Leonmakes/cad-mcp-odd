"""二维三视图和 STEP 共用的矩形板通孔模型。"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass


@dataclass(frozen=True)
class HoleSpec:
    x: float
    y: float
    diameter: float


def plate_volume(length: float, width: float, thickness: float, holes: Sequence[HoleSpec]) -> float:
    """校验独立圆通孔，返回理想材料体积（mm³）。相接孔或开边槽需用其他特征表达。"""
    if not all(math.isfinite(d) and d > 0 for d in (length, width, thickness)):
        raise ValueError("构件长、宽、厚必须是有限正数")
    removed = []
    for index, hole in enumerate(holes):
        radius = hole.diameter / 2
        if not math.isfinite(radius) or radius <= 0:
            raise ValueError("孔径必须是有限正数")
        if not (radius < hole.x < length - radius and radius < hole.y < width - radius):
            raise ValueError(f"孔位必须完全落在构件范围内，第 {index + 1} 孔与板边相切或越界")
        for j, other in enumerate(holes[:index]):
            if math.hypot(hole.x - other.x, hole.y - other.y) <= radius + other.diameter / 2:
                raise ValueError(f"第 {j + 1} 和第 {index + 1} 孔相交或相切，不能作为两个独立通孔")
        removed.append(math.pi * radius * radius)
    volume = (length * width - math.fsum(removed)) * thickness
    if not math.isfinite(volume) or volume <= 0:
        raise ValueError("构件体积超出可表示范围")
    return volume
