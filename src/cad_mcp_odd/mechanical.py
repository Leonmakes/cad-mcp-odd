"""参数化机械构件的二维三视图规划。

这一层故意不从像素猜几何，也不依赖 build123d/CadQuery。调用方（通常是模型）
先把截图中的尺寸和明确的几何特征整理成 ``PartSpec``，本模块再用同一套参数
生成三个相互一致的正投影视图，并可交给现有 ``cad_batch`` 链路一次性绘入 CAD。

当前首个后端支持“带通孔的矩形板”这一确定性构件族。孔默认沿厚度方向贯穿，
圆角、倒角、盲孔、梁和不可见背面结构必须在后续构件族中显式建模，不能由这里猜测。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal, TypedDict

from .ops import (
    CircleOp,
    DimDiametricOp,
    DimRotatedOp,
    LineOp,
    RectangleOp,
    TextOp,
    _Op,
)
from .plate import HoleSpec, plate_volume

# ``drawing_layout`` is intentionally explicit: many shop drawings mix
# first-angle vertical alignment with a right-side view placed on the right.
Projection = Literal["first_angle", "third_angle", "drawing_layout"]


class _View(TypedDict):
    label: str
    origin: list[float]
    size: list[float]


@dataclass(frozen=True)
class PartSpec:
    """当前确定性三视图后端支持的构件参数。"""

    length: float
    width: float
    thickness: float
    holes: tuple[HoleSpec, ...] = ()
    projection: Projection = "first_angle"
    origin: tuple[float, float] = (0.0, 0.0)
    gap: float = 20.0
    include_hidden_lines: bool = True
    include_centerlines: bool = True
    annotate_dimensions: bool = False
    layer_prefix: str = "AI-机械-三视图"


@dataclass(frozen=True)
class ThreeViewPlan:
    """可序列化的计划和交给 CAD 执行的批量操作。"""

    payload: dict[str, Any]
    ops: list[_Op]

    def to_dict(self) -> dict[str, Any]:
        return {**self.payload, "operations_count": len(self.ops)}


def _validate(spec: PartSpec) -> None:
    plate_volume(spec.length, spec.width, spec.thickness, spec.holes)
    if spec.gap <= 0:
        raise ValueError("三视图间距 gap 必须大于 0")
    if spec.projection not in ("first_angle", "third_angle", "drawing_layout"):
        raise ValueError("projection 必须是 first_angle、third_angle 或 drawing_layout")


def _layer(spec: PartSpec, suffix: str) -> str:
    return f"{spec.layer_prefix}-{suffix}"


def _rect_ops(
    ops: list[_Op],
    origin: tuple[float, float],
    size: tuple[float, float],
    layer: str,
) -> None:
    x, y = origin
    w, h = size
    ops.append(
        RectangleOp(
            corner1=[x, y],
            corner2=[x + w, y + h],
            layer=layer,
            color="白色",
        )
    )


def _line(
    ops: list[_Op],
    start: tuple[float, float],
    end: tuple[float, float],
    layer: str,
) -> None:
    ops.append(LineOp(start=list(start), end=list(end), layer=layer, color="黄色"))


def _center_cross(ops: list[_Op], center: tuple[float, float], radius: float, layer: str) -> None:
    x, y = center
    span = max(radius * 1.6, 3.0)
    _line(ops, (x - span, y), (x + span, y), layer)
    _line(ops, (x, y - span), (x, y + span), layer)


def build_three_view_plan(spec: PartSpec) -> ThreeViewPlan:
    """从一个确定的矩形板参数生成三视图计划。

    坐标约定：长度沿各视图水平轴，厚度沿竖直轴；俯视图水平轴仍为长度，
    竖直轴为宽度。第一角法把俯视图放在主视图下方、右视图放在左侧；
    第三角法则相反；``drawing_layout`` 用于原图这类“俯视图下方、右视图右侧”的
    工程图定制版式。
    """

    _validate(spec)
    ox, oy = spec.origin
    length, width, thickness, gap = (
        spec.length,
        spec.width,
        spec.thickness,
        spec.gap,
    )

    front_origin = (ox, oy)
    if spec.projection == "first_angle":
        top_origin = (ox, oy - gap - width)
        right_origin = (ox - gap - width, oy)
    elif spec.projection == "third_angle":
        top_origin = (ox, oy + thickness + gap)
        right_origin = (ox + length + gap, oy)
    else:
        # Keep the front/top vertical alignment of the supplied MSFA drawing,
        # while placing the right-side view to the front view's right.
        top_origin = (ox, oy - gap - width)
        right_origin = (ox + length + gap, oy)

    views: dict[str, _View] = {
        "front": {
            "label": "主视图",
            "origin": [front_origin[0], front_origin[1]],
            "size": [length, thickness],
        },
        "top": {
            "label": "俯视图",
            "origin": [top_origin[0], top_origin[1]],
            "size": [length, width],
        },
        "right": {
            "label": "右视图",
            "origin": [right_origin[0], right_origin[1]],
            "size": [width, thickness],
        },
    }

    visible_layer = _layer(spec, "可见线")
    hidden_layer = _layer(spec, "隐藏线")
    center_layer = _layer(spec, "中心线")
    annotation_layer = _layer(spec, "标注")
    ops: list[_Op] = []

    _rect_ops(ops, front_origin, (length, thickness), visible_layer)
    _rect_ops(ops, top_origin, (length, width), visible_layer)
    _rect_ops(ops, right_origin, (width, thickness), visible_layer)

    for view in views.values():
        x, y = view["origin"]
        w, h = view["size"]
        ops.append(
            TextOp(
                position=[x, y + h + max(gap * 0.35, 3.0)],
                text=view["label"],
                height=max(min(min(w, h) * 0.08, 8.0), 2.5),
                layer=annotation_layer,
                color="绿色",
            )
        )

    for hole in spec.holes:
        radius = hole.diameter / 2
        top_center = (top_origin[0] + hole.x, top_origin[1] + hole.y)
        ops.append(
            CircleOp(
                center=list(top_center),
                radius=radius,
                layer=visible_layer,
                color="白色",
            )
        )

        if spec.include_hidden_lines:
            # 贯穿孔从主视图看成两条隐藏竖线，从右视图看成两条隐藏竖线。
            front_x = front_origin[0] + hole.x
            right_x = right_origin[0] + hole.y
            for dx in (-radius, radius):
                _line(
                    ops,
                    (front_x + dx, front_origin[1]),
                    (front_x + dx, front_origin[1] + thickness),
                    hidden_layer,
                )
            for dy in (-radius, radius):
                _line(
                    ops,
                    (right_x + dy, right_origin[1]),
                    (right_x + dy, right_origin[1] + thickness),
                    hidden_layer,
                )

        if spec.include_centerlines:
            _center_cross(ops, top_center, radius, center_layer)
            _center_cross(
                ops,
                (front_origin[0] + hole.x, front_origin[1] + thickness / 2),
                radius,
                center_layer,
            )
            _center_cross(
                ops,
                (right_origin[0] + hole.y, right_origin[1] + thickness / 2),
                radius,
                center_layer,
            )

        if spec.annotate_dimensions:
            ops.append(
                DimDiametricOp(
                    chord_point=[top_center[0] - radius, top_center[1]],
                    far_chord_point=[top_center[0] + radius, top_center[1]],
                    leader_length=max(gap * 0.5, 5.0),
                    layer=annotation_layer,
                    color="绿色",
                )
            )

    if spec.annotate_dimensions:
        dim_offset = max(gap * 0.75, thickness * 1.5, 10.0)
        # 长度：主视图下方；宽度：俯视图右侧；厚度：主视图右侧。
        ops.append(
            DimRotatedOp(
                point1=[front_origin[0], front_origin[1]],
                point2=[front_origin[0] + length, front_origin[1]],
                dim_line_point=[front_origin[0] + length / 2, front_origin[1] - dim_offset],
                rotation=0.0,
                layer=annotation_layer,
                color="绿色",
            )
        )
        ops.append(
            DimRotatedOp(
                point1=[top_origin[0] + length, top_origin[1]],
                point2=[top_origin[0] + length, top_origin[1] + width],
                dim_line_point=[top_origin[0] + length + dim_offset, top_origin[1] + width / 2],
                rotation=90.0,
                layer=annotation_layer,
                color="绿色",
            )
        )
        ops.append(
            DimRotatedOp(
                point1=[front_origin[0], front_origin[1]],
                point2=[front_origin[0], front_origin[1] + thickness],
                dim_line_point=[front_origin[0] - dim_offset, front_origin[1] + thickness / 2],
                rotation=90.0,
                layer=annotation_layer,
                color="绿色",
            )
        )

    all_extents = [
        (x, y, x + w, y + h)
        for (x, y), (w, h) in (
            (front_origin, (length, thickness)),
            (top_origin, (length, width)),
            (right_origin, (width, thickness)),
        )
    ]
    bbox = {
        "min": [min(e[0] for e in all_extents), min(e[1] for e in all_extents)],
        "max": [max(e[2] for e in all_extents), max(e[3] for e in all_extents)],
    }

    payload = {
        "status": "candidate_preview",
        "result_type": "mechanical_three_view",
        "backend": "native_2d_projection",
        "projection": spec.projection,
        "units": "mm",
        "part": {
            "type": "rectangular_plate_with_through_holes",
            "length": length,
            "width": width,
            "thickness": thickness,
        },
        "views": views,
        "features": {"through_holes": len(spec.holes)},
        "bbox": bbox,
        "layers": {
            "visible": visible_layer,
            "hidden": hidden_layer,
            "center": center_layer,
            "annotation": annotation_layer,
        },
        "assumptions": [
            "孔均为沿厚度方向的贯穿圆孔",
            "未建模圆角、倒角、盲孔、螺纹和背面不可见结构",
            "三视图为二维候选投影，不等同于已验证的 STEP 实体",
        ],
        "compliance_verified": False,
    }
    return ThreeViewPlan(payload=payload, ops=ops)
