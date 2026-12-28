"""天正实体采集 —— 把嵌套外参里的墙/门窗洞/房间标签摊平到世界坐标。

**为什么需要这一层**

真实施工图不是一堆放在模型空间里的图元，而是层层嵌套的外部参照：

    ModelSpace
      └─ AX-7-P01（一层平面，插入点 [0,-109715]）
           ├─ AX-7-WALL-P01   ← 墙在这里
           ├─ AX-7-TEXT-P01   ← 房间标签在另一个块里
           └─ AX-HX175-MCBH-P01 ×2

墙和房间标签分属不同的块定义，各自用块内局部坐标。要判断"这个标签属于哪个房间"，
必须先把两者放进同一个世界坐标系。

**性能关键**：块定义只扫一次

同一个块定义可能被引用几十次（标准层、镜像户型）。按引用逐次递归遍历 COM，
在 1200 个块定义的图上会慢到不可用。这里分两趟：
  1. 每个块定义扫一次，记下局部坐标的实体和子引用（COM 开销只付一次）
  2. 从模型空间递归实例化，只做坐标变换（纯计算，极快）

本模块要在 STA 工作线程上执行。
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass, field
from typing import Any

from ...errors import CadError, ErrorCode
from ..geometry import Box
from .extraction import RoomSeed, WallBox

logger = logging.getLogger(__name__)

WALL_TYPES = {"TDbWall"}
OPENING_TYPES = {"TDbOpening"}
SPACE_TYPES = {"TDbSpace"}


class Transform:
    """局部到世界的二维仿射变换。嵌套非等比缩放可能引入剪切。"""

    def __init__(
        self,
        dx: float = 0,
        dy: float = 0,
        sx: float = 1,
        sy: float = 1,
        rot: float = 0,
        *,
        linear: tuple[float, float, float, float] | None = None,
    ) -> None:
        self.dx, self.dy = dx, dy
        c, s = math.cos(rot), math.sin(rot)
        self.linear = linear or (sx * c, -sy * s, sx * s, sy * c)
        if not all(math.isfinite(v) for v in (dx, dy, *self.linear)) or self.area_factor == 0:
            raise ValueError("块变换无效")

    def compose(self, child: Transform) -> Transform:
        """先做子引用变换，再做父变换。"""
        a, b, c, d = self.linear
        e, f, g, h = child.linear
        return Transform(
            *self.apply_point(child.dx, child.dy),
            linear=(
                a * e + b * g,
                a * f + b * h,
                c * e + d * g,
                c * f + d * h,
            ),
        )

    @property
    def axis_preserving(self) -> bool:
        a, b, c, d = self.linear
        u, v = self.axis_lengths
        return (abs(a) <= 1e-8 * u and abs(d) <= 1e-8 * v) or (abs(c) <= 1e-8 * u and abs(b) <= 1e-8 * v)

    @property
    def axis_lengths(self) -> tuple[float, float]:
        a, b, c, d = self.linear
        return math.hypot(a, c), math.hypot(b, d)

    @property
    def area_factor(self) -> float:
        a, b, c, d = self.linear
        return abs(a * d - b * c)

    @property
    def scale_magnitude(self) -> float:
        return math.sqrt(self.area_factor)

    def apply_point(self, x: float, y: float) -> tuple[float, float]:
        a, b, c, d = self.linear
        return a * x + b * y + self.dx, c * x + d * y + self.dy

    def apply_box(self, box: Box) -> Box:
        corners = [(box.x1, box.y1), (box.x2, box.y1), (box.x2, box.y2), (box.x1, box.y2)]
        xs, ys = zip(*(self.apply_point(*pt) for pt in corners), strict=True)
        return Box(min(xs), min(ys), max(xs), max(ys))


@dataclass
class LocalEntity:
    """块内局部坐标下的一个目标实体。"""

    kind: str  # wall / opening / space / text
    box: Box
    handle: str = ""
    props: dict[str, Any] = field(default_factory=dict)


@dataclass
class BlockContent:
    """一个块定义的内容（局部坐标）。"""

    name: str
    entities: list[LocalEntity] = field(default_factory=list)
    children: list[tuple[str, Transform]] = field(default_factory=list)
    origin: tuple[float, float] = (0, 0)
    read_errors: int = 0


@dataclass
class Harvest:
    """摊平后的世界坐标结果。"""

    walls: list[WallBox] = field(default_factory=list)
    openings: list[Box] = field(default_factory=list)
    seeds: list[RoomSeed] = field(default_factory=list)
    blocks_scanned: int = 0
    instances: int = 0
    texts: list[tuple[str, tuple[float, float]]] = field(default_factory=list)
    read_errors: int = 0
    skipped_nested: int = 0
    approximate_walls: int = 0

    @property
    def scan_complete(self) -> bool:
        return not (self.read_errors or self.skipped_nested)

    def summary(self) -> dict[str, Any]:
        return {
            "walls": len(self.walls),
            "openings": len(self.openings),
            "room_labels": len(self.seeds),
            "blocks_scanned": self.blocks_scanned,
            "block_instances": self.instances,
            "texts": len(self.texts),
            "read_error_count": self.read_errors,
            "skipped_nested_refs": self.skipped_nested,
            "approximate_walls": self.approximate_walls,
            "scan_complete": self.scan_complete,
        }


def _bbox(entity: Any) -> Box | None:
    try:
        lo, hi = entity.GetBoundingBox()
        values = (float(lo[0]), float(lo[1]), float(hi[0]), float(hi[1]))
        return Box(*values).normalised() if all(map(math.isfinite, values)) else None
    except Exception:
        return None


def _read_item(container: Any, index: int) -> tuple[Any, str]:
    item = container.Item(index)
    return item, item.ObjectName


def scan_block(ctrl: Any, container: Any, name: str) -> BlockContent:
    """每个定义只取一次 COM 内容，文字与墙使用相同的变换和范围。"""
    content = BlockContent(name=name)
    count = ctrl._retry(lambda: container.Count, label=f"读取 {name} 实体数")
    if name != "*ModelSpace":
        origin = ctrl._retry(lambda: container.Origin, label=f"读取 {name} 块基点")
        content.origin = (float(origin[0]), float(origin[1]))

    for i in range(count):
        try:
            e, obj = ctrl._retry(lambda i=i: _read_item(container, i), label=f"读取 {name} 第 {i} 项")
        except CadError as exc:
            if exc.code != ErrorCode.COM_ERROR:
                raise
            content.read_errors += 1
            continue

        if obj == "AcDbBlockReference":
            try:
                if not all(
                    math.isclose(a, b, abs_tol=1e-9) for a, b in zip(e.Normal, (0, 0, 1), strict=True)
                ):
                    raise ValueError("不支持非 XY 平面的块引用")
                ins = e.InsertionPoint
                child = Transform(
                    dx=float(ins[0]),
                    dy=float(ins[1]),
                    sx=float(e.XScaleFactor),
                    sy=float(e.YScaleFactor),
                    rot=float(e.Rotation),
                )
                content.children.append((e.Name, child))
            except Exception:
                content.read_errors += 1
            continue

        kind = (
            "wall"
            if obj in WALL_TYPES
            else "opening"
            if obj in OPENING_TYPES
            else "space"
            if obj in SPACE_TYPES
            else "text"
            if "Text" in obj
            else None
        )
        if kind is None:
            continue

        box = _bbox(e)
        if box is None:
            if kind in {"wall", "opening"}:
                content.read_errors += 1
            if kind != "space":
                continue
            box = Box(0, 0, 0, 0)

        props: dict[str, Any] = {}
        try:
            props["handle"] = e.Handle
        except Exception:  # noqa: BLE001
            pass
        if kind == "wall":
            for prop, key in (
                ("TotalWidth", "total_width"),
                ("Usage", "usage"),
                ("IsArc", "is_arc"),
                ("Layer", "layer"),
            ):
                try:
                    props[key] = getattr(e, prop)
                except Exception:  # noqa: BLE001
                    continue
        elif kind == "text":
            for prop in ("TextString", "Text"):
                try:
                    text = getattr(e, prop)
                    if text:
                        props["text"] = str(text)
                        break
                except Exception:
                    continue
            if "text" not in props:
                continue
        elif kind == "space":
            # UseArea 是天正自己算的净使用面积，比 bbox 可靠得多——
            # TDbSpace 没有位置属性，bbox 多数返回 (0,0)，只能靠面积来配对
            for prop, key in (
                ("Name", "name"),
                ("Perimeter", "perimeter"),
                ("UseArea", "use_area"),
                ("Name2", "name_en"),
            ):
                try:
                    props[key] = getattr(e, prop)
                except Exception:  # noqa: BLE001
                    continue

        content.entities.append(LocalEntity(kind=kind, box=box, handle=props.get("handle", ""), props=props))
    if ctrl._retry(lambda: container.Count, label=f"复核 {name} 实体数") != count:
        content.read_errors += 1
    return content


def harvest(
    ctrl: Any,
    *,
    region: Box | None = None,
    max_depth: int = 8,
) -> Harvest:
    """把整张图（或指定范围）里的墙/洞/房间标签摊平到世界坐标。

    Args:
        region: 只保留落在此范围内的实体。图上排了 9 张平面时，用它锁定一张。
        max_depth: 块嵌套深度上限，防御环形引用。
    """
    doc = ctrl.require_doc()
    blocks = ctrl._retry(lambda: doc.Blocks, label="读取块表")
    cache: dict[str, BlockContent] = {}
    result = Harvest()

    def content_of(name: str) -> BlockContent | None:
        if name in cache:
            return cache[name]
        try:
            blk = ctrl._retry(lambda: blocks.Item(name), label=f"读取块 {name}")
            content = scan_block(ctrl, blk, name)
        except CadError as exc:
            if exc.code != ErrorCode.COM_ERROR:
                raise
            content = BlockContent(name=name, read_errors=1)
        cache[name] = content
        result.blocks_scanned += 1
        result.read_errors += content.read_errors
        return content

    def emit(local: LocalEntity, tf: Transform) -> None:
        world = tf.apply_box(local.box)
        # 房间对象的 bbox 常是退化的 (0,0)，按范围过滤会把它们全滤掉
        degenerate = local.box.width < 1e-6 and local.box.height < 1e-6
        if region is not None and not degenerate and not world.overlaps(region):
            return
        ux, uy = tf.axis_lengths
        if local.kind == "text":
            result.texts.append((local.props["text"], world.center))
        elif local.kind == "wall":
            width_scale = ux if local.box.width < local.box.height else uy
            wall = WallBox(
                box=world,
                total_width=float(local.props.get("total_width") or 0.0) * width_scale,
                is_arc=str(local.props.get("is_arc", "")).casefold() not in ("直墙", "", "false", "0"),
                usage=str(local.props.get("usage", "")),
                layer=str(local.props.get("layer", "")),
            )
            result.walls.append(wall)
            if not tf.axis_preserving or not wall.axis_aligned:
                result.approximate_walls += 1
        elif local.kind == "opening":
            result.openings.append(world)
        else:
            perimeter = local.props.get("perimeter")
            use_area = local.props.get("use_area")
            try:
                declared = float(use_area) * tf.area_factor if use_area else None
                if declared is not None and (not math.isfinite(declared) or declared <= 0):
                    declared = None
            except (TypeError, ValueError):
                declared = None
            result.seeds.append(
                RoomSeed(
                    name=str(local.props.get("name") or local.props.get("name_en") or "").strip(),
                    anchor=None if degenerate else world.center,
                    declared_area=declared,
                    perimeter=(
                        float(perimeter) * ux
                        if perimeter and math.isclose(ux, uy) and math.isclose(ux * uy, tf.area_factor)
                        else None
                    ),
                    handle=local.handle,
                )
            )

    def walk(name: str, tf: Transform, depth: int, seen: frozenset[str]) -> None:
        if depth > max_depth or name in seen:
            result.skipped_nested += 1
            return
        content = content_of(name)
        if content is None:
            return
        result.instances += 1
        if result.instances > 100_000:
            raise CadError(ErrorCode.INVALID_ARGS, "嵌套引用展开超过 10 万个实例")
        ox, oy = content.origin
        if ox or oy:
            tf = tf.compose(Transform(-ox, -oy))
        for local in content.entities:
            emit(local, tf)
        for child_name, child_tf in content.children:
            walk(child_name, tf.compose(child_tf), depth + 1, seen | {name})

    ms = ctrl._retry(lambda: doc.ModelSpace, label="读取模型空间")
    root = scan_block(ctrl, ms, "*ModelSpace")
    result.blocks_scanned += 1
    result.read_errors += root.read_errors
    for local in root.entities:
        emit(local, Transform())
    for child_name, child_tf in root.children:
        walk(child_name, child_tf, 1, frozenset())

    if not result.walls:
        raise CadError(
            ErrorCode.INVALID_ARGS,
            "没有采集到任何墙体",
            hint=(
                "确认 CAD 是**从天正启动**的——裸 AutoCAD 下天正墙是无法识别的代理实体。"
                "若已在天正环境，检查 region 范围是否框住了平面图。"
            ),
        )
    logger.info("采集完成: %s", result.summary())
    return result


def cluster_plans(walls: list[WallBox], gap: float = 15000.0) -> list[Box]:
    """把墙按空间聚类，分出图上并排放着几张平面图。

    一张图纸上常常并排放着 9 张平面，逐张处理比整张一起算更可靠。

    注意是按**墙**聚类而不是按房间标签：TDbSpace 拿不到可靠坐标
    （GetBoundingBox 多数返回 0），拿它聚类会把所有房间挤到块插入点上。
    """
    if not walls:
        return []

    def split(boxes: list[Box], axis: str) -> list[list[Box]]:
        ordered = sorted(boxes, key=lambda b: getattr(b, axis + "1"))
        groups: list[list[Box]] = []
        edge = -math.inf
        for box in ordered:
            if getattr(box, axis + "1") - edge > gap:
                groups.append([])
            groups[-1].append(box)
            edge = max(edge, getattr(box, axis + "2"))
        return groups

    # 保持原有从左至右顺序，同一列还有上下排布时自上而下编号。
    out = []
    for column in split([w.box for w in walls], "x"):
        for group in reversed(split(column, "y")):
            out.append(
                Box(
                    min(b.x1 for b in group),
                    min(b.y1 for b in group),
                    max(b.x2 for b in group),
                    max(b.y2 for b in group),
                )
            )
    return out
