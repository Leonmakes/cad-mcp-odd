"""STEP 到 DXF 投影后端测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from cad_mcp_odd.errors import CadError, ErrorCode
from cad_mcp_odd.step_projection import (
    StepProjectionRequest,
    dxf_backend_available,
    generate_step_projection,
)


def _request(tmp_path: Path, **overrides) -> StepProjectionRequest:
    step_path = tmp_path / "input.step"
    step_path.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    values = {
        "step_path": step_path,
        "output_dir": tmp_path,
        "projection": "first_angle",
        "write_dxf": False,
    }
    values.update(overrides)
    return StepProjectionRequest(**values)


def test_projection_source_plan_is_reproducible(tmp_path):
    result = generate_step_projection(_request(tmp_path))

    assert result["status"] == "source_plan"
    assert result["result_type"] == "step_projection"
    assert result["backend"] == "build123d_to_dxf"
    assert result["views"] == ["front", "top", "right"]
    assert result["dxf_path"].endswith("input.dxf")
    source = Path(result["source_path"]).read_text(encoding="utf-8")
    assert "import_step" in source
    assert "project_to_viewport" in source
    assert "ezdxf" in source


def test_projection_rejects_missing_step_input(tmp_path):
    with pytest.raises(CadError) as exc:
        generate_step_projection(
            StepProjectionRequest(
                step_path=tmp_path / "missing.step",
                output_dir=tmp_path,
                write_dxf=False,
            )
        )

    assert exc.value.code is ErrorCode.IO_ERROR


def test_projection_does_not_overwrite_existing_dxf(tmp_path):
    request = _request(tmp_path)
    dxf_path = tmp_path / "input.dxf"
    dxf_path.write_text("keep", encoding="ascii")

    with pytest.raises(CadError) as exc:
        generate_step_projection(request)

    assert exc.value.code is ErrorCode.IO_ERROR


def test_projection_reports_missing_optional_geometry_backend(tmp_path, monkeypatch):
    monkeypatch.setattr("cad_mcp_odd.step_projection.build123d_available", lambda: False)

    with pytest.raises(CadError) as exc:
        generate_step_projection(_request(tmp_path, write_dxf=True))

    assert exc.value.code is ErrorCode.BACKEND_UNAVAILABLE
    assert Path(exc.value.details["source_path"]).is_file()


def test_projection_generates_real_dxf_when_optional_backend_is_available(tmp_path):
    if not dxf_backend_available():
        pytest.skip("可选 build123d + ezdxf 后端未安装")

    request = _request(tmp_path, write_dxf=True)
    from build123d import Box, export_step

    export_step(Box(40, 30, 10), request.step_path)
    result = generate_step_projection(request)

    assert result["status"] == "generated"
    assert result["validation"]["entity_count"] == 12  # 三个视图各四条可见边，没有重叠虚线
    assert Path(result["dxf_path"]).is_file()


@pytest.mark.parametrize(
    ("projection", "top_center", "side_x"),
    [
        ("first_angle", (7, -29), {-32, -26}),
        ("third_angle", (7, 31), {58, 64}),
    ],
)
def test_drilled_plate_keeps_circular_hole_and_only_four_hidden_edges(
    tmp_path, projection, top_center, side_x
):
    if not dxf_backend_available():
        pytest.skip("可选 build123d + ezdxf 后端未安装")
    import ezdxf
    from build123d import Box, Cylinder, Pos, export_step

    request = _request(tmp_path, write_dxf=True, projection=projection, gap=10)
    part = Pos(20, 15, 5) * Box(40, 30, 10) - Pos(7, 11, 5) * Cylinder(3, 10)
    export_step(part, request.step_path)
    result = generate_step_projection(request)
    entities = list(ezdxf.readfile(result["dxf_path"]).modelspace())
    circles = [e for e in entities if e.dxftype() == "CIRCLE"]
    hidden = [e for e in entities if e.dxf.layer == "STEP-PROJ-HIDDEN"]
    assert len(circles) == 1 and len(hidden) == 4 and len(entities) == 17
    assert tuple(circles[0].dxf.center)[:2] == pytest.approx(top_center, abs=1e-5)
    assert circles[0].dxf.radius == pytest.approx(3)
    assert {round(e.dxf.start.x, 5) for e in hidden} == {4, 10} | side_x
    assert all(abs(e.dxf.start.y - e.dxf.end.y) == pytest.approx(10) for e in hidden)


def test_visible_intervals_win_over_reversed_and_partially_hidden_lines():
    from cad_mcp_odd.projection_program import merged_segments

    result = list(
        merged_segments(
            [
                ((4, 0), (0, 0), False),
                ((2, 0), (6, 0), False),
                ((-1, 0), (9, 0), True),
                ((5, 0), (-1, 0), True),
            ]
        )
    )
    assert result == [((-1, 0), (0, 0), True), ((0, 0), (6, 0), False), ((6, 0), (9, 0), True)]
