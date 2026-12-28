"""机械构件三视图接口测试 —— 纯几何规划，不需要 CAD。"""

from __future__ import annotations

import pytest

from cad_mcp_odd.mechanical import HoleSpec, PartSpec, build_three_view_plan


def test_three_view_plan_returns_aligned_views_and_hole_feature():
    plan = build_three_view_plan(
        PartSpec(
            length=120.0,
            width=80.0,
            thickness=10.0,
            holes=(HoleSpec(x=30.0, y=40.0, diameter=12.0),),
            projection="third_angle",
        )
    )

    assert plan.payload["status"] == "candidate_preview"
    assert plan.payload["backend"] == "native_2d_projection"
    assert set(plan.payload["views"]) == {"front", "top", "right"}
    assert plan.payload["features"]["through_holes"] == 1
    assert plan.payload["projection"] == "third_angle"
    assert plan.payload["views"]["front"]["size"] == [120.0, 10.0]
    assert plan.payload["views"]["top"]["size"] == [120.0, 80.0]
    assert plan.payload["views"]["right"]["size"] == [80.0, 10.0]
    assert plan.ops


def test_first_angle_places_top_and_right_views_on_conventional_sides():
    plan = build_three_view_plan(PartSpec(length=100.0, width=60.0, thickness=8.0, projection="first_angle"))
    front = plan.payload["views"]["front"]["origin"]
    top = plan.payload["views"]["top"]["origin"]
    right = plan.payload["views"]["right"]["origin"]

    assert top[1] < front[1]
    assert right[0] < front[0]


def test_drawing_layout_matches_source_sheet_with_right_view_on_right():
    """The source MSFA sheet uses a custom hybrid layout, not a pure angle method."""
    plan = build_three_view_plan(
        PartSpec(
            length=1200.0,
            width=650.0,
            thickness=12.0,
            projection="drawing_layout",
            gap=80.0,
        )
    )

    front = plan.payload["views"]["front"]["origin"]
    top = plan.payload["views"]["top"]["origin"]
    right = plan.payload["views"]["right"]["origin"]

    assert top[0] == front[0]
    assert top[1] < front[1]
    assert right[0] > front[0] + 1200.0
    assert right[1] == front[1]


def test_hole_outside_part_is_rejected_before_cad():
    with pytest.raises(ValueError, match="孔位必须完全落在构件范围内"):
        build_three_view_plan(
            PartSpec(
                length=100.0,
                width=60.0,
                thickness=8.0,
                holes=(HoleSpec(x=2.0, y=30.0, diameter=10.0),),
            )
        )


@pytest.mark.parametrize("projection", ["first_angle", "third_angle", "drawing_layout"])
def test_right_hidden_lines_are_centered_on_projected_hole_and_span_thickness(projection):
    spec = PartSpec(
        length=120,
        width=80,
        thickness=10,
        holes=(HoleSpec(30, 41, 12),),
        projection=projection,
        origin=(17, -9),
    )
    plan = build_three_view_plan(spec)
    x, y = plan.payload["views"]["right"]["origin"]
    hidden = [op for op in plan.ops if op.op == "line" and op.layer.endswith("隐藏线")]
    for position in (x + 41 - 6, x + 41 + 6):
        assert any(op.start == [position, y] and op.end == [position, y + 10] for op in hidden)
