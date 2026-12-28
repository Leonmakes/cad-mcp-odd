"""MSFA-001 类机械支架的参数化二维工程图计划。

这个模块不尝试从截图像素恢复完整实体。它接收已经确认的关键尺寸，生成一张
比通用矩形板三视图更接近原图的“可审阅候选图”：底板、立柱、顶梁、斜撑、轴、
轴承座、托盘、安装孔和 D1 法兰细节都会落到独立图层。未确认的轴承外形和焊缝
仍然记录为假设，避免把草图误当成制造图。
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .ops import (
    CircleOp,
    DimDiametricOp,
    DimRotatedOp,
    LineOp,
    PolylineOp,
    RectangleOp,
    TextOp,
    _Op,
)


@dataclass(frozen=True)
class SupportFrameSpec:
    """MSFA-001 图中已明确或作为首版参数暴露的尺寸，单位为 mm。"""

    length: float = 1200.0
    width: float = 650.0
    base_thickness: float = 12.0
    overall_height: float = 880.0
    shaft_diameter: float = 60.0
    shaft_axis_height: float = 180.0
    shaft_length: float = 490.0
    column_thickness: float = 12.0
    column_depth: float = 200.0
    column_offset: float = 90.0
    top_beam_thickness: float = 12.0
    base_hole_diameter: float = 28.0
    base_hole_edge_x: float = 90.0
    base_hole_edge_y: float = 245.0
    flange_diameter: float = 90.0
    flange_hole_diameter: float = 18.0
    flange_hole_count: int = 8
    flange_hole_circle_radius: float = 32.0
    origin: tuple[float, float] = (0.0, 0.0)
    gap: float = 180.0
    annotate_dimensions: bool = True
    layer_prefix: str = "AI-MSFA-001"


@dataclass(frozen=True)
class SupportFramePlan:
    """可序列化的支架图计划以及一次性提交给 CAD 的操作。"""

    payload: dict[str, Any]
    ops: list[_Op]

    def to_dict(self) -> dict[str, Any]:
        return {**self.payload, "operations_count": len(self.ops)}


def _validate(spec: SupportFrameSpec) -> None:
    positive = {
        "length": spec.length,
        "width": spec.width,
        "base_thickness": spec.base_thickness,
        "overall_height": spec.overall_height,
        "shaft_diameter": spec.shaft_diameter,
        "shaft_axis_height": spec.shaft_axis_height,
        "shaft_length": spec.shaft_length,
        "column_thickness": spec.column_thickness,
        "column_depth": spec.column_depth,
        "column_offset": spec.column_offset,
        "top_beam_thickness": spec.top_beam_thickness,
        "base_hole_diameter": spec.base_hole_diameter,
        "base_hole_edge_x": spec.base_hole_edge_x,
        "base_hole_edge_y": spec.base_hole_edge_y,
        "flange_diameter": spec.flange_diameter,
        "flange_hole_diameter": spec.flange_hole_diameter,
        "flange_hole_circle_radius": spec.flange_hole_circle_radius,
        "gap": spec.gap,
    }
    if any(not math.isfinite(value) or value <= 0 for value in positive.values()):
        raise ValueError("支架图尺寸必须全部大于 0")
    if spec.overall_height <= spec.base_thickness + spec.top_beam_thickness:
        raise ValueError("总高必须大于底板厚度与顶梁厚度之和")
    if spec.shaft_axis_height + spec.base_thickness + spec.shaft_diameter / 2 >= spec.overall_height:
        raise ValueError("轴中心高度与轴径超出总高")
    if spec.shaft_length > spec.length - 2 * spec.column_offset:
        raise ValueError("轴长必须落在两侧立柱之间")
    if spec.column_depth >= spec.width:
        raise ValueError("立柱深度必须小于底板宽度")
    if spec.column_offset + spec.column_thickness >= spec.length / 2:
        raise ValueError("立柱偏置与厚度不能挤占中部空间")
    if spec.flange_hole_count < 3:
        raise ValueError("法兰孔数至少为 3")
    if spec.flange_diameter <= spec.flange_hole_circle_radius * 2:
        raise ValueError("法兰孔圆周必须落在法兰外圆内")
    if spec.flange_hole_circle_radius + spec.flange_hole_diameter / 2 >= spec.flange_diameter / 2:
        raise ValueError("法兰孔不能穿出法兰外圆")

    x_values = (spec.base_hole_edge_x, spec.length - spec.base_hole_edge_x)
    y_values = (spec.base_hole_edge_y, spec.width - spec.base_hole_edge_y)
    radius = spec.base_hole_diameter / 2
    if (
        abs(x_values[0] - x_values[1]) <= spec.base_hole_diameter
        or abs(y_values[0] - y_values[1]) <= spec.base_hole_diameter
    ):
        raise ValueError("底板安装孔重叠，请检查孔径及边距")
    if any(x - radius <= 0 or x + radius >= spec.length for x in x_values) or any(
        y - radius <= 0 or y + radius >= spec.width for y in y_values
    ):
        raise ValueError("安装孔偏置必须让四个安装孔完整落在底板内")


def _layer(spec: SupportFrameSpec, suffix: str) -> str:
    return f"{spec.layer_prefix}-{suffix}"


def _rect(
    ops: list[_Op],
    x: float,
    y: float,
    w: float,
    h: float,
    layer: str,
    *,
    color: str = "白色",
) -> None:
    ops.append(
        RectangleOp(
            corner1=[x, y],
            corner2=[x + w, y + h],
            layer=layer,
            color=color,
        )
    )


def _line(
    ops: list[_Op],
    p1: tuple[float, float],
    p2: tuple[float, float],
    layer: str,
    *,
    color: str = "黄色",
) -> None:
    ops.append(LineOp(start=list(p1), end=list(p2), layer=layer, color=color))


def _polyline(
    ops: list[_Op],
    points: list[tuple[float, float]],
    layer: str,
    *,
    closed: bool = False,
    color: str = "白色",
) -> None:
    ops.append(
        PolylineOp(
            points=[list(point) for point in points],
            closed=closed,
            layer=layer,
            color=color,
        )
    )


def _circle(
    ops: list[_Op],
    center: tuple[float, float],
    radius: float,
    layer: str,
    *,
    color: str = "白色",
) -> None:
    ops.append(CircleOp(center=list(center), radius=radius, layer=layer, color=color))


def _text(
    ops: list[_Op],
    position: tuple[float, float],
    text: str,
    height: float,
    layer: str,
    *,
    color: str = "绿色",
    rotation: float = 0.0,
) -> None:
    ops.append(
        TextOp(
            position=list(position),
            text=text,
            height=height,
            layer=layer,
            color=color,
            rotation=rotation,
        )
    )


def _dim_h(
    ops: list[_Op],
    x1: float,
    x2: float,
    y: float,
    offset: float,
    layer: str,
) -> None:
    ops.append(
        DimRotatedOp(
            point1=[x1, y],
            point2=[x2, y],
            dim_line_point=[(x1 + x2) / 2, y + offset],
            rotation=0.0,
            layer=layer,
            color="绿色",
        )
    )


def _dim_v(
    ops: list[_Op],
    x: float,
    y1: float,
    y2: float,
    offset: float,
    layer: str,
) -> None:
    ops.append(
        DimRotatedOp(
            point1=[x, y1],
            point2=[x, y2],
            dim_line_point=[x + offset, (y1 + y2) / 2],
            rotation=90.0,
            layer=layer,
            color="绿色",
        )
    )


def _dim_diameter(
    ops: list[_Op],
    center: tuple[float, float],
    radius: float,
    leader_length: float,
    layer: str,
) -> None:
    x, y = center
    ops.append(
        DimDiametricOp(
            chord_point=[x - radius, y],
            far_chord_point=[x + radius, y],
            leader_length=leader_length,
            layer=layer,
            color="绿色",
        )
    )


def _center_cross(ops: list[_Op], center: tuple[float, float], span: float, layer: str) -> None:
    x, y = center
    _line(ops, (x - span, y), (x + span, y), layer)
    _line(ops, (x, y - span), (x, y + span), layer)


def _center_cross_xy(
    ops: list[_Op],
    center: tuple[float, float],
    span_x: float,
    span_y: float,
    layer: str,
) -> None:
    """Draw a bounded cross; a top-view centreline must not cross other views."""
    x, y = center
    _line(ops, (x - span_x, y), (x + span_x, y), layer)
    _line(ops, (x, y - span_y), (x, y + span_y), layer)


def _add_mounting_holes(
    ops: list[_Op],
    spec: SupportFrameSpec,
    top_origin: tuple[float, float],
    visible_layer: str,
    center_layer: str,
    annotation_layer: str,
) -> None:
    x_values = (spec.base_hole_edge_x, spec.length - spec.base_hole_edge_x)
    y_values = (spec.base_hole_edge_y, spec.width - spec.base_hole_edge_y)
    radius = spec.base_hole_diameter / 2
    for x in x_values:
        for y in y_values:
            center = (top_origin[0] + x, top_origin[1] + y)
            _circle(ops, center, radius, visible_layer)
            _center_cross(ops, center, max(radius * 1.5, 8.0), center_layer)
    if spec.annotate_dimensions:
        # The source calls out the common mounting-hole diameter once, rather than
        # repeating four identical leaders.
        _dim_diameter(
            ops,
            (top_origin[0] + x_values[0], top_origin[1] + y_values[0]),
            radius,
            28.0,
            annotation_layer,
        )


def _add_flange_detail(
    ops: list[_Op],
    spec: SupportFrameSpec,
    center: tuple[float, float],
    visible_layer: str,
    center_layer: str,
    annotation_layer: str,
    text_layer: str,
) -> None:
    cx, cy = center
    flange_r = spec.flange_diameter / 2
    hole_r = spec.flange_hole_diameter / 2
    _circle(ops, center, flange_r, visible_layer)
    _circle(ops, center, spec.shaft_diameter / 2, visible_layer)
    _center_cross(ops, center, flange_r * 1.25, center_layer)
    for index in range(spec.flange_hole_count):
        angle = math.radians(index * 360.0 / spec.flange_hole_count)
        hole_center = (
            cx + spec.flange_hole_circle_radius * math.cos(angle),
            cy + spec.flange_hole_circle_radius * math.sin(angle),
        )
        _circle(ops, hole_center, hole_r, visible_layer)
    if spec.annotate_dimensions:
        _dim_diameter(ops, center, flange_r, 35.0, annotation_layer)
        _dim_diameter(
            ops,
            (
                cx + spec.flange_hole_circle_radius,
                cy,
            ),
            hole_r,
            26.0,
            annotation_layer,
        )
    _text(ops, (cx - flange_r, cy + flange_r + 55.0), "DETAIL D1", 12.0, text_layer)
    if spec.annotate_dimensions:
        _text(
            ops,
            (cx - flange_r, cy - flange_r - 30.0),
            f"{spec.flange_hole_count}x DIA{spec.flange_hole_diameter:g} THRU",
            7.0,
            text_layer,
        )


def _add_section_detail(
    ops: list[_Op],
    spec: SupportFrameSpec,
    origin: tuple[float, float],
    visible_layer: str,
    section_layer: str,
    annotation_layer: str,
    text_layer: str,
) -> tuple[float, float, float, float]:
    """Add a legible, deliberately simplified A-A section block."""
    x, y = origin
    section_w = 180.0
    base = spec.base_thickness
    bottom = y + base + 78.0
    top = bottom + spec.shaft_diameter
    section_h = top - y + 10.0
    _rect(ops, x, y, section_w, base, section_layer)
    _rect(ops, x + 28.0, y + base, 42.0, 78.0, section_layer)
    _rect(ops, x + 110.0, y + base, 42.0, 78.0, section_layer)
    _rect(ops, x + 32.0, bottom, 116.0, spec.shaft_diameter, visible_layer)
    _rect(ops, x + 56.0, bottom, 68.0, spec.shaft_diameter, section_layer)
    for hatch_x in range(34, 148, 14):
        _line(
            ops,
            (x + hatch_x, bottom),
            (x + min(hatch_x + 38.0, 148.0), top),
            section_layer,
            color="蓝色",
        )
    _line(ops, (x + 20.0, (bottom + top) / 2), (x + 160.0, (bottom + top) / 2), section_layer)
    _text(ops, (x, y + section_h + 28.0), "SECTION A-A", 18.0, text_layer)
    _text(ops, (x, y + section_h + 5.0), "SCHEMATIC", 11.0, text_layer)
    if spec.annotate_dimensions:
        _dim_h(ops, x, x + section_w, y, -42.0, annotation_layer)
        _dim_v(ops, x + section_w + 34.0, y, y + base, 0.0, annotation_layer)
        _text(
            ops,
            (x + section_w / 2 - 25.0, (bottom + top) / 2 + 2.0),
            f"DIA{spec.shaft_diameter:g}",
            14.0,
            annotation_layer,
        )
    return (x, y, x + section_w, y + section_h)


def _add_item_table(
    ops: list[_Op],
    origin: tuple[float, float],
    visible_layer: str,
    text_layer: str,
) -> tuple[float, float, float, float]:
    """Add the compact item/material table visible on the supplied sheet."""
    x, y = origin
    rows = [
        ("1", "BASE PLATE", "1", "STEEL (S355)"),
        ("2", "LEFT COLUMN", "1", "STEEL (S355)"),
        ("3", "RIGHT COLUMN", "1", "STEEL (S355)"),
        ("4", "TOP CROSSBEAM", "1", "STEEL (S355)"),
        ("5", "DIAGONAL GUSSET (R3)", "4", "STEEL (S355)"),
        ("6", "BEARING HOUSING", "2", "CAST IRON"),
        ("7", "EQUIPMENT TRAY (REMOVABLE)", "1", "ALUMINUM"),
        ("8", "MOUNTING FLANGE", "2", "STEEL (S355)"),
        ("9", "DEEP GROOVE BEARING", "2", "STANDARD"),
        ("10", "BEARING CAP", "2", "CAST IRON"),
        ("11", "SHAFT", "1", "STEEL (C45)"),
    ]
    col_widths = (48.0, 270.0, 48.0, 145.0)
    row_h = 24.0
    table_w = sum(col_widths)
    table_h = row_h * (len(rows) + 1)
    _rect(ops, x, y, table_w, table_h, visible_layer)
    cursor = x
    for col_w in col_widths[:-1]:
        cursor += col_w
        _line(ops, (cursor, y), (cursor, y + table_h), visible_layer)
    for row in range(1, len(rows) + 1):
        row_y = y + row * row_h
        _line(ops, (x, row_y), (x + table_w, row_y), visible_layer)
    headers = ("ITEM", "DESCRIPTION", "QTY", "MATERIAL")
    for index, value in enumerate(headers):
        cell_x = x + sum(col_widths[:index]) + 7.0
        _text(ops, (cell_x, y + table_h - 17.0), value, 9.0, text_layer)
    for row_index, values in enumerate(rows):
        cell_y = y + table_h - (row_index + 2) * row_h + 7.0
        for index, value in enumerate(values):
            cell_x = x + sum(col_widths[:index]) + 7.0
            _text(ops, (cell_x, cell_y), value, 8.0, text_layer)
    return (x, y, x + table_w, y + table_h)


def build_support_frame_plan(spec: SupportFrameSpec = SupportFrameSpec()) -> SupportFramePlan:
    """生成一张 MSFA-001 风格的支架总成候选图。"""

    _validate(spec)
    ox, oy = spec.origin
    length, width = spec.length, spec.width
    base_t, height = spec.base_thickness, spec.overall_height
    visible_layer = _layer(spec, "可见线")
    hidden_layer = _layer(spec, "隐藏线")
    center_layer = _layer(spec, "中心线")
    annotation_layer = _layer(spec, "标注")
    text_layer = _layer(spec, "说明")
    section_layer = _layer(spec, "剖面")
    ops: list[_Op] = []

    top_origin = (ox, oy - spec.gap - width)
    right_origin = (ox + length + spec.gap, oy)
    right_x, right_y = right_origin
    shaft_x = ox + (length - spec.shaft_length) / 2
    shaft_y = oy + base_t + spec.shaft_axis_height
    shaft_r = spec.shaft_diameter / 2
    column_top = oy + height - spec.top_beam_thickness
    left_column_x = ox + spec.column_offset
    right_column_x = ox + length - spec.column_offset - spec.column_thickness
    gusset = min(180.0, (column_top - (oy + base_t)) * 0.32)

    # ------------------------------- front view
    _rect(ops, ox, oy, length, base_t, visible_layer)
    _rect(
        ops,
        left_column_x,
        oy + base_t,
        spec.column_thickness,
        column_top - (oy + base_t),
        visible_layer,
    )
    _rect(
        ops,
        right_column_x,
        oy + base_t,
        spec.column_thickness,
        column_top - (oy + base_t),
        visible_layer,
    )
    _rect(
        ops,
        left_column_x,
        column_top,
        length - 2 * spec.column_offset,
        spec.top_beam_thickness,
        visible_layer,
    )
    # Two lower and two upper triangular stiffeners.  Their exact weld profile
    # is intentionally not inferred; the silhouette is useful for review.
    _polyline(
        ops,
        [
            (left_column_x + spec.column_thickness, oy + base_t),
            (left_column_x + gusset, oy + base_t),
            (left_column_x + spec.column_thickness, oy + base_t + gusset),
        ],
        visible_layer,
        closed=True,
    )
    _polyline(
        ops,
        [
            (right_column_x, oy + base_t),
            (right_column_x - gusset, oy + base_t),
            (right_column_x, oy + base_t + gusset),
        ],
        visible_layer,
        closed=True,
    )
    _polyline(
        ops,
        [
            (left_column_x + spec.column_thickness, column_top),
            (left_column_x + gusset, column_top),
            (left_column_x + spec.column_thickness, column_top - gusset),
        ],
        visible_layer,
        closed=True,
    )
    _polyline(
        ops,
        [
            (right_column_x, column_top),
            (right_column_x - gusset, column_top),
            (right_column_x, column_top - gusset),
        ],
        visible_layer,
        closed=True,
    )

    _rect(ops, shaft_x, shaft_y - shaft_r, spec.shaft_length, spec.shaft_diameter, visible_layer)
    bearing_box_w = 70.0
    bearing_box_h = 120.0
    for bearing_x in (shaft_x - bearing_box_w, shaft_x + spec.shaft_length):
        _rect(
            ops,
            bearing_x,
            shaft_y - bearing_box_h / 2,
            bearing_box_w,
            bearing_box_h,
            visible_layer,
        )
        _circle(ops, (bearing_x + bearing_box_w / 2, shaft_y), 48.0, visible_layer)
    tray_x = ox + (length - 360.0) / 2
    tray_y = oy + base_t + 38.0
    _rect(ops, tray_x, tray_y, 360.0, 72.0, visible_layer)
    _rect(ops, tray_x + 135.0, tray_y + 22.0, 90.0, 20.0, visible_layer)
    _center_cross(ops, (ox + length / 2, shaft_y), 34.0, center_layer)
    if spec.annotate_dimensions:
        _dim_h(ops, ox, ox + length, oy, -55.0, annotation_layer)
        _dim_v(ops, ox, oy, oy + height, -75.0, annotation_layer)
        _dim_h(ops, ox, ox + spec.column_offset, oy, -95.0, annotation_layer)
        _dim_h(ops, shaft_x, shaft_x + spec.shaft_length, shaft_y, 90.0, annotation_layer)
        _dim_diameter(ops, (ox + length / 2, shaft_y), shaft_r, 42.0, annotation_layer)
        _text(
            ops,
            (ox + length / 2 - 25.0, shaft_y + 55.0),
            f"DIA{spec.shaft_diameter:g}",
            16.0,
            annotation_layer,
        )
    _text(ops, (ox, oy + height + 45.0), "FRONT VIEW", 22.0, text_layer)

    # -------------------------------- top view
    top_x, top_y = top_origin
    _rect(ops, top_x, top_y, length, width, visible_layer)
    _rect(
        ops,
        top_x + left_column_x - ox,
        top_y + (width - spec.column_depth) / 2,
        spec.column_thickness,
        spec.column_depth,
        visible_layer,
    )
    _rect(
        ops,
        top_x + right_column_x - ox,
        top_y + (width - spec.column_depth) / 2,
        spec.column_thickness,
        spec.column_depth,
        visible_layer,
    )
    _rect(
        ops,
        top_x + spec.column_offset,
        top_y + (width - spec.column_depth) / 2,
        length - 2 * spec.column_offset,
        spec.column_depth,
        hidden_layer,
        color="红色",
    )
    _rect(
        ops,
        top_x + (shaft_x - ox),
        top_y + width / 2 - shaft_r,
        spec.shaft_length,
        spec.shaft_diameter,
        visible_layer,
    )
    for bearing_x in (shaft_x - bearing_box_w, shaft_x + spec.shaft_length):
        _rect(
            ops,
            top_x + bearing_x - ox,
            top_y + width / 2 - bearing_box_h / 2,
            bearing_box_w,
            bearing_box_h,
            visible_layer,
        )
    _rect(ops, top_x + tray_x - ox, top_y + 160.0, 360.0, 330.0, hidden_layer, color="红色")
    _add_mounting_holes(
        ops,
        spec,
        top_origin,
        visible_layer,
        center_layer,
        annotation_layer,
    )
    _center_cross_xy(
        ops,
        (top_x + length / 2, top_y + width / 2),
        length / 2,
        width / 2,
        center_layer,
    )
    if spec.annotate_dimensions:
        _dim_h(ops, top_x, top_x + length, top_y, -55.0, annotation_layer)
        _dim_v(ops, top_x, top_y, top_y + width, -75.0, annotation_layer)
        _dim_v(
            ops,
            top_x + length,
            top_y + spec.base_hole_edge_y,
            top_y + width - spec.base_hole_edge_y,
            55.0,
            annotation_layer,
        )
        _text(
            ops,
            (top_x + length / 2 - 55.0, top_y - 108.0),
            f"4x DIA{spec.base_hole_diameter:g}",
            16.0,
            annotation_layer,
        )
    _text(ops, (top_x, top_y + width + 45.0), "TOP VIEW", 22.0, text_layer)

    # ------------------------------- right side view
    _rect(ops, right_x, right_y, width, base_t, visible_layer)
    frame_x = right_x + (width - spec.column_depth) / 2
    _rect(
        ops,
        frame_x,
        right_y + base_t,
        spec.column_depth,
        column_top - (right_y + base_t),
        visible_layer,
    )
    _rect(
        ops,
        frame_x,
        right_y + height - spec.top_beam_thickness,
        spec.column_depth,
        spec.top_beam_thickness,
        visible_layer,
    )
    _line(
        ops,
        (frame_x, right_y + base_t),
        (frame_x + spec.column_depth * 0.45, right_y + base_t + gusset),
        visible_layer,
    )
    _line(
        ops,
        (frame_x + spec.column_depth, right_y + base_t),
        (frame_x + spec.column_depth * 0.55, right_y + base_t + gusset),
        visible_layer,
    )
    shaft_center_side = (right_x + width / 2, shaft_y)
    _circle(ops, shaft_center_side, shaft_r, visible_layer)
    _circle(ops, shaft_center_side, 48.0, visible_layer)
    _center_cross(ops, shaft_center_side, 75.0, center_layer)
    if spec.annotate_dimensions:
        _dim_h(ops, right_x, right_x + width, right_y, -55.0, annotation_layer)
        _dim_v(ops, right_x + width, right_y, right_y + height, 75.0, annotation_layer)
        _dim_diameter(ops, shaft_center_side, shaft_r, 42.0, annotation_layer)
        _text(
            ops,
            (right_x + width / 2 - 35.0, shaft_y + 55.0),
            f"DIA{spec.shaft_diameter:g}",
            16.0,
            annotation_layer,
        )
    _text(ops, (right_x, right_y + height + 45.0), "RIGHT SIDE VIEW", 22.0, text_layer)

    # -------------------------------- D1 flange detail
    detail_center = (right_x + width + 100.0, right_y + height - 130.0)
    _add_flange_detail(
        ops,
        spec,
        detail_center,
        section_layer,
        center_layer,
        annotation_layer,
        text_layer,
    )

    section_bounds = _add_section_detail(
        ops,
        spec,
        (right_x + width + 180.0, right_y + height - 300.0),
        visible_layer,
        section_layer,
        annotation_layer,
        text_layer,
    )
    table_bounds = _add_item_table(
        ops,
        (right_x + width + 180.0, right_y + 60.0),
        visible_layer,
        text_layer,
    )

    # Title / assumptions block, kept as plain text so the result works in a
    # template-free CAD drawing as well.
    notes_y = top_y - 145.0
    _line(ops, (ox, notes_y + 35.0), (detail_center[0] + spec.flange_diameter, notes_y + 35.0), text_layer)
    _text(ops, (ox, notes_y), "MACHINE SUPPORT FRAME ASSEMBLY  MSFA-001", 22.0, text_layer)
    _text(
        ops,
        (ox, notes_y - 28.0),
        f"UNITS mm   BASE {length:g} x {width:g} x {base_t:g}   OVERALL HEIGHT {height:g}   SHAFT DIA{spec.shaft_diameter:g}",
        12.0,
        text_layer,
    )
    _text(
        ops,
        (ox, notes_y - 48.0),
        "CANDIDATE GEOMETRY - VERIFY BEARING HOUSING, WELDS AND SECTION DETAILS",
        12.0,
        text_layer,
        color="红色",
    )

    all_extents = [
        (ox, oy, ox + length, oy + height),
        (top_x, top_y, top_x + length, top_y + width),
        (right_x, right_y, right_x + width, right_y + height),
        (
            detail_center[0] - spec.flange_diameter / 2,
            detail_center[1] - spec.flange_diameter / 2,
            detail_center[0] + spec.flange_diameter / 2,
            detail_center[1] + spec.flange_diameter / 2,
        ),
        section_bounds,
        table_bounds,
        (ox, notes_y - 60.0, detail_center[0] + spec.flange_diameter, notes_y + 45.0),
    ]
    bbox = {
        "min": [min(extent[0] for extent in all_extents), min(extent[1] for extent in all_extents)],
        "max": [max(extent[2] for extent in all_extents), max(extent[3] for extent in all_extents)],
    }
    warnings = []
    if spec.flange_hole_circle_radius * 2 <= spec.shaft_diameter + spec.flange_hole_diameter:
        warnings.append("D1 孔与轴径轮廓相交或相切，请复核孔距圆和轴径")
    pitch = 2 * spec.flange_hole_circle_radius * math.sin(math.pi / spec.flange_hole_count)
    if pitch <= spec.flange_hole_diameter:
        warnings.append("D1 相邻孔重叠或相切，请复核孔数、孔径和孔距圆")
    if warnings:
        _text(ops, (ox, notes_y - 68.0), "CHECK D1 HOLE CLEARANCES", 12.0, text_layer, color="红色")
        bbox["min"][1] = min(bbox["min"][1], notes_y - 68.0)
    payload = {
        "geometry_warnings": warnings,
        "status": "candidate_preview",
        "result_type": "support_frame_three_view",
        "backend": "native_2d_support_frame",
        "units": "mm",
        "projection": "drawing_layout",
        "views": {
            "front": {"label": "主视图", "origin": [ox, oy], "size": [length, height]},
            "top": {"label": "俯视图", "origin": [top_x, top_y], "size": [length, width]},
            "right": {"label": "右视图", "origin": [right_x, right_y], "size": [width, height]},
            "detail_d1": {
                "label": "D1 法兰细节",
                "origin": [
                    detail_center[0] - spec.flange_diameter / 2,
                    detail_center[1] - spec.flange_diameter / 2,
                ],
                "size": [spec.flange_diameter, spec.flange_diameter],
            },
            "section_a": {
                "label": "A-A 剖面",
                "origin": [section_bounds[0], section_bounds[1]],
                "size": [section_bounds[2] - section_bounds[0], section_bounds[3] - section_bounds[1]],
            },
            "item_table": {
                "label": "明细表",
                "origin": [table_bounds[0], table_bounds[1]],
                "size": [table_bounds[2] - table_bounds[0], table_bounds[3] - table_bounds[1]],
            },
        },
        "dimensions": {
            "overall_length": length,
            "base_width": width,
            "base_thickness": base_t,
            "overall_height": height,
            "shaft_diameter": spec.shaft_diameter,
            "shaft_length": spec.shaft_length,
            "base_mounting_hole_diameter": spec.base_hole_diameter,
            "flange_diameter": spec.flange_diameter,
            "flange_hole_diameter": spec.flange_hole_diameter,
        },
        "features": {
            "base_mounting_holes": 4,
            "columns": 2,
            "top_crossbeam": 1,
            "diagonal_gussets": 4,
            "bearing_housings": 2,
            "shaft": 1,
            "removable_tray": 1,
            "flange_holes": spec.flange_hole_count,
            "section_a": 1,
            "item_table_rows": 11,
        },
        "layers": {
            "visible": visible_layer,
            "hidden": hidden_layer,
            "center": center_layer,
            "annotation": annotation_layer,
            "section": section_layer,
            "text": text_layer,
        },
        "bbox": bbox,
        "assumptions": [
            "立柱、顶梁和斜撑按确认的外形尺寸绘制，焊缝未建模",
            f"轴中心高度按底板上表面以上 {spec.shaft_axis_height:g} mm 处理",
            "轴承座外轮廓使用可审阅的矩形/圆形占位，不代表具体型号",
            f"D1 采用 {spec.flange_hole_count} 个等分孔，法兰孔角度需工程师复核",
            "这是二维候选图，不等同于已验证的 STEP、制造图或强度校核结果",
        ],
        "compliance_verified": False,
    }
    return SupportFramePlan(payload=payload, ops=ops)
