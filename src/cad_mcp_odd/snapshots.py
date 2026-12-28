"""Read-only, explicitly scoped snapshots. Missing values are never evidence of equality."""

from __future__ import annotations

import hashlib
import json
import math
import threading
import uuid
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .errors import CadError, ErrorCode
from .polyline_widths import read_polyline_details, valid_coordinates

COMMON = {
    "object_name": "ObjectName",
    "layer": "Layer",
    "color": "Color",
    "linetype": "Linetype",
    "linetype_scale": "LinetypeScale",
    "lineweight": "Lineweight",
    "visible": "Visible",
}
LAYER_FIELDS = {
    "color": "Color",
    "linetype": "Linetype",
    "lineweight": "Lineweight",
    "on": "LayerOn",
    "frozen": "Freeze",
    "locked": "Lock",
    "plottable": "Plottable",
}


def _plain(value):
    if value is None:
        raise ValueError("missing/null value")
    if isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite value")
        return value
    if isinstance(value, (list, tuple)):
        if len(value) > 20000:
            raise ValueError("property array exceeds safety limit")
        return [_plain(v) for v in value]
    raise ValueError(f"unsupported property value: {type(value).__name__}")


def _field(obj: Any, prop: str) -> Any:
    """属性可被读取仍可能给出空值、错误类型或退化向量。"""
    value = getattr(obj, prop)
    if prop in {"Handle", "Layer", "Name", "ObjectName", "Linetype"}:
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"empty or invalid {prop}")
    elif prop in {"Visible", "LayerOn", "Freeze", "Lock", "Plottable", "Closed"}:
        if type(value) is not bool:
            raise ValueError(f"expected boolean {prop}")
    elif prop in {"Color", "Lineweight"}:
        if type(value) is not int:
            raise ValueError(f"expected integer {prop}")
    elif prop == "LinetypeScale":
        if type(value) not in (float, int) or not math.isfinite(value) or value <= 0:
            raise ValueError("invalid linetype scale")
    return value


def _true_color(obj: Any) -> tuple[int, int, int, int]:
    color = obj.TrueColor
    values = (color.ColorMethod, color.Red, color.Green, color.Blue)
    if any(type(v) is not int for v in values) or any(not 0 <= v <= 255 for v in values[1:]):
        raise ValueError("invalid TrueColor")
    return values


def snapshot_document(doc, *, sentinels=None, include_bounds=True, max_entities=5000, max_vertices=4096):
    if not 1 <= max_entities <= 10000 or not 1 <= max_vertices <= 10000:
        raise CadError(ErrorCode.INVALID_ARGS, "快照数量限制超出范围")
    sentinels = {k: v.upper() for k, v in (sentinels or {}).items()}
    result: dict[str, Any] = dict(
        schema_version=2,
        read_started_at_utc=datetime.now(UTC).isoformat(),
        scope=dict(
            spaces=["model_space"],
            layers=True,
            include_bounds=include_bounds,
            max_entities=max_entities,
            max_vertices=max_vertices,
            sentinels=sentinels,
        ),
        excluded_scopes=[
            "paper_space",
            "block_definitions",
            "xdata",
            "extension_dictionaries",
            "system_variables",
            "unlisted_entity_properties",
            "unlisted_layer_properties",
        ],
        consistency="non_atomic_read_require_quiet_host",
        entities={},
        layers={},
        counts={},
        gaps=[],
        gap_count=0,
    )
    vertex_budget = 20000

    def gap(path, exc):
        result["gap_count"] += 1
        if len(result["gaps"]) < 1000:
            result["gaps"].append(dict(path=path, error=str(exc)[:300]))

    def read(path, fn):
        try:
            return _plain(fn())
        except Exception as exc:
            gap(path, exc)
            return None

    def number(fn):
        value = fn()
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError("expected finite number")
        return value

    def numbers(fn):
        value = fn()
        if not isinstance(value, (list, tuple)):
            raise ValueError("expected numeric array")
        return [number(lambda v=v: v) for v in value]

    def vector(obj, prop):
        values = numbers(lambda: getattr(obj, prop))
        if len(values) != 3 or (prop == "Normal" and not any(values)):
            raise ValueError(f"invalid 3D vector {prop}")
        return values

    def collection(name, fn, consume):
        try:
            col = fn()
            count = col.Count
            if type(count) is not int or count < 0:
                raise ValueError("invalid collection count")
            result["counts"][name] = count
            if count > max_entities:
                gap(name, f"collection truncated: {count} > {max_entities}")
            for i in range(min(count, max_entities)):
                try:
                    consume(col.Item(i), i)
                except Exception as exc:
                    gap(f"{name}[{i}]", exc)
            if int(col.Count) != count:
                gap(name, "collection changed during snapshot")
        except Exception as exc:
            gap(name, exc)

    def take_entity(e, index):
        nonlocal vertex_budget
        handle = read(f"model_space[{index}].handle", lambda: _field(e, "Handle").upper())
        key = handle or f"@unreadable-{index}"
        prefix = f"entities.{key}"
        info = {"handle": handle}
        for field, prop in COMMON.items():
            info[field] = read(f"{prefix}.{field}", lambda prop=prop: _field(e, prop))
        info["true_color"] = read(f"{prefix}.true_color", lambda: _true_color(e))
        kind = info["object_name"]
        geometry = {}
        if kind in {"AcDbPolyline", "AcDb2dPolyline"}:
            geometry = {"elevation": "Elevation", "normal": "Normal", "thickness": "Thickness"}
            info["closed"] = read(f"{prefix}.closed", lambda: _field(e, "Closed"))
            coords = read(f"{prefix}.coordinates", lambda: numbers(lambda: e.Coordinates))
            stride = 2 if kind == "AcDbPolyline" else 3
            count = limit = 0
            if coords is not None:
                count = len(coords) // stride
                if len(coords) % stride:
                    gap(f"{prefix}.coordinates", "invalid coordinate stride")
                limit = min(count, max_vertices, vertex_budget)
                info["vertex_count"] = count
                info["coordinates"] = coords[: limit * stride]
                if limit != count:
                    gap(f"{prefix}.vertices", "vertex detail truncated")
                vertex_budget -= limit
            evidence = read_polyline_details(
                e,
                vertex_count=count,
                indices=list(range(limit)),
                closed=info["closed"],
                coordinates_complete=valid_coordinates(coords, stride),
            )
            info.update(evidence)
            for error in evidence["polyline_read_errors"]:
                if not error["expected"]:
                    suffix = (
                        error["field"]
                        if error["index"] is None
                        else f"vertex_details.{error['index']}.{error['field']}"
                    )
                    gap(f"{prefix}.{suffix}", error["error"])
        elif kind == "AcDbLine":
            geometry = {
                "start": "StartPoint",
                "end": "EndPoint",
                "normal": "Normal",
                "thickness": "Thickness",
            }
        elif kind == "AcDbCircle":
            geometry = {"center": "Center", "radius": "Radius", "normal": "Normal", "thickness": "Thickness"}
        elif kind == "AcDbBlockReference":
            geometry = {
                "name": "Name",
                "position": "InsertionPoint",
                "rotation": "Rotation",
                "x_scale": "XScaleFactor",
                "y_scale": "YScaleFactor",
                "z_scale": "ZScaleFactor",
            }
            gap(
                f"{prefix}.block_content",
                "block attributes/dynamic properties/definition outside captured geometry scope",
            )
        else:
            gap(f"{prefix}.geometry", f"unsupported geometry type: {kind}")
        for field, prop in geometry.items():
            if field in {
                "constant_width",
                "elevation",
                "thickness",
                "radius",
                "rotation",
                "x_scale",
                "y_scale",
                "z_scale",
            }:
                info[field] = read(f"{prefix}.{field}", lambda prop=prop: number(lambda: getattr(e, prop)))
            elif field in {"normal", "start", "end", "center", "position"}:
                info[field] = read(f"{prefix}.{field}", lambda prop=prop: vector(e, prop))
            else:
                info[field] = read(f"{prefix}.{field}", lambda prop=prop: _field(e, prop))
        if include_bounds:
            bounds = read(f"{prefix}.bounds", lambda: e.GetBoundingBox())
            if bounds is not None and (
                not isinstance(bounds, list)
                or len(bounds) != 2
                or any(
                    not isinstance(p, list)
                    or len(p) != 3
                    or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in p)
                    for p in bounds
                )
            ):
                gap(f"{prefix}.bounds", "invalid bounding box shape")
                bounds = None
            info["bounds"] = dict(status="read" if bounds is not None else "unavailable", value=bounds)
        if key in result["entities"]:
            gap(prefix, "duplicate handle")
        result["entities"][key] = info

    def take_layer(layer, index):
        name = read(f"layers[{index}].name", lambda: _field(layer, "Name"))
        key = name if isinstance(name, str) else f"@unreadable-{index}"
        info = {"name": name}
        for field, prop in LAYER_FIELDS.items():
            info[field] = read(f"layers.{key}.{field}", lambda prop=prop: _field(layer, prop))
        info["true_color"] = read(f"layers.{key}.true_color", lambda: _true_color(layer))
        if key in result["layers"]:
            gap(f"layers.{key}", "duplicate layer name")
        result["layers"][key] = info

    collection("model_space", lambda: doc.ModelSpace, take_entity)
    collection("layers", lambda: doc.Layers, take_layer)
    for name, handle in sentinels.items():
        if handle not in result["entities"]:
            gap(f"sentinels.{name}", f"handle {handle} not captured in model space")
    result["captured_counts"] = dict(model_space=len(result["entities"]), layers=len(result["layers"]))
    result["capture_complete"] = result["gap_count"] == 0
    result["read_finished_at_utc"] = datetime.now(UTC).isoformat()
    return result


def compare_snapshots(before, after, *, tolerance=0.0, max_changes=200):
    if (
        not before.get("document_key")
        or before.get("document_key") != after.get("document_key")
        or before.get("schema_version") != after.get("schema_version")
        or before.get("scope") != after.get("scope")
    ):
        raise CadError(ErrorCode.INVALID_ARGS, "只能比较相同已验证文档来源、相同版本及相同范围的快照")
    if not math.isfinite(tolerance) or not 0 <= tolerance <= 0.01 or not 1 <= max_changes <= 1000:
        raise CadError(ErrorCode.INVALID_ARGS, "差异参数超出范围")
    changes: list[dict[str, Any]] = []
    count = 0
    values_truncated = False

    def limited(value):
        nonlocal values_truncated
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True).encode("utf-8")
        if len(raw) > 2048:
            values_truncated = True
            return dict(
                value_truncated=True,
                sha256=hashlib.sha256(raw).hexdigest(),
                serialized_bytes=len(raw),
                note="完整值见已校验的快照文件",
            )
        return deepcopy(value)

    def changed(path, a, b, kind="changed"):
        nonlocal count
        count += 1
        if len(changes) < max_changes:
            changes.append(dict(path=path, kind=kind, before=limited(a), after=limited(b)))

    def walk(path, a, b):
        if isinstance(a, dict) and isinstance(b, dict):
            for key in sorted(a.keys() | b.keys()):
                p = f"{path}.{key}" if path else key
                if key not in a:
                    changed(p, None, b[key], "added")
                elif key not in b:
                    changed(p, a[key], None, "removed")
                else:
                    walk(p, a[key], b[key])
        elif isinstance(a, list) and isinstance(b, list):
            if len(a) != len(b):
                changed(path, a, b)
            else:
                for i, (x, y) in enumerate(zip(a, b, strict=True)):
                    walk(f"{path}[{i}]", x, y)
        elif (
            isinstance(a, (float, int))
            and not isinstance(a, bool)
            and isinstance(b, (float, int))
            and not isinstance(b, bool)
        ):
            if not math.isclose(a, b, rel_tol=0, abs_tol=tolerance):
                changed(path, a, b)
        elif type(a) is not type(b) or a != b:
            changed(path, a, b)

    for section in ("entities", "layers", "counts"):
        walk(section, before.get(section), after.get(section))
    complete = before.get("capture_complete") is True and after.get("capture_complete") is True
    return dict(
        status=("changed" if count else "equal") if complete else "incomplete",
        no_changes_in_captured_scope=(count == 0) if complete else None,
        observed_change_count=count,
        changes=changes,
        changes_truncated=count > len(changes),
        values_truncated=values_truncated,
        before_gap_count=before.get("gap_count"),
        after_gap_count=after.get("gap_count"),
        excluded_scopes=before.get("excluded_scopes", []),
        tolerance=tolerance,
        whole_drawing_verified=False,
    )


class SnapshotStore:
    """Only internally registered artifacts are comparable; reject edited evidence."""

    def __init__(self, output_dir, session_id):
        self.directory = Path(output_dir) / "drawing-snapshots" / session_id
        self.artifacts = {}
        self._lock = threading.RLock()

    def save(self, payload):
        with self._lock:
            if len(self.artifacts) >= 256:
                raise CadError(ErrorCode.IO_ERROR, "本会话已保存 256 个快照，请归档后建立新测试会话")
            snapshot_id = uuid.uuid4().hex
            payload = {
                **payload,
                "snapshot_id": snapshot_id,
                "captured_at_utc": datetime.now(UTC).isoformat(),
            }
            raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, allow_nan=False).encode("utf-8")
            if len(raw) > 20 * 1024 * 1024:
                raise CadError(
                    ErrorCode.IO_ERROR, "快照超过 20 MiB，请缩小数量上限；不能将截断快照用于全量验收"
                )
            self.directory.mkdir(parents=True, exist_ok=True)
            path = self.directory / f"{snapshot_id}.json"
            with path.open("xb") as stream:
                stream.write(raw)
            digest = hashlib.sha256(raw).hexdigest()
            self.artifacts[snapshot_id] = (path, digest)
            return {k: v for k, v in payload.items() if k not in {"entities", "layers"}} | {
                "path": str(path.resolve()),
                "sha256": digest,
                "whole_drawing_verified": False,
            }

    def load(self, snapshot_id):
        with self._lock:
            if snapshot_id not in self.artifacts:
                raise CadError(ErrorCode.INVALID_ARGS, "快照 ID 不在当前 MCP 会话中；不接受任意文件路径")
            path, digest = self.artifacts[snapshot_id]
        try:
            with path.open("rb") as stream:
                raw = stream.read(20 * 1024 * 1024 + 1)
        except OSError as exc:
            raise CadError(ErrorCode.IO_ERROR, f"快照文件无法读取：{path}") from exc
        if hashlib.sha256(raw).hexdigest() != digest:
            raise CadError(ErrorCode.IO_ERROR, "快照文件已变化，拒绝比较被修改的证据")
        return json.loads(raw)

    def compare(self, before_id, after_id, **kwargs):
        result = compare_snapshots(self.load(before_id), self.load(after_id), **kwargs)
        return {**result, "before_id": before_id, "after_id": after_id}
