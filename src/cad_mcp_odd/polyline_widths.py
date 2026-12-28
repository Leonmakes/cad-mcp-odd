"""Shared, conservative width evidence for entity queries and snapshots.

No writes, retries, text-only exception inference, or precision rounding here.
"""

from __future__ import annotations

import math


def valid_coordinates(coords, stride):
    return (
        isinstance(coords, (list, tuple))
        and len(coords) >= stride * 2
        and len(coords) % stride == 0
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in coords)
    )


def _number(value, *, width=False):
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or (width and value < 0)
    ):
        raise ValueError("expected finite non-negative width" if width else "expected finite number")
    return value


def _error(field, index, exc):
    result = dict(field=field, index=index, error=str(exc), expected=False)
    hresult = getattr(exc, "hresult", None)
    if isinstance(hresult, int):
        result["hresult"] = hresult
    details = getattr(exc, "excepinfo", None)
    if isinstance(details, (list, tuple)) and len(details) == 6:
        result.update(source=str(details[1] or ""), description=str(details[2] or ""))
        if isinstance(details[5], int):
            result["scode"] = details[5]
    return result


def _invalid_input(error):
    # Only recognize structured host exceptions, never a substring in an arbitrary error.
    # Unknown language/vendor/exception shapes remain gaps. Numeric code alone is not enough.
    return (
        error is not None
        and error.get("hresult") == -2147352567
        and error.get("source", "").casefold().startswith("autocad.")
        and error.get("description", "").strip().rstrip("。. ").casefold()
        in {"invalid input", "输入无效", "無效的輸入"}
        and isinstance(error.get("scode"), int)
        and error["scode"] != 0
    )


def read_polyline_details(entity, *, vertex_count, indices, closed, coordinates_complete):
    errors = []

    def read(field, fn, index=None, width=False):
        try:
            return _number(fn(), width=width)
        except Exception as exc:
            errors.append(_error(field, index, exc))
            return None

    constant = read("constant_width", lambda: entity.ConstantWidth, width=True)
    constant_error = errors[0] if errors else None
    details = []
    for index in indices:
        try:
            widths = entity.GetWidth(index)
            if not isinstance(widths, (list, tuple)) or len(widths) != 2:
                raise ValueError("GetWidth must return two values")
        except Exception as exc:
            errors.append(_error("widths", index, exc))
            widths = (None, None)
        details.append(
            dict(
                index=index,
                start_width=read("start_width", lambda pair=widths: pair[0], index, width=True),
                end_width=read("end_width", lambda pair=widths: pair[1], index, width=True),
                bulge=read("bulge", lambda i=index: entity.GetBulge(i), index),
            )
        )

    topology_known = coordinates_complete and isinstance(closed, bool) and vertex_count >= 2
    all_vertices = list(indices) == list(range(vertex_count))
    widths_complete = (
        topology_known
        and all_vertices
        and all(d["start_width"] is not None and d["end_width"] is not None for d in details)
    )
    status = "unknown"
    segment_count = vertex_count if closed is True else max(0, vertex_count - 1)
    if widths_complete:
        values = [d[k] for d in details[:segment_count] for k in ("start_width", "end_width")]
        uniform = len(set(values)) == 1
        if constant is not None and uniform and all(v == constant for v in values):
            status = "uniform"
        elif (
            constant is None and not uniform and constant_error is not None and _invalid_input(constant_error)
        ):
            status = "non_uniform"
            constant_error["expected"] = True
            constant_error["classification"] = "not_applicable_non_uniform"
    if status == "unknown":
        errors.append(
            dict(
                field="width_status",
                index=None,
                expected=False,
                error="incomplete or inconsistent host/segment width evidence",
            )
        )
    complete = status != "unknown" and not any(not e["expected"] for e in errors)
    return dict(
        constant_width=constant,
        width_status=status,
        width_details_complete=status != "unknown",
        vertex_details=details,
        polyline_read_errors=errors,
        polyline_details_complete=complete,
    )
