"""Offline output contract shared by modelling and publishing tools."""

import subprocess
from pathlib import Path

import pytest

from cad_mcp_odd import assembly_backend, step_backend, step_projection
from cad_mcp_odd.errors import CadError, ErrorCode
from cad_mcp_odd.outputs import output_path, staged_output


@pytest.mark.parametrize("kind", ["plate", "assembly", "projection"])
@pytest.mark.parametrize("effect", ["no_file", "failure", "timeout"])
def test_failed_generation_preserves_prior_model_and_source(kind, effect, monkeypatch, tmp_path):
    monkeypatch.setattr(assembly_backend, "build123d_available", lambda: True)
    monkeypatch.setattr(step_backend, "build123d_available", lambda: True)
    monkeypatch.setattr(step_projection, "build123d_available", lambda: True)
    monkeypatch.setattr(step_projection, "ezdxf_available", lambda: True)

    def run(args, **kwargs):
        if effect == "timeout":
            raise subprocess.TimeoutExpired(args, timeout=2)
        return subprocess.CompletedProcess(args, 1 if effect == "failure" else 0, "", "diagnostic")

    monkeypatch.setattr(subprocess, "run", run)
    target = tmp_path / ("demo.dxf" if kind == "projection" else "demo.step")
    source = Path(str(target) + ".py")
    target.write_bytes(b"old content" * 20)
    source.write_bytes(b"old source")
    options = dict(output_dir=tmp_path, output_path=target, overwrite=True, validate=False)
    with pytest.raises(CadError) as exc:
        if kind == "projection":
            step = tmp_path / "input.step"
            step.write_bytes(b"fixture")
            step_projection.generate_step_projection(step_projection.StepProjectionRequest(step, **options))
        elif kind == "plate":
            step_backend.generate_step_model(step_backend.StepModelRequest("demo", 20, 10, 1, (), **options))
        else:
            box = assembly_backend.AssemblyBox("frame", 1, 2, 3, (0, 0, 0))
            assembly_backend.generate_assembly_step(
                assembly_backend.AssemblyRequest("demo", (box,), **options)
            )

    assert exc.value.code in {ErrorCode.MODEL_VALIDATION_FAILED, ErrorCode.MODEL_GENERATION_FAILED}
    assert target.read_bytes() == b"old content" * 20
    assert source.read_bytes() == b"old source"
    assert not list(tmp_path.glob(".cad-mcp-*"))


def test_exclusive_publish_is_safe_if_another_writer_wins_the_race(tmp_path):
    target = tmp_path / "file.pdf"
    with pytest.raises(CadError) as exc:
        with staged_output(target, overwrite=False) as stage:
            stage.write_bytes(b"ours")
            target.write_bytes(b"theirs")
    assert exc.value.code is ErrorCode.IO_ERROR
    assert target.read_bytes() == b"theirs"


def test_outputs_resolve_against_output_directory_and_keep_explicit_absolute_paths(tmp_path):
    root = tmp_path / "out"
    assert output_path(root, "a/model", ".step") == root / "a" / "model.step"
    assert output_path(root, tmp_path / "demo.dwg", ".dwg") == tmp_path / "demo.dwg"
    with pytest.raises(CadError):
        output_path(root, "../outside.step", ".step")


@pytest.mark.parametrize("locked", ["panel.step", "panel.step.py"])
def test_publish_failure_never_mixes_old_and_new_model_files(tmp_path, monkeypatch, locked):
    from cad_mcp_odd import model_files

    target = tmp_path / "panel.step"
    source = tmp_path / "panel.step.py"
    original = Path.replace

    def replace(self, dest):
        if Path(dest) == tmp_path / locked:
            raise PermissionError("file in use")
        return original(self, dest)

    def generate(program, stage, timeout):
        stage.write_bytes(b"new model" * 16)
        return ""

    monkeypatch.setattr(Path, "replace", replace)
    monkeypatch.setattr(model_files, "_execute", generate)
    source.write_text("old source")
    target.write_text("old model")
    with pytest.raises(CadError) as err:
        model_files.generate_files(
            target, lambda p: "new source", write=True, overwrite=True, missing=[], validate=False
        )
    assert err.value.code == ErrorCode.IO_ERROR
    assert target.read_text() == "old model"
    assert source.read_text() == "old source"


def test_wrong_positive_volume_fails_before_publish(tmp_path):
    from cad_mcp_odd.model_files import _step_metrics

    path = tmp_path / "part.step"
    path.write_bytes(b"ISO-10303-21;\nEND-ISO-10303-21;")
    with pytest.raises(CadError) as err:
        _step_metrics(path, '{"solid_count": 1, "volume":12.5}', 1, 120)
    assert err.value.code == ErrorCode.MODEL_VALIDATION_FAILED
