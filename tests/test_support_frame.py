"""MSFA-001 支架图专用二维图纸计划测试。"""

from __future__ import annotations

from collections import Counter

from cad_mcp_odd.support_frame import SupportFrameSpec, build_support_frame_plan


def test_support_frame_plan_contains_views_features_and_detail():
    plan = build_support_frame_plan(SupportFrameSpec())

    assert plan.payload["result_type"] == "support_frame_three_view"
    assert {"front", "top", "right", "detail_d1", "section_a", "item_table"} <= set(plan.payload["views"])
    assert plan.payload["dimensions"]["overall_length"] == 1200.0
    assert plan.payload["dimensions"]["base_width"] == 650.0
    assert plan.payload["features"]["base_mounting_holes"] == 4
    assert plan.payload["features"]["flange_holes"] == 8
    assert plan.payload["features"]["item_table_rows"] == 11

    counts = Counter(op.op for op in plan.ops)
    assert counts["rectangle"] >= 12
    assert counts["circle"] >= 16
    assert counts["dim_rotated"] >= 3
    assert counts["dim_diametric"] >= 2


def test_support_frame_layout_keeps_right_view_on_right_and_top_below():
    plan = build_support_frame_plan(SupportFrameSpec(origin=(100.0, 200.0), gap=180.0))
    front = plan.payload["views"]["front"]["origin"]
    top = plan.payload["views"]["top"]["origin"]
    right = plan.payload["views"]["right"]["origin"]

    assert top[0] == front[0]
    assert top[1] < front[1]
    assert right[0] > front[0] + 1200.0
    assert right[1] == front[1]


def test_support_frame_rejects_invalid_hole_pattern():
    spec = SupportFrameSpec(base_hole_edge_y=10.0)
    try:
        build_support_frame_plan(spec)
    except ValueError as exc:
        assert "安装孔" in str(exc)
    else:  # pragma: no cover - assertion form keeps the message useful
        raise AssertionError("invalid mounting-hole offset must be rejected")


def test_dimension_overrides_change_callouts_and_legend_together():
    spec = SupportFrameSpec(
        length=1500,
        width=900,
        base_thickness=16,
        overall_height=1040,
        flange_hole_count=6,
        shaft_diameter=48,
        shaft_axis_height=153,
        base_hole_diameter=25,
        flange_hole_diameter=12,
    )
    plan = build_support_frame_plan(spec)
    labels = [op.text for op in plan.ops if op.op == "text"]
    assert "6x DIA12 THRU" in labels and "4x DIA25" in labels
    assert not any(old in " ".join(labels) for old in ["DIA60", "1200", "650", "880", "8x DIA18"])
    assert any("1500 x 900 x 16" in s and "1040" in s and "DIA48" in s for s in labels)
    assert any("153 mm" in s for s in plan.payload["assumptions"])


def test_disabled_dimensions_apply_to_details_and_hole_callouts():
    plan = build_support_frame_plan(SupportFrameSpec(annotate_dimensions=False))
    assert not any(op.op.startswith("dim_") for op in plan.ops)
    assert not any(op.op == "text" and "THRU" in op.text for op in plan.ops)


def test_default_d1_interference_surfaces_in_payload_and_drawing_without_silent_resize():
    spec = SupportFrameSpec()
    plan = build_support_frame_plan(spec)
    assert any("轴径" in issue for issue in plan.payload["geometry_warnings"])
    assert any(
        getattr(op, "text", "") == "CHECK D1 HOLE CLEARANCES" and op.color == "红色" for op in plan.ops
    )
    assert spec.flange_hole_circle_radius == 32
