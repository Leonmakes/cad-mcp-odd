"""按墙体包围盒和洞口生成栅格，提取封闭区域并保留内环。

天正房间标签的锚点可能无效。先独立识别房间，再利用可定位文字和面积辅助匹配。
轮廓精度受栅格、墙体膨胀和包围盒近似影响。"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

import numpy as np

from ..geometry import AREA_TOLERANCE, Box, Room, polygon_area, polygon_bbox

logger = logging.getLogger(__name__)

#: 默认栅格分辨率（图形单位，天正图纸一般是毫米）
DEFAULT_RESOLUTION = 50.0
#: 墙体额外膨胀量，用于弥合细小缝隙（毫米）
DEFAULT_WALL_DILATE = 60.0


@dataclass
class WallBox:
    """一段墙。轴对齐直墙的 bbox 就是墙本身；斜墙/弧墙用 bbox 会偏大，标记出来。"""

    box: Box
    total_width: float = 0.0
    is_arc: bool = False
    usage: str = ""
    layer: str = ""

    @property
    def axis_aligned(self) -> bool:
        """最短边≈墙厚 ⇒ 轴对齐直墙，bbox 精确等于墙体。"""
        if self.is_arc or self.total_width <= 0:
            return False
        short = min(self.box.width, self.box.height)
        return abs(short - self.total_width) <= max(2.0, self.total_width * 0.2)


@dataclass
class RoomSeed:
    """一个天正房间对象的记录。

    注意 anchor 常常是不可靠的：实测 TDbSpace.GetBoundingBox() 对多数房间返回
    (0,0)-(0,0)，而这个类又没有任何位置属性。所以真正可信的是 declared_area
    （TDbSpace.UseArea）和 perimeter——识别流程靠面积/周长把房间记录匹配到
    几何区域上，而不是靠坐标。
    """

    name: str
    anchor: tuple[float, float] | None = None
    declared_area: float | None = None  # 平方米，来自 UseArea
    perimeter: float | None = None  # 图形单位
    handle: str = ""

    @property
    def anchor_usable(self) -> bool:
        return self.anchor is not None and (abs(self.anchor[0]) + abs(self.anchor[1])) > 1e-6


class RoomExtractor:
    """把墙体栅格化，再从房间锚点洪水填充出房间区域。"""

    def __init__(
        self,
        walls: Sequence[WallBox],
        *,
        openings: Sequence[Box] = (),
        resolution: float = DEFAULT_RESOLUTION,
        wall_dilate: float = DEFAULT_WALL_DILATE,
        margin: float = 500.0,
    ) -> None:
        if not walls:
            raise ValueError("没有墙体，无法提取房间")
        self.walls = list(walls)
        self.openings = list(openings)
        self.resolution = float(resolution)
        self.wall_dilate = float(wall_dilate)
        self.margin = float(margin)
        self._grid: np.ndarray | None = None
        self._origin = (0.0, 0.0)
        self._shape = (0, 0)

    # ------------------------------------------------------------------ 栅格
    def _bounds(self) -> tuple[float, float, float, float]:
        xs1 = [w.box.x1 for w in self.walls]
        ys1 = [w.box.y1 for w in self.walls]
        xs2 = [w.box.x2 for w in self.walls]
        ys2 = [w.box.y2 for w in self.walls]
        return (
            min(xs1) - self.margin,
            min(ys1) - self.margin,
            max(xs2) + self.margin,
            max(ys2) + self.margin,
        )

    def build_grid(self) -> np.ndarray:
        """占据栅格：True = 墙（不可通行）。"""
        if self._grid is not None:
            return self._grid

        x1, y1, x2, y2 = self._bounds()
        res = self.resolution
        w = int(math.ceil((x2 - x1) / res)) + 1
        h = int(math.ceil((y2 - y1) / res)) + 1
        if w * h > 80_000_000:
            raise ValueError(f"栅格过大 ({w}x{h})，请提高 resolution 或缩小范围")
        grid = np.zeros((h, w), dtype=bool)
        self._origin = (x1, y1)
        self._shape = (h, w)

        pad = self.wall_dilate
        for wall in self.walls:
            b = wall.box.normalised()
            self._paint(grid, b.x1 - pad, b.y1 - pad, b.x2 + pad, b.y2 + pad)

        # 门窗洞：天正把洞口从墙上挖掉了，房间会顺着门口漏进走道，这里补回去
        for op in self.openings:
            b = op.normalised()
            self._paint(grid, b.x1 - pad, b.y1 - pad, b.x2 + pad, b.y2 + pad)

        self._grid = grid
        logger.info("栅格 %dx%d，墙体占据 %.1f%%", w, h, grid.mean() * 100)
        return grid

    def _paint(self, grid: np.ndarray, x1: float, y1: float, x2: float, y2: float) -> None:
        c1, r1 = self.to_cell(x1, y1)
        c2, r2 = self.to_cell(x2, y2)
        h, w = grid.shape
        r1, r2 = max(0, min(r1, r2)), min(h - 1, max(r1, r2))
        c1, c2 = max(0, min(c1, c2)), min(w - 1, max(c1, c2))
        if r1 <= r2 and c1 <= c2:
            grid[r1 : r2 + 1, c1 : c2 + 1] = True

    def to_cell(self, x: float, y: float) -> tuple[int, int]:
        ox, oy = self._origin
        return (math.floor((x - ox) / self.resolution), math.floor((y - oy) / self.resolution))

    def to_world(self, col: float, row: float) -> tuple[float, float]:
        ox, oy = self._origin
        return (ox + col * self.resolution, oy + row * self.resolution)

    # ------------------------------------------------------------ 洪水填充
    def flood(self, anchor: tuple[float, float]) -> np.ndarray | None:
        """从锚点向外淹，返回房间区域掩膜。锚点落在墙上则返回 None。"""
        grid = self.build_grid()
        h, w = grid.shape
        col, row = self.to_cell(*anchor)
        if not (0 <= row < h and 0 <= col < w):
            return None

        if grid[row, col]:
            # 锚点压在墙/文字上，就近找一个空格
            found = self._nearest_free(grid, row, col)
            if found is None:
                return None
            row, col = found

        mask = np.zeros_like(grid)
        # 用扫描线洪水填充：比逐格 BFS 快一个量级
        stack = [(row, col)]
        mask[row, col] = True
        while stack:
            r, c = stack.pop()
            # 向左右扩展整条扫描线
            left = c
            while left > 0 and not grid[r, left - 1] and not mask[r, left - 1]:
                left -= 1
                mask[r, left] = True
            right = c
            while right < w - 1 and not grid[r, right + 1] and not mask[r, right + 1]:
                right += 1
                mask[r, right] = True
            for rr in (r - 1, r + 1):
                if not (0 <= rr < h):
                    continue
                cc = left
                while cc <= right:
                    if not grid[rr, cc] and not mask[rr, cc]:
                        mask[rr, cc] = True
                        stack.append((rr, cc))
                        # 跳过这一段连续空白，避免重复入栈
                        while cc <= right and not grid[rr, cc]:
                            cc += 1
                    cc += 1
        return mask

    @staticmethod
    def _nearest_free(grid: np.ndarray, row: int, col: int, radius: int = 12):
        h, w = grid.shape
        for r in range(1, radius + 1):
            for dr in range(-r, r + 1):
                for dc in (-r, r):
                    rr, cc = row + dr, col + dc
                    if 0 <= rr < h and 0 <= cc < w and not grid[rr, cc]:
                        return rr, cc
            for dc in range(-r, r + 1):
                for dr in (-r, r):
                    rr, cc = row + dr, col + dc
                    if 0 <= rr < h and 0 <= cc < w and not grid[rr, cc]:
                        return rr, cc
        return None

    # ------------------------------------------------------------ 边界提取
    def trace(self, mask: np.ndarray) -> list[tuple[float, float]]:
        """兼容只需要外环的调用者。布点和回绘统一使用 trace_rings。"""
        return self.trace_rings(mask)[0]

    def trace_rings(
        self,
        mask: np.ndarray,
        *,
        col: int = 0,
        row: int = 0,
    ) -> tuple[list[tuple[float, float]], list[list[tuple[float, float]]]]:
        """一个四连通域的外环和内环。只去掉共线点，保留窄凹角与单格障碍。"""
        loops = self._boundary_loops(mask)
        if not loops:
            return [], []
        rings = [[self.to_world(x + col, y + row) for x, y in _drop_collinear(loop)] for loop in loops]
        rings.sort(key=polygon_area, reverse=True)
        return rings[0], rings[1:]

    @staticmethod
    def _boundary_loops(mask: np.ndarray) -> list[list[tuple[int, int]]]:
        """只为边界单元建边。两处障碍仅角点相接时，选择左转以分开内环。"""
        padded = np.pad(mask, 1)
        edges: dict[tuple[int, int], list[tuple[int, int]]] = {}
        for neighbour, x, y, dx, dy in (
            (padded[1:-1, :-2], 0, 0, 0, 1),
            (padded[2:, 1:-1], 0, 1, 1, 0),
            (padded[1:-1, 2:], 1, 1, 0, -1),
            (padded[:-2, 1:-1], 1, 0, -1, 0),
        ):
            rows, cols = np.nonzero(mask & ~neighbour)
            for r, c in zip(rows.tolist(), cols.tolist(), strict=True):
                edges.setdefault((c + x, r + y), []).append((c + x + dx, r + y + dy))

        loops = []
        while edges:
            start = current = next(iter(edges))
            loop: list[tuple[int, int]] = []
            while True:
                choices = edges[current]
                if len(choices) > 1 and loop:
                    x, y = current
                    dx, dy = x - loop[-1][0], y - loop[-1][1]
                    cross = dx * (choices[0][1] - y) - dy * (choices[0][0] - x)
                    following = choices.pop(0 if cross > 0 else 1)
                else:
                    following = choices.pop()
                if not choices:
                    del edges[current]
                loop.append(current)
                if following == start:
                    break
                current = following
            loops.append(loop)
        return loops

    def _anchor(self, mask: np.ndarray, col: int = 0, row: int = 0) -> tuple[float, float]:
        """优先用内部质心。中心被墙占用时，取距边界较远的一个真实空格中心。"""
        from scipy import ndimage

        ys, xs = np.nonzero(mask)
        x, y = float(xs.mean()) + 0.5, float(ys.mean()) + 0.5
        if not mask[int(y), int(x)]:
            # 只在当前连通域的窗口内分配距离场。
            distance = ndimage.distance_transform_cdt(np.pad(mask, 1))[1:-1, 1:-1]
            r, c = np.unravel_index(distance.argmax(), mask.shape)
            x, y = float(c) + 0.5, float(r) + 0.5
        return self.to_world(x + col, y + row)

    # -------------------------------------------------------------- 区域枚举
    def find_regions(
        self,
        *,
        min_area: float = 1.5,
        max_area: float = 400.0,
        drop_border: bool = True,
    ) -> list[Room]:
        """枚举所有被墙围起来的封闭区域 —— 不需要任何种子点。

        这是主路径。原本设计成"从房间标签锚点往外淹"，但实测 TDbSpace 根本
        给不出可靠坐标（GetBoundingBox 多数返回 0），只能反过来做：
        先把所有封闭区域找出来，再按面积把房间记录匹配上去。

        Args:
            min_area / max_area: 面积过滤（㎡）。滤掉管井缝隙和"室外"那一大片。
            drop_border: 丢弃接触计算边界的区域——那是室外，或者墙有缺口漏出去了。
        """
        from scipy import ndimage  # 局部导入：没装 scipy 时其余功能仍可用

        grid = self.build_grid()
        free = ~grid
        labels, count = ndimage.label(free)
        if count == 0:
            return []

        cell_area_m2 = (self.resolution / 1000.0) ** 2
        windows = ndimage.find_objects(labels, max_label=count)

        # 一次性找出接触边界的标签，避免逐个区域再扫
        border_labels = set()
        if drop_border:
            for edge in (labels[0, :], labels[-1, :], labels[:, 0], labels[:, -1]):
                border_labels.update(np.unique(edge).tolist())
        border_labels.discard(0)

        rooms: list[Room] = []
        for idx, window in enumerate(windows, start=1):
            if idx in border_labels or window is None:
                continue
            mask = labels[window] == idx
            cells = int(np.count_nonzero(mask))
            area = cells * cell_area_m2
            if area < min_area or area > max_area:
                continue
            row, col = window[0].start, window[1].start
            polygon, holes = self.trace_rings(mask, col=col, row=row)
            if len(polygon) < 3:
                continue
            rooms.append(
                Room(
                    name="",
                    polygon=polygon,
                    holes=holes,
                    area=area,
                    anchor=self._anchor(mask, col, row),
                    cell_count=cells,
                )
            )
        rooms.sort(key=lambda r: -r.area)
        logger.info("枚举到 %d 个封闭区域（连通域共 %d 个）", len(rooms), count)
        return rooms

    # ------------------------------------------------------------------ 主流程
    def extract(self, seeds: Iterable[RoomSeed]) -> list[Room]:
        grid = self.build_grid()
        h, w = grid.shape
        cell_area_m2 = (self.resolution / 1000.0) ** 2
        rooms: list[Room] = []

        for seed in seeds:
            mask = self.flood(seed.anchor) if seed.anchor is not None else None
            if mask is None or not mask.any():
                rooms.append(
                    Room(
                        name=seed.name,
                        polygon=[],
                        area=0.0,
                        declared_area=seed.declared_area,
                        anchor=seed.anchor or (0.0, 0.0),
                        handle=seed.handle,
                        warnings=["锚点无法落入可通行区域（可能压在墙上或超出范围）"],
                    )
                )
                continue

            cells = int(mask.sum())
            area = cells * cell_area_m2
            touched = bool(mask[0, :].any() or mask[-1, :].any() or mask[:, 0].any() or mask[:, -1].any())
            polygon, holes = self.trace_rings(mask)

            warnings: list[str] = []
            if touched:
                warnings.append("区域淹到了计算范围边界，墙体很可能有缺口导致漏水")
            room = Room(
                name=seed.name,
                polygon=polygon,
                area=area,
                holes=holes,
                declared_area=seed.declared_area,
                anchor=seed.anchor or (0.0, 0.0),
                handle=seed.handle,
                cell_count=cells,
                touched_border=touched,
                warnings=warnings,
            )
            if not room.contains(room.anchor):
                room.anchor = self._anchor(mask)
            if room.area_matches is False:
                room.warnings.append(f"面积不符：实测 {area:.2f} ㎡，标注 {seed.declared_area} ㎡")
            rooms.append(room)
        return rooms


# ---------------------------------------------------------------------- 工具
def _drop_collinear(points: Sequence[tuple[float, float]], tol: float = 1e-6) -> list[tuple[float, float]]:
    """去掉共线的中间点，让多边形顶点数降到最少。"""
    if len(points) < 3:
        return list(points)
    out: list[tuple[float, float]] = []
    n = len(points)
    for i in range(n):
        a, b, cc = points[i - 1], points[i], points[(i + 1) % n]
        cross = (b[0] - a[0]) * (cc[1] - a[1]) - (b[1] - a[1]) * (cc[0] - a[0])
        if abs(cross) > tol:
            out.append(b)
    return out or list(points)


def match_seeds(
    regions: Sequence[Room],
    seeds: Sequence[RoomSeed],
    *,
    tolerance: float = AREA_TOLERANCE,
) -> dict[str, int]:
    """只接受双方唯一的最佳匹配。等面积标签缺少位置、名称依据时不猜测归属。"""
    if not 0 <= tolerance <= 1:
        raise ValueError("面积匹配容差必须在 0 到 1 之间")

    # 每个房间和每条记录只保留当前最优分数，避免相同户型生成整张配对表。
    Score = tuple[int, int, float]
    Best = dict[int, tuple[Score, int | None]]

    def propose(table: Best, source: int, target: int, score: Score) -> None:
        current = table.get(source)
        if current is None or score < current[0]:
            table[source] = score, target
        elif score == current[0]:
            table[source] = score, None

    by_region: Best = {}
    by_seed: Best = {}
    bounds = [polygon_bbox(r.polygon) if r.polygon else None for r in regions]
    for si, seed in enumerate(seeds):
        declared = seed.declared_area
        if not declared or declared <= 0 or not math.isfinite(declared):
            continue
        anchor = seed.anchor if seed.anchor_usable else None
        for ri, region in enumerate(regions):
            diff = abs(region.area - declared) / declared
            if anchor is None and diff > tolerance:
                continue
            box = bounds[ri]
            if anchor is not None and (
                box is None or not box.contains(anchor) or not region.contains(anchor)
            ):
                continue
            known = bool(region.name and seed.name)
            if known and region.name.strip().casefold() != seed.name.strip().casefold():
                continue
            score = (int(anchor is None), int(not known), round(diff, 10))
            propose(by_seed, si, ri, score)
            propose(by_region, ri, si, score)
    return {str(ri): si for ri, (_, si) in by_region.items() if si is not None and by_seed[si][1] == ri}
