"""把 COM 实体翻译成结构化字典 —— 让模型能"读"图，而不只是"写"图。

参考实现只有 `list_entities()`，返回的是它**自己这次会话里画过**的东西；
对一张已存在的 DWG 它什么也读不出来。要让 AI 在存量图纸上干活，必须能把图元
的几何和属性以结构化形式取出来。

本模块的所有函数都要在 STA 工作线程上执行。
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable
from typing import Any

from .polyline_widths import read_polyline_details, valid_coordinates

logger = logging.getLogger(__name__)

#: 一次最多导出多少个顶点，防止把一条上万点的多段线整个塞进模型上下文
MAX_VERTICES = 64


def _pt(value: Any) -> list[float] | None:
    """COM 点（tuple/VARIANT）-> [x, y, z]。"""
    try:
        coords = [round(float(v), 6) for v in value]
    except (TypeError, ValueError):
        return None
    while len(coords) < 3:
        coords.append(0.0)
    return coords[:3]


def _num(value: Any, digits: int = 6) -> float | None:
    try:
        return round(float(value), digits)
    except (TypeError, ValueError):
        return None


def _deg(radians: Any) -> float | None:
    value = _num(radians, 12)
    return None if value is None else round(math.degrees(value), 4)


def _flat_to_points(flat: Any, stride: int) -> list[list[float]]:
    """LWPolyline 的 Coordinates 是扁平数组，按 stride 切成点。"""
    try:
        values = [float(v) for v in flat]
    except (TypeError, ValueError):
        return []
    return [
        [round(values[i], 6), round(values[i + 1], 6)]
        if stride == 2
        else [round(values[i], 6), round(values[i + 1], 6), round(values[i + 2], 6)]
        for i in range(0, len(values) - stride + 1, stride)
    ]


def _get(entity: Any, prop: str, default: Any = None) -> Any:
    try:
        return getattr(entity, prop)
    except Exception:  # noqa: BLE001 - 不同实体/不同 CAD 版本属性差异很大
        return default


# --------------------------------------------------------------------------
# 各类实体的几何提取
# --------------------------------------------------------------------------
def _line(e: Any) -> dict[str, Any]:
    return {
        "start": _pt(_get(e, "StartPoint")),
        "end": _pt(_get(e, "EndPoint")),
        "length": _num(_get(e, "Length")),
        "angle": _deg(_get(e, "Angle")),
    }


def _circle(e: Any) -> dict[str, Any]:
    return {
        "center": _pt(_get(e, "Center")),
        "radius": _num(_get(e, "Radius")),
        "diameter": _num(_get(e, "Diameter")),
        "area": _num(_get(e, "Area"), 4),
    }


def _arc(e: Any) -> dict[str, Any]:
    return {
        "center": _pt(_get(e, "Center")),
        "radius": _num(_get(e, "Radius")),
        "start_angle": _deg(_get(e, "StartAngle")),
        "end_angle": _deg(_get(e, "EndAngle")),
        "total_angle": _deg(_get(e, "TotalAngle")),
        "arc_length": _num(_get(e, "ArcLength")),
        "start": _pt(_get(e, "StartPoint")),
        "end": _pt(_get(e, "EndPoint")),
    }


def _lwpolyline(e: Any) -> dict[str, Any]:
    coords = _get(e, "Coordinates", [])
    points = _flat_to_points(coords, 2)
    return _polyline_common(e, points, coordinates_complete=valid_coordinates(coords, 2))


def _polyline(e: Any) -> dict[str, Any]:
    coords = _get(e, "Coordinates", [])
    points = _flat_to_points(coords, 3)
    return _polyline_common(e, points, coordinates_complete=valid_coordinates(coords, 3))


def _polyline_common(e: Any, points: list[list[float]], *, coordinates_complete=False) -> dict[str, Any]:
    info: dict[str, Any] = {
        "closed": _get(e, "Closed"),
        "vertex_count": len(points),
        "length": _num(_get(e, "Length")),
        "area": _num(_get(e, "Area"), 4),
    }
    indices = list(range(len(points)))
    if len(points) > MAX_VERTICES:
        # 顶点太多就只给首尾，避免撑爆上下文；需要全量时单独查这一个实体
        info["vertices"] = points[: MAX_VERTICES // 2] + points[-MAX_VERTICES // 2 :]
        info["vertices_truncated"] = True
        indices = indices[: MAX_VERTICES // 2] + indices[-MAX_VERTICES // 2 :]
    else:
        info["vertices"] = points
    # 3D polylines have neither 2D widths nor bulges.
    if _get(e, "ObjectName") == "AcDb3dPolyline":
        return info
    info.update(
        read_polyline_details(
            e,
            vertex_count=len(points),
            indices=indices,
            closed=info["closed"],
            coordinates_complete=coordinates_complete,
        )
    )
    return info


def _text(e: Any) -> dict[str, Any]:
    return {
        "text": _get(e, "TextString"),
        "position": _pt(_get(e, "InsertionPoint")),
        "height": _num(_get(e, "Height")),
        "rotation": _deg(_get(e, "Rotation")),
        "style": _get(e, "StyleName"),
    }


def _mtext(e: Any) -> dict[str, Any]:
    return {
        "text": _get(e, "TextString"),
        "position": _pt(_get(e, "InsertionPoint")),
        "height": _num(_get(e, "Height")),
        "width": _num(_get(e, "Width")),
        "rotation": _deg(_get(e, "Rotation")),
        "style": _get(e, "StyleName"),
    }


def _ellipse(e: Any) -> dict[str, Any]:
    return {
        "center": _pt(_get(e, "Center")),
        "major_axis": _pt(_get(e, "MajorAxis")),
        "major_radius": _num(_get(e, "MajorRadius")),
        "minor_radius": _num(_get(e, "MinorRadius")),
        "rotation": _deg(_get(e, "Rotation")),
        "area": _num(_get(e, "Area"), 4),
    }


def _block_ref(e: Any) -> dict[str, Any]:
    return {
        "block_name": _get(e, "Name"),
        "position": _pt(_get(e, "InsertionPoint")),
        "scale": [
            _num(_get(e, "XScaleFactor")),
            _num(_get(e, "YScaleFactor")),
            _num(_get(e, "ZScaleFactor")),
        ],
        "rotation": _deg(_get(e, "Rotation")),
    }


def _dimension(e: Any) -> dict[str, Any]:
    return {
        "measurement": _num(_get(e, "Measurement")),
        "text_override": _get(e, "TextOverride"),
        "style": _get(e, "StyleName"),
        "text_position": _pt(_get(e, "TextPosition")),
    }


def _hatch(e: Any) -> dict[str, Any]:
    return {
        "pattern": _get(e, "PatternName"),
        "area": _num(_get(e, "Area"), 4),
        "loops": _get(e, "NumberOfLoops"),
    }


def _point(e: Any) -> dict[str, Any]:
    return {"position": _pt(_get(e, "Coordinates"))}


def _spline(e: Any) -> dict[str, Any]:
    return {
        "closed": bool(_get(e, "Closed", False)),
        "degree": _get(e, "Degree"),
        "control_points": len(_flat_to_points(_get(e, "ControlPoints", []), 3)),
        "area": _num(_get(e, "Area"), 4),
    }


#: ObjectName -> 几何提取函数。AutoCAD 的 ObjectName 形如 "AcDbLine"。
_EXTRACTORS: dict[str, Callable[[Any], dict[str, Any]]] = {
    "AcDbLine": _line,
    "AcDbCircle": _circle,
    "AcDbArc": _arc,
    "AcDbPolyline": _lwpolyline,
    "AcDb2dPolyline": _polyline,
    "AcDb3dPolyline": _polyline,
    "AcDbText": _text,
    "AcDbMText": _mtext,
    "AcDbEllipse": _ellipse,
    "AcDbBlockReference": _block_ref,
    "AcDbPoint": _point,
    "AcDbSpline": _spline,
    "AcDbHatch": _hatch,
    "AcDbAlignedDimension": _dimension,
    "AcDbRotatedDimension": _dimension,
    "AcDbRadialDimension": _dimension,
    "AcDbDiametricDimension": _dimension,
    "AcDb3PointAngularDimension": _dimension,
    "AcDb2LineAngularDimension": _dimension,
    "AcDbOrdinateDimension": _dimension,
}

#: 友好的短类型名，模型用它做筛选比 "AcDbPolyline" 直观
_FRIENDLY: dict[str, str] = {
    "AcDbLine": "line",
    "AcDbCircle": "circle",
    "AcDbArc": "arc",
    "AcDbPolyline": "polyline",
    "AcDb2dPolyline": "polyline",
    "AcDb3dPolyline": "polyline3d",
    "AcDbText": "text",
    "AcDbMText": "mtext",
    "AcDbEllipse": "ellipse",
    "AcDbBlockReference": "block",
    "AcDbPoint": "point",
    "AcDbSpline": "spline",
    "AcDbHatch": "hatch",
    "AcDbAlignedDimension": "dimension",
    "AcDbRotatedDimension": "dimension",
    "AcDbRadialDimension": "dimension",
    "AcDbDiametricDimension": "dimension",
    "AcDb3PointAngularDimension": "dimension",
    "AcDb2LineAngularDimension": "dimension",
    "AcDbOrdinateDimension": "dimension",
}


def friendly_type(object_name: str) -> str:
    """AcDbXxx -> 短类型名。未知类型退化成去掉 AcDb 前缀的小写形式。"""
    if object_name in _FRIENDLY:
        return _FRIENDLY[object_name]
    stripped = object_name[4:] if object_name.startswith("AcDb") else object_name
    return stripped.lower() or "unknown"


def bounding_box(entity: Any) -> dict[str, list[float]] | None:
    """实体包围盒。GetBoundingBox 走出参，部分实体（如空块）会失败。"""
    try:
        lo, hi = entity.GetBoundingBox()
    except Exception:  # noqa: BLE001
        return None
    low, high = _pt(lo), _pt(hi)
    if low is None or high is None:
        return None
    return {"min": low, "max": high}


def describe(
    entity: Any,
    *,
    geometry: bool = True,
    bbox: bool = False,
    object_name: str | None = None,
    layer: str | None = None,
) -> dict[str, Any]:
    """把一个实体描述成结构化字典。

    Args:
        entity: COM 实体对象
        geometry: 是否提取类型专属的几何信息
        bbox: 是否附带包围盒（每个实体多一次 COM 调用，批量查询时默认关掉）
    """
    if object_name is None:
        object_name = _get(entity, "ObjectName", "") or ""
    info: dict[str, Any] = {
        "handle": _get(entity, "Handle"),
        "type": friendly_type(object_name),
        "object_name": object_name,
        "layer": _get(entity, "Layer") if layer is None else layer,
    }

    color = _get(entity, "Color")
    if color is not None:
        info["color"] = color
    linetype = _get(entity, "Linetype")
    if linetype:
        info["linetype"] = linetype

    if geometry:
        extractor = _EXTRACTORS.get(object_name)
        if extractor is not None:
            try:
                info.update(
                    {k: v for k, v in extractor(entity).items() if v is not None or k == "constant_width"}
                )
            except Exception as exc:  # noqa: BLE001 - 单个实体读失败不该中断整批查询
                logger.debug("提取 %s 几何失败: %s", object_name, exc)
                info["geometry_error"] = str(exc)

    if bbox:
        box = bounding_box(entity)
        if box:
            info["bbox"] = box

    return info
