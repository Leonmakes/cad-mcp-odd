"""服务层的读写语义测试，不访问真实 CAD。"""

from __future__ import annotations

import asyncio
import base64
import threading
from unittest.mock import AsyncMock

import pytest

from cad_mcp_odd.config import AppConfig
from cad_mcp_odd.errors import CadError, ErrorCode
from cad_mcp_odd.service import CadService


async def test_window_capture_preserves_view_and_saves_png(monkeypatch, tmp_path):
    service = CadService(AppConfig(output={"directory": tmp_path}))
    service._window_target = (123, 456)
    ensure_connected = AsyncMock(side_effect=AssertionError("COM connection attempted"))
    com_call = AsyncMock(side_effect=AssertionError("Blocked COM worker must be bypassed"))
    monkeypatch.setattr(service, "ensure_connected", ensure_connected)
    monkeypatch.setattr(service, "_call", com_call)
    observed = []
    caller_thread = threading.get_ident()

    def capture(target, cfg):
        observed.append((target, cfg, threading.get_ident()))
        return {
            "data": base64.b64encode(b"png-test").decode(),
            "scope": cfg.scope,
            "document_verified": False,
            "com_independent": True,
        }

    monkeypatch.setattr("cad_mcp_odd.service.capture_mod.capture_window_target", capture)
    result = await service.capture_view(scope="window", save_path="case/window.png")
    assert observed[0][0] == (123, 456)
    assert observed[0][1].zoom_extents_first is False
    assert observed[0][1].scope == "window"
    assert observed[0][2] != caller_thread
    assert result["document_verified"] is False
    assert result["com_independent"] is True
    ensure_connected.assert_not_awaited()
    com_call.assert_not_awaited()
    assert (tmp_path / "case/window.png").read_bytes() == b"png-test"
    assert result["saved_path"] == str(tmp_path / "case/window.png")
    with pytest.raises(CadError):
        await service.capture_view(scope="window", save_path="case/window.png")
    assert len(observed) == 1


async def test_window_capture_timeout_never_saves_late_result(monkeypatch, tmp_path):
    service = CadService(AppConfig(output={"directory": tmp_path}))
    service._window_target = (123, 456)
    release_capture = threading.Event()
    capture_finished = threading.Event()
    original_wait_for = asyncio.wait_for
    observed_timeouts = []

    def delayed_capture(target, cfg):
        try:
            release_capture.wait(timeout=1)
            return {"data": base64.b64encode(b"late-png").decode(), "scope": "window"}
        finally:
            capture_finished.set()

    async def short_wait_for(awaitable, timeout):
        observed_timeouts.append(timeout)
        return await original_wait_for(awaitable, timeout=0.02)

    monkeypatch.setattr("cad_mcp_odd.service.capture_mod.capture_window_target", delayed_capture)
    monkeypatch.setattr("cad_mcp_odd.service.asyncio.wait_for", short_wait_for)
    try:
        with pytest.raises(CadError) as exc:
            await service.capture_view(scope="window", save_path="late.png")
        assert exc.value.code is ErrorCode.CAPTURE_FAILED
        assert observed_timeouts == [15]
        assert not (tmp_path / "late.png").exists()
    finally:
        release_capture.set()
        assert await asyncio.to_thread(capture_finished.wait, 2)
    assert not (tmp_path / "late.png").exists()


async def test_connect_caches_native_window_target(monkeypatch):
    service = CadService(AppConfig())
    monkeypatch.setattr(service.controller, "bind_thread", lambda: None)
    monkeypatch.setattr(service.controller, "connect", lambda **kwargs: {"connected": True})
    monkeypatch.setattr("cad_mcp_odd.service.capture_mod.window_target", lambda ctrl: (123, 456))
    monkeypatch.setattr(
        service,
        "_read_target",
        lambda: dict(
            session_id=service.session_id,
            hwnd=123,
            process_id=456,
            document_id=1,
            document="test.dwg",
            path="",
        ),
    )

    async def call(fn, **kwargs):
        return fn()

    monkeypatch.setattr(service, "_call", call)
    assert (await service.connect(launch_if_absent=False))["connected"] is True
    assert service._window_target == (123, 456)


async def test_capture_explicit_zoom_overrides_window_default(monkeypatch):
    service = CadService(AppConfig())
    monkeypatch.setattr(service, "ensure_connected", AsyncMock())
    observed = []

    async def call(fn, **kwargs):
        return fn()

    monkeypatch.setattr(service, "_call", call)
    monkeypatch.setattr(
        "cad_mcp_odd.service.capture_mod.capture", lambda ctrl, cfg: observed.append(cfg) or {}
    )
    await service.capture_view(scope="window", zoom_extents=True)
    assert observed[0].zoom_extents_first is True


def _service(monkeypatch) -> tuple[CadService, AsyncMock]:
    service = CadService(AppConfig())
    monkeypatch.setattr(service, "ensure_connected", AsyncMock())
    call = AsyncMock(return_value={})
    monkeypatch.setattr(service, "_call", call)
    return service, call


async def test_save_drawing_is_marked_as_side_effecting(monkeypatch):
    service, call = _service(monkeypatch)

    await service.save_drawing("out.dwg")

    assert call.await_args.kwargs["side_effects"] is True


@pytest.mark.parametrize(
    "tool, args",
    [
        ("extract_rooms", {}),
        ("suggest_fire_device_layout", {"devices": ["smoke"]}),
        ("place_fire_devices", {"devices": ["smoke"]}),
    ],
)
async def test_extension_side_effect_depends_on_drawing(monkeypatch, tool, args):
    from cad_mcp_odd.server import _dispatch
    from cad_mcp_odd.tools import build_registry

    service, call = _service(monkeypatch)
    service.config.modules = ("fire", "tianzheng")
    spec = build_registry(service.config.modules)[tool]
    for draw in (False, True):
        result = await _dispatch(spec, service, {**args, "draw": draw})
        assert not result.is_error
        assert call.await_args.kwargs["side_effects"] is draw


async def test_three_view_preview_does_not_touch_cad(monkeypatch):
    service = CadService(AppConfig())
    service.run_ops = AsyncMock()  # type: ignore[method-assign]

    result = await service.generate_three_view(
        length=120,
        width=80,
        thickness=10,
        draw=False,
    )

    assert result["status"] == "candidate_preview"
    assert result["drawn"] is False
    service.run_ops.assert_not_awaited()


async def test_three_view_draw_uses_one_atomic_batch(monkeypatch):
    service = CadService(AppConfig())
    service.run_ops = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]

    result = await service.generate_three_view(
        length=120,
        width=80,
        thickness=10,
        draw=True,
    )

    assert result["drawn"] is True
    args = service.run_ops.await_args
    assert len(args.args[0]) >= 3
    assert args.kwargs["atomic"] is True
    assert args.kwargs["stop_on_error"] is True


async def test_support_frame_preview_does_not_touch_cad():
    service = CadService(AppConfig())
    service.run_ops = AsyncMock()  # type: ignore[method-assign]

    result = await service.generate_support_frame_drawing(draw=False)

    assert result["result_type"] == "support_frame_three_view"
    assert result["drawn"] is False
    assert result["operations_count"] > 50
    service.run_ops.assert_not_awaited()


async def test_support_frame_draw_uses_one_atomic_batch():
    service = CadService(AppConfig())
    service.run_ops = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]

    result = await service.generate_support_frame_drawing(draw=True)

    assert result["drawn"] is True
    args = service.run_ops.await_args
    assert len(args.args[0]) > 50
    assert args.kwargs["atomic"] is True
    assert args.kwargs["stop_on_error"] is True


async def test_step_model_source_preview_does_not_touch_cad(tmp_path):
    service = CadService(AppConfig(output={"directory": tmp_path}))

    result = await service.generate_step_model(
        model_name="plate_preview",
        length=120,
        width=80,
        thickness=10,
        holes=(),
        write_step=False,
        output_dir=tmp_path,
    )

    assert result["status"] == "source_plan"
    assert result["backend"] == "build123d_step"
    assert result["step_path"].endswith("plate_preview.step")
    assert result["source_path"].endswith("plate_preview.step.py")


async def test_assembly_step_source_preview_does_not_touch_cad(tmp_path):
    service = CadService(AppConfig(output={"directory": tmp_path}))

    result = await service.generate_assembly_step(
        assembly_name="support_frame",
        components=[
            {
                "name": "base_plate",
                "kind": "box",
                "length": 1200,
                "width": 650,
                "height": 12,
                "origin": [0, 0, 0],
            }
        ],
        write_step=False,
        output_dir=tmp_path,
    )

    assert result["status"] == "source_plan"
    assert result["features"]["components"] == 1
    assert result["source_path"].endswith("support_frame.step.py")


async def test_step_projection_source_preview_does_not_touch_cad(tmp_path):
    step_path = tmp_path / "input.step"
    step_path.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")
    service = CadService(AppConfig(output={"directory": tmp_path}))

    result = await service.project_step_to_dxf(
        step_path=str(step_path),
        write_dxf=False,
        output_dir=tmp_path,
    )

    assert result["status"] == "source_plan"
    assert result["backend"] == "build123d_to_dxf"
    assert result["views"] == ["front", "top", "right"]
    assert result["dxf_path"].endswith("input.dxf")


@pytest.mark.parametrize(
    "name,params",
    [
        ("generate_three_view", {"length": 120, "width": 80, "thickness": 10}),
        ("generate_support_frame_drawing", {}),
    ],
)
async def test_drawing_failure_is_mcp_failure_not_a_successful_preview(name, params):
    import json

    from cad_mcp_odd.server import _dispatch
    from cad_mcp_odd.tools import build_registry

    service = CadService(AppConfig())
    failure = {
        "ok": False,
        "rolled_back": None,
        "outcome_unknown": True,
        "error": {"code": "BATCH_FAILED"},
        "binding": {"document_id": 7},
    }
    service.run_ops = AsyncMock(return_value=failure)
    result = await _dispatch(build_registry()[name], service, {**params, "draw": True})
    assert result.is_error
    payload = json.loads(result.content[0].text)
    assert payload["ok"] is False and payload["drawn"] is False
    assert payload["status"] == "draw_failed" and payload["draw_result"] == failure
    assert payload["binding"]["document_id"] == 7 and payload["error"]["code"] == "BATCH_FAILED"


@pytest.mark.parametrize(
    "method,filename",
    [
        ("save_drawing", "origin.dwg"),
        ("plot_to_pdf", "origin.pdf"),
        ("save_drawing", "../escape.dwg"),
        ("plot_to_pdf", "../escape.pdf"),
        ("save_drawing", "invalid.txt"),
    ],
)
async def test_invalid_output_or_existing_file_rejected_before_cad(method, filename, tmp_path):
    root = tmp_path / "outputs"
    root.mkdir()
    for old in ("origin.dwg", "origin.pdf"):
        (root / old).write_bytes(b"keep")
    service = CadService(AppConfig(output={"directory": root}))
    service.ensure_connected = AsyncMock(side_effect=AssertionError("should not connect"))
    with pytest.raises(CadError):
        await getattr(service, method)(filename)
    service.ensure_connected.assert_not_awaited()
    assert (root / "origin.dwg").read_bytes() == b"keep"
    assert (root / "origin.pdf").read_bytes() == b"keep"


async def test_window_capture_with_zoom_is_still_only_window_evidence(monkeypatch):
    service = CadService(AppConfig())
    monkeypatch.setattr(service, "ensure_connected", AsyncMock())
    monkeypatch.setattr(service, "_call", AsyncMock(return_value={"scope": "window"}))
    result = await service.capture_view(scope="window", zoom_extents=True)
    assert result["document_verified"] is False
