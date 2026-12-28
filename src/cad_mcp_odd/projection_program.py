"""Standalone orthographic projection. Rerun with build123d and ezdxf installed."""

from __future__ import annotations

import math
from collections import defaultdict

EPS = 1e-7


def _visible_spans(intervals):
    """Resolve collinear visibility with an endpoint sweep. Visible strokes take priority."""
    events: defaultdict[float, list[int]] = defaultdict(lambda: [0, 0])
    for a, b, hidden in intervals:
        low, high = sorted((round(a, 7), round(b, 7)))
        if high - low <= EPS:
            continue
        events[low][int(hidden)] += 1
        events[high][int(hidden)] -= 1
    counts = [0, 0]
    previous = None
    spans: list[tuple[float, float, bool]] = []
    for end, delta in sorted(events.items()):
        if previous is not None and any(counts):
            hidden = counts[0] == 0
            if spans and spans[-1][2] == hidden and previous - spans[-1][1] <= EPS:
                spans[-1] = (spans[-1][0], end, hidden)
            else:
                spans.append((previous, end, hidden))
        counts[0] += delta[0]
        counts[1] += delta[1]
        previous = end
    return spans


def merged_segments(segments):
    """Group by normalized line direction and signed distance from the view origin."""
    groups = defaultdict(list)
    basis: dict[tuple[float, ...], tuple[float, float, float]] = {}
    for (x, y), (u, v), hidden in segments:
        dx, dy = u - x, v - y
        length = math.hypot(dx, dy)
        if length <= EPS:
            continue
        dx, dy = dx / length, dy / length
        if dx < -1e-10 or (abs(dx) <= 1e-10 and dy < 0):
            dx, dy = -dx, -dy
        distance = dx * y - dy * x
        key = (round(dx, 10), round(dy, 10), round(distance, 7))
        basis.setdefault(key, (dx, dy, distance))
        groups[key].append((dx * x + dy * y, dx * u + dy * v, hidden))
    for key, spans in groups.items():
        dx, dy, distance = basis[key]
        for low, high, hidden in _visible_spans(spans):
            start = (dx * low - dy * distance, dy * low + dx * distance)
            end = (dx * high - dy * distance, dy * high + dx * distance)
            yield start, end, hidden


def _angles(edge):
    """DXF arcs are counterclockwise. Inspect the midpoint to disambiguate direction."""
    if math.isclose(edge.length, math.tau * edge.radius, rel_tol=1e-9):
        return [(0.0, 360.0)]
    center = edge.arc_center

    def angle(t):
        vector = edge.position_at(t) - center
        return math.degrees(math.atan2(vector.Y, vector.X)) % 360.0

    start, mid, end = angle(0), angle(0.5), angle(1)
    if (mid - start) % 360 > (end - start) % 360:
        start, end = end, start
    if start < end:
        return [(start, end)]
    return [(start, 360.0), (0.0, end)]


def _arcs(spans):
    spans = _visible_spans(spans)
    if len(spans) > 1 and spans[0][0] == 0 and spans[-1][1] == 360 and spans[0][2] == spans[-1][2]:
        spans[0] = (spans[-1][0], spans[0][1], spans[0][2])
        spans.pop()
    return spans


def _draw_view(space, part, camera, up, offset, scale, include_hidden, samples):
    from build123d import GeomType

    visible, hidden = part.project_to_viewport(camera, viewport_up=up, look_at=(0, 0, 0))
    segments = []
    circles: defaultdict[tuple[float, ...], list[tuple[float, float, bool]]] = defaultdict(list)
    layers = [{"layer": "STEP-PROJ-VISIBLE"}, {"layer": "STEP-PROJ-HIDDEN"}]

    def point(p):
        return (float(p.X) * scale + offset[0], float(p.Y) * scale + offset[1])

    for invisible, edges in ((False, visible), (True, hidden if include_hidden else [])):
        for edge in edges:
            if edge.geom_type == GeomType.CIRCLE:
                center = point(edge.arc_center)
                key = tuple(round(v, 7) for v in (*center, edge.radius * scale))
                circles[key].extend((a, b, invisible) for a, b in _angles(edge))
                continue
            steps = 1 if edge.geom_type == GeomType.LINE else samples
            prev = point(edge.position_at(0.0))
            for index in range(1, steps + 1):
                following = point(edge.position_at(index / steps))
                segments.append((prev, following, invisible))
                prev = following

    before = len(space)
    for p, q, invisible in merged_segments(segments):
        space.add_line(p, q, dxfattribs=layers[invisible])
    for (x, y, radius), spans in circles.items():
        for start, end, invisible in _arcs(spans):
            if start == 0 and end == 360:
                space.add_circle((x, y), radius, dxfattribs=layers[invisible])
            else:
                space.add_arc((x, y), radius, start, end, dxfattribs=layers[invisible])
    if len(space) == before:
        raise ValueError("Empty view")


def project(input_step, output_dxf, projection, scale, gap, include_hidden, samples):
    import ezdxf
    from build123d import import_step

    part = import_step(input_step)
    bounds = part.bounding_box()
    x, y, z = (v * scale for v in bounds.min)
    width, depth, height = (v * scale for v in bounds.size)
    right_x, top_y = (
        (-gap - depth, -gap - depth) if projection == "first_angle" else (width + gap, height + gap)
    )
    views = (
        ((0, -1, 0), (0, 0, 1), (-x, -z)),
        ((0, 0, 1), (0, 1, 0), (-x, top_y - y)),
        ((1, 0, 0), (0, 0, 1), (right_x - y, -z)),
    )
    doc = ezdxf.new("R2018", setup=True)
    doc.header["$INSUNITS"] = 4
    doc.layers.add("STEP-PROJ-VISIBLE", color=7, linetype="CONTINUOUS")
    doc.layers.add("STEP-PROJ-HIDDEN", color=8, linetype="DASHED")
    for camera, up, offset in views:
        _draw_view(doc.modelspace(), part, camera, up, offset, scale, include_hidden, samples)
    doc.saveas(output_dxf)
    print({"views": ["front", "top", "right"], "entities": len(doc.modelspace())})
