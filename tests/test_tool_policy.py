"""MCP access policy contracts, including direct calls to unlisted tools."""

import json
from unittest.mock import AsyncMock

import pytest

from cad_mcp_odd.config import AppConfig, load_config
from cad_mcp_odd.errors import CadError
from cad_mcp_odd.server import _dispatch
from cad_mcp_odd.service import CadService
from cad_mcp_odd.tools import build_registry


def test_read_only_setting_is_parsed_and_invalid_values_stop_startup(monkeypatch):
    monkeypatch.setenv("CAD_MCP_ODD_READ_ONLY", "1")
    assert load_config().read_only is True
    monkeypatch.setenv("CAD_MCP_ODD_READ_ONLY", "maybe")
    with pytest.raises(ValueError):
        load_config()


@pytest.mark.parametrize(
    "name,arguments",
    [
        ("draw_line", {"start": [0, 0], "end": [0, 1]}),
        ("cad_connect", {"launch_if_absent": True}),
        ("capture_view", {"zoom_extents": True}),
        ("capture_view", {"save_path": "saved.png"}),
        ("drawing_settings", {"values": {"dim_scale": 5}}),
        ("block_attributes", {"handle": "1", "values": {"A": "1"}}),
        ("list_paper_sizes", {"config_name": "PDF.pc3"}),
        ("generate_support_frame_drawing", {"draw": True}),
        ("suggest_fire_device_layout", {"devices": ["smoke"], "draw": True}),
        ("place_fire_devices", {"devices": ["smoke"], "draw": True}),
        ("send_command", {"text": "TEST"}),
        (
            "generate_step_model",
            {"model_name": "test", "length": 20, "width": 10, "thickness": 2, "write_step": False},
        ),
    ],
)
async def test_read_only_blocks_writes_even_for_direct_mcp_dispatch(tmp_path, name, arguments):
    service = CadService(
        AppConfig(read_only=True, modules=("tianzheng", "fire"), output={"directory": tmp_path})
    )
    service.worker.call = AsyncMock(side_effect=AssertionError("STA called"))
    result = await _dispatch(build_registry(service.config.modules)[name], service, arguments)
    assert result.is_error
    assert json.loads(result.content[0].text)["error"]["code"] == "READ_ONLY"
    service.worker.call.assert_not_awaited()
    assert not list(tmp_path.iterdir())


async def test_read_only_attach_and_preview_remain_available():
    service = CadService(AppConfig(read_only=True))
    service.connect = AsyncMock(return_value={"connected": True})
    registry = build_registry()
    result = await _dispatch(registry["cad_connect"], service, {})
    service.connect.assert_awaited_once_with(launch_if_absent=False)
    assert not result.is_error
    preview = await _dispatch(
        registry["generate_three_view"], service, {"length": 5, "width": 4, "thickness": 1}
    )
    assert not preview.is_error and not json.loads(preview.content[0].text)["drawn"]


async def test_service_read_only_rejects_a_write_before_submitting_to_worker():
    service = CadService(AppConfig(read_only=True))
    service.worker.call = AsyncMock(side_effect=AssertionError("STA called"))
    with pytest.raises(CadError) as error:
        await service._call(lambda: None, label="write", side_effects=True)
    assert error.value.code.value == "READ_ONLY"
    service.worker.call.assert_not_awaited()


@pytest.mark.parametrize(
    "payload",
    [
        {"x": float("nan")},
        {"error": object()},
        {"ok": False, "error": {"details": {"v": float("inf")}}},
        {"x": "\ud800"},
    ],
)
async def test_unserializable_result_never_breaks_mcp_or_returns_invalid_json(payload):
    service = CadService(AppConfig())
    service.status = AsyncMock(return_value=payload)
    result = await _dispatch(build_registry()["cad_status"], service, {})
    assert result.is_error
    data = json.loads(result.content[0].text.encode("utf-8"))
    assert data["error"]["code"] == "INTERNAL"
    assert not data["error"]["retryable"]


@pytest.mark.parametrize(
    ("failure", "code"),
    [
        (ValueError("bad geometry"), "INVALID_ARGS"),
        (FileNotFoundError("artifact"), "IO_ERROR"),
        (RuntimeError("unexpected"), "INTERNAL"),
    ],
)
async def test_local_errors_are_not_com_errors(failure, code):
    service = CadService(AppConfig())
    service.generate_three_view = AsyncMock(side_effect=failure)
    result = await _dispatch(
        build_registry()["generate_three_view"], service, {"length": 5, "width": 4, "thickness": 1}
    )
    assert result.is_error and json.loads(result.content[0].text)["error"]["code"] == code
