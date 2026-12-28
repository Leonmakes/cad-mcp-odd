"""逐个校验公布的 50 个工具都有可调用的处理器，参数别名及只读约束能传到服务。"""

import inspect
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from cad_mcp_odd import AppConfig
from cad_mcp_odd.server import _dispatch
from cad_mcp_odd.service import CadService
from cad_mcp_odd.tools import build_registry

MODULES = ("tianzheng", "fire")
REGISTRY = build_registry(MODULES)
BINDING = dict(session_id="s", hwnd=11, process_id=17, document_id=3, document="示例.dwg", path="")
PLATE = dict(length=20, width=10, thickness=1)
LINE = dict(op="line", start=[0, 0], end=[2, 0])
EXAMPLES = {
    "cad_bind_session": {k: BINDING[k] for k in ("session_id", "process_id", "document_id")},
    "command_receipt": {"request_id": "r"},
    "close_document": {"save_policy": "discard", "request_id": "r"},
    "reopen_document": {"close_request_id": "r", "request_id": "r2"},
    "document_operation_status": {"request_id": "r"},
    "diff_snapshots": {"before_id": "1" * 32, "after_id": "2" * 32},
    "cad_batch": {"ops": [LINE]},
    "send_command": {"text": "_.REGEN"},
    "generate_three_view": PLATE,
    "generate_step_model": {**PLATE, "model_name": "part"},
    "generate_assembly_step": {
        "assembly_name": "demo",
        "components": [
            {"kind": "box", "name": "base", "origin": [0, 0, 0], "length": 3, "width": 2, "height": 1}
        ],
    },
    "project_step_to_dxf": {"step_path": "sample.step"},
    "get_entity": {"handle": "F"},
    "open_drawing": {"file_path": "example.dwg"},
    "activate_document": {"index": 0},
    "set_current_layer": {"name": "E"},
    "suggest_fire_device_layout": {"devices": ["speaker"]},
    "place_fire_devices": {"devices": ["smoke"]},
    "create_block": {"name": "block", "base_point": [0, 0], "entity_handles": ["F"]},
    "block_attributes": {"handle": "F"},
    "add_attribute_definition": {"block_name": "block", "tag": "T", "position": [1, 2]},
    "explode_block": {"handle": "F"},
    "plot_to_pdf": {"file_path": "drawing.pdf"},
    "activate_layout": {"name": "Model"},
    "draw_line": LINE,
    "draw_circle": {"center": [1, 2], "radius": 3},
    "draw_arc": {"center": [1, 2], "radius": 3, "start_angle": 0, "end_angle": 60},
    "draw_polyline": {"points": [[1, 2], [2, 4]]},
    "draw_rectangle": {"corner1": [1, 2], "corner2": [2, 4]},
    "draw_text": {"position": [1, 2], "text": "注"},
}
ALIASES = {
    "cad_connect": "connect",
    "cad_status": "status",
    "cad_bind_session": "bind_session",
    "place_fire_devices": "suggest_fire_device_layout",
    "cad_batch": "run_ops",
}


@pytest.mark.parametrize("name", REGISTRY)
async def test_schema_call_and_service_signature_agree(monkeypatch, name):
    spec = REGISTRY[name]
    target = "run_ops" if name.startswith("draw_") else ALIASES.get(name, name)
    if spec.required_modules:
        target = "_on_document"
    for readonly in [False, True] if spec.read_only_args is not None else [False]:
        service = CadService(AppConfig(read_only=readonly, modules=MODULES))
        service._binding = BINDING.copy()
        signature = inspect.signature(getattr(service, target))
        handler = AsyncMock(return_value={"ok": True, "handles": ["D"]})
        monkeypatch.setattr(service, target, handler)
        args = dict(EXAMPLES.get(name, {}))
        if spec.accepts_binding:
            args["expected_binding"] = BINDING
        schema = spec.input_schema(read_only=readonly)
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(args)
        result = await _dispatch(spec, service, args)
        assert not result.is_error, result.content
        handler.assert_awaited_once()
        forwarded = handler.await_args
        signature.bind(*forwarded.args, **forwarded.kwargs)
        if name in {"close_document", "reopen_document"}:
            assert forwarded.kwargs["expected_binding"] == BINDING
        if spec.required_modules:
            assert forwarded.kwargs["side_effects"] is False
        elif readonly:
            for key, expected in spec.read_only_args.items():
                assert forwarded.kwargs[key] is expected
        assert service._request_binding.get() is None
        service.close()
