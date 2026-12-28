"""STEP-first 后端测试：不需要 CAD COM。"""

from __future__ import annotations

from pathlib import Path

import pytest

from cad_mcp_odd.errors import CadError, ErrorCode
from cad_mcp_odd.step_backend import (
    StepHole,
    StepModelRequest,
    build123d_available,
    generate_step_model,
)


def _request(tmp_path: Path, **overrides) -> StepModelRequest:
    values = {
        "model_name": "plate",
        "length": 120.0,
        "width": 80.0,
        "thickness": 10.0,
        "holes": (StepHole(x=30.0, y=40.0, diameter=12.0),),
        "output_dir": tmp_path,
        "write_step": False,
    }
    values.update(overrides)
    return StepModelRequest(**values)


def test_source_plan_writes_reproducible_build123d_generator(tmp_path):
    result = generate_step_model(_request(tmp_path))

    assert result["status"] == "source_plan"
    assert result["backend"] == "build123d_step"
    source_path = Path(result["source_path"])
    assert source_path.is_file()
    source = source_path.read_text(encoding="utf-8")
    assert "from build123d import" in source
    assert "LENGTH = 120.0" in source
    assert '"diameter": 12.0' in source


def test_step_write_reports_missing_optional_backend(tmp_path, monkeypatch):
    monkeypatch.setattr("cad_mcp_odd.step_backend.build123d_available", lambda: False)

    with pytest.raises(CadError) as exc:
        generate_step_model(_request(tmp_path, write_step=True))

    assert exc.value.code is ErrorCode.BACKEND_UNAVAILABLE
    assert Path(exc.value.details["source_path"]).is_file()


def test_existing_step_is_not_overwritten_by_default(tmp_path):
    step_path = tmp_path / "plate.step"
    step_path.write_text("keep", encoding="ascii")

    with pytest.raises(CadError) as exc:
        generate_step_model(_request(tmp_path, output_path=step_path))

    assert exc.value.code is ErrorCode.IO_ERROR


def test_build123d_generates_a_real_step_when_optional_backend_is_available(tmp_path):
    if not build123d_available():
        pytest.skip("可选 build123d 后端未安装")

    result = generate_step_model(_request(tmp_path, write_step=True, model_name="plate_with_hole"))

    assert result["status"] == "generated"
    import math

    assert result["validation"]["performed"] is True
    assert result["validation"]["solid_count"] == 1
    assert result["validation"]["volume"] == pytest.approx((120 * 80 - math.pi * 6**2) * 10)
    step_path = Path(result["step_path"])
    assert step_path.is_file()
    assert step_path.stat().st_size > 100
