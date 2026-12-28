"""显式构件装配体 STEP 后端测试。"""

from __future__ import annotations

from pathlib import Path

import pytest

from cad_mcp_odd.assembly_backend import (
    AssemblyBox,
    AssemblyCylinder,
    AssemblyRequest,
    generate_assembly_step,
)
from cad_mcp_odd.errors import CadError, ErrorCode


def _request(tmp_path: Path, **overrides) -> AssemblyRequest:
    values = {
        "assembly_name": "support_frame",
        "components": (
            AssemblyBox(
                name="base_plate",
                length=1200.0,
                width=650.0,
                height=12.0,
                origin=(0.0, 0.0, 0.0),
            ),
            AssemblyCylinder(
                name="shaft",
                radius=30.0,
                height=490.0,
                origin=(600.0, 80.0, 180.0),
            ),
        ),
        "output_dir": tmp_path,
        "write_step": False,
    }
    values.update(overrides)
    return AssemblyRequest(**values)


def test_assembly_source_plan_contains_explicit_named_components(tmp_path):
    result = generate_assembly_step(_request(tmp_path))

    assert result["status"] == "source_plan"
    assert result["backend"] == "build123d_step"
    assert result["features"]["components"] == 2
    assert [item["name"] for item in result["component_manifest"]] == [
        "base_plate",
        "shaft",
    ]
    source = Path(result["source_path"]).read_text(encoding="utf-8")
    assert "Compound" in source
    assert "base_plate" in source
    assert "shaft" in source


def test_cylinder_axis_is_explicit_in_manifest_and_source(tmp_path):
    result = generate_assembly_step(
        _request(
            tmp_path,
            components=(
                AssemblyCylinder(
                    name="horizontal_shaft",
                    radius=30,
                    height=490,
                    origin=(355, 325, 192),
                    axis="x",
                ),
            ),
        )
    )

    assert result["component_manifest"][0]["axis"] == "x"
    source = Path(result["source_path"]).read_text(encoding="utf-8")
    assert "Rot(0, 90, 0.0)" in source


def test_assembly_rejects_duplicate_component_names(tmp_path):
    box = AssemblyBox(name="same", length=10, width=10, height=10, origin=(0, 0, 0))
    with pytest.raises(CadError) as exc:
        generate_assembly_step(_request(tmp_path, components=(box, box)))

    assert exc.value.code is ErrorCode.INVALID_ARGS


def test_real_assembly_round_trip_reports_both_solids(tmp_path):
    from cad_mcp_odd.step_backend import build123d_available

    if not build123d_available():
        pytest.skip("可选 build123d 后端未安装")
    result = generate_assembly_step(_request(tmp_path, write_step=True))
    assert result["status"] == "generated"
    assert result["validation"]["solid_count"] == 2
    assert result["validation"]["volume"] > 0
    assert str(tmp_path).replace(chr(92), chr(92) * 2) in Path(result["source_path"]).read_text("utf-8")


def test_rotation_z_is_applied_after_orienting_a_horizontal_shaft(tmp_path):
    from cad_mcp_odd.step_backend import build123d_available

    if not build123d_available():
        pytest.skip("可选 build123d 后端未安装")
    from build123d import import_step

    component = AssemblyCylinder("shaft", 2, 30, (0, 0, 0), axis="x", rotation_z=90)
    result = generate_assembly_step(_request(tmp_path, write_step=True, components=(component,)))
    bounds = import_step(result["step_path"]).bounding_box()
    assert tuple(bounds.size) == pytest.approx((4, 30, 4), abs=1e-5)
    assert tuple(bounds.min) == pytest.approx((-2, 0, -2), abs=1e-5)
