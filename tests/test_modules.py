"""默认核心与两个区域扩展的四种组合。所有纯轮廓预览都禁止接触 CAD。"""

import json
import os
import subprocess
import sys
from unittest.mock import AsyncMock

import pytest
from jsonschema import Draft202012Validator

from cad_mcp_odd import AppConfig, load_config
from cad_mcp_odd.server import _dispatch
from cad_mcp_odd.service import CadService
from cad_mcp_odd.tools import build_registry

TZ = {"extract_rooms"}
FIRE = {"suggest_fire_device_layout", "place_fire_devices"}
ROOM = {
    "name": "Office",
    "polygon": [[0, 0], [8000, 0], [8000, 6000], [0, 6000]],
    "holes": [[[3000, 2000], [5000, 2000], [5000, 4000], [3000, 4000]]],
}
MODULES = [
    ("core", (), set()),
    ("tianzheng", ("tianzheng",), TZ),
    ("fire", ("fire",), FIRE),
    ("all", ("tianzheng", "fire"), TZ | FIRE),
]


@pytest.mark.parametrize("cli,selected,extra", MODULES)
def test_catalog_is_composed_per_server_and_per_policy(cli, selected, extra):
    base = build_registry()
    assert len(base) == 47 and not base.keys() & (TZ | FIRE)
    actual = build_registry(selected)
    assert actual.keys() == base.keys() | extra
    assert len([s for s in actual.values() if s.read_only_args is not None]) == 22 + len(extra)
    for key in FIRE & extra:
        schema = actual[key].input_schema()
        Draft202012Validator.check_schema(schema)
        assert ("rooms" in schema["required"]) == ("tianzheng" not in selected)
        assert ("region" in schema["properties"]) == ("tianzheng" in selected)
    assert build_registry().keys() == base.keys()


@pytest.mark.parametrize("cli,selected,extra", MODULES)
@pytest.mark.parametrize("readonly", [False, True])
def test_cli_lists_tools_without_starting_a_host(cli, selected, extra, readonly):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAD_MCP_ODD_")}
    cmd = [sys.executable, "-m", "cad_mcp_odd", "--list-tools", "--modules", cli]
    if readonly:
        cmd.append("--read-only")
    result = subprocess.run(cmd, capture_output=True, timeout=30, env=env, check=True)
    catalog = json.loads(result.stdout)
    assert catalog["modules"] == list(selected)
    assert len(catalog["tools"]) == (22 if readonly else 47) + len(extra)
    assert set(catalog["tools"]) & (TZ | FIRE) == extra


@pytest.mark.parametrize("cli,selected,extra", MODULES)
def test_unrequested_modules_and_scientific_dependencies_are_never_imported(cli, selected, extra):
    cmd = [
        sys.executable,
        "-c",
        """
import sys, json
from cad_mcp_odd.config import AppConfig
from cad_mcp_odd.service import CadService
from cad_mcp_odd.server import create_server
cfg = AppConfig(modules=json.loads(sys.argv[1]))
create_server(cfg, CadService(cfg))
cfg.tool_language = "en"
create_server(cfg, CadService(cfg))
print(json.dumps(sorted(sys.modules)))
""",
        json.dumps(selected),
    ]
    loaded = json.loads(subprocess.check_output(cmd, timeout=30))
    for module in ("fire", "tianzheng"):
        assert any(name.startswith("cad_mcp_odd.extensions." + module) for name in loaded) == (
            module in selected
        )
    if "tianzheng" not in selected:
        assert not set(loaded) & {"numpy", "scipy"}
    if not selected:
        assert not any(name.startswith("cad_mcp_odd.extensions") for name in loaded)


def test_module_selection_precedence_and_invalid_keys(tmp_path, monkeypatch):
    cfg = tmp_path / "custom.json"
    cfg.write_text('{"modules":["tianzheng"]}', encoding="utf-8")
    monkeypatch.setenv("CAD_MCP_ODD_MODULES", "fire")
    assert load_config(use_env=False).modules == ()
    assert load_config(cfg, use_env=False).modules == ("tianzheng",)
    assert load_config(cfg).modules == ("fire",)
    assert not load_config(cfg, overrides={"modules": "core"}).modules
    for key in ["tiangzheng", "fire,fire", "core,fire", "unknown.module", ["bad"], ""]:
        with pytest.raises(ValueError):
            load_config(overrides={"modules": key}, use_env=False)


async def preview(
    name="suggest_fire_device_layout", modules=("fire",), readonly=True, expected_error=None, **params
):
    service = CadService(AppConfig(read_only=readonly, modules=modules))
    service.ensure_connected = AsyncMock(side_effect=AssertionError("preview tried to connect"))
    service.worker.call = AsyncMock(side_effect=AssertionError("preview tried to use the STA"))
    spec = build_registry(modules)[name]
    try:
        result = await _dispatch(spec, service, params)
        body = json.loads(result.content[0].text)
        if expected_error is not None:
            assert result.is_error and body["error"]["code"] == expected_error, body
        else:
            assert not result.is_error, body
        service.ensure_connected.assert_not_called()
        service.worker.call.assert_not_called()
        return body
    finally:
        service.close()


@pytest.mark.parametrize("name", sorted(FIRE))
@pytest.mark.parametrize("modules", [("fire",), ("fire", "tianzheng")])
async def test_fire_works_without_a_host_and_preserves_holes(name, modules):
    result = await preview(name, modules, devices=["smoke"], rooms=[ROOM])
    assert result["source"] == "rooms" and result["drawn_total"] == 0
    assert result["rooms_found"] == 1 and result["total_area"] == 44
    assert not result["compliance_verified"]
    assert result["rules_origin"] == "bundled_cn_example"
    assert result["status"] == "review_required"
    points = result["devices"]["smoke"]["points"]
    assert points and all(not (3000 <= p["x"] <= 5000 and 2000 <= p["y"] <= 4000) for p in points)
    assert ("deprecated_tool" in result) == name.startswith("place_")


async def test_fire_accepts_custom_rules_and_metric_or_imperial_rooms(tmp_path):
    rule_file = tmp_path / "local.json"
    rule_file.write_text(
        json.dumps(
            {"devices": {"test": {"label": "Probe", "protect_radius": 20000, "min_wall_distance": 1}}}
        ),
        encoding="utf-8",
    )
    for unit, length in (("mm", 3048), ("m", 3.048), ("in", 120), ("ft", 10)):
        room = {"polygon": [[0, 0], [length, 0], [length, length], [0, length], [0, 0]]}
        result = await preview(devices=["test"], rooms=[room], units=unit, rules_path=str(rule_file))
        assert result["units"] == unit and result["rules_origin"] == "custom"
        assert result["total_area"] == pytest.approx(9.29)
        item = result["devices"]["test"]["points"][0]
        assert (item["x"], item["y"]) == pytest.approx((length / 2, length / 2))


@pytest.mark.parametrize(
    "patch",
    [
        {},
        {"rooms": []},
        {"rooms": [ROOM], "draw": True},
        {"region": [0, 0, 1, 1]},
        {"rooms": [{"polygon": [[0, 0], [1, 0], [2, 0]]}]},
        {"rooms": [{"polygon": [[0, 0], [2, 2], [0, 2], [3, 0]]}]},
        {"rooms": [{**ROOM, "holes": [[[0, 0], [1, 0], [1, 1]]]}]},
        {"rooms": [{**ROOM, "holes": [[[9000, 0], [9100, 0], [9100, 100]]]}]},
        {"rooms": [{**ROOM, "holes": ROOM["holes"] * 2}]},
    ],
)
async def test_fire_fails_before_cad_when_inputs_are_incomplete_ambiguous_or_invalid(patch):
    code = "READ_ONLY" if patch.get("draw") else "INVALID_ARGS"
    await preview(devices=["smoke"], expected_error=code, **patch)


@pytest.mark.parametrize("extra", [{"region": [0, 0, 10, 10]}, {"resolution": 20}, {"plan_index": 0}])
async def test_explicit_rooms_and_cad_scan_options_cannot_be_mixed(extra):
    await preview(
        modules=("tianzheng", "fire"), expected_error="INVALID_ARGS", devices=["smoke"], rooms=[ROOM], **extra
    )


async def test_dispatch_rejects_a_spec_created_by_another_module_configuration():
    service = CadService(AppConfig())
    spec = build_registry(("fire",))["suggest_fire_device_layout"]
    result = await _dispatch(spec, service, {"rooms": [ROOM], "devices": ["smoke"]})
    assert result.is_error and json.loads(result.content[0].text)["error"]["code"] == "INVALID_ARGS"


async def test_status_does_not_start_a_com_worker_for_an_offline_module(monkeypatch):
    import cad_mcp_odd.com_worker as worker

    monkeypatch.setattr(worker, "pythoncom", None)
    service = CadService(AppConfig(modules=("fire",)))
    status = await service.status()
    assert status["connected"] is False
    assert status["modules"] == ["fire"] and status["worker"]["alive"] is False
    assert not status["com_available"]
    service.close()


async def test_fire_config_precedence_and_handoff_from_room_extraction(tmp_path, monkeypatch):
    from cad_mcp_odd.extensions.geometry import Room

    before = Room("Office", [(0, 0), (5000, 0), (5000, 5000), (0, 5000)], area=9876).to_dict()
    cfg = tmp_path / "rules.json"
    cfg.write_text(
        json.dumps({"devices": {"sensor": {"label": "S", "protect_radius": 3500}}}), encoding="utf-8"
    )
    monkeypatch.setenv("CAD_MCP_ODD_FIRE_RULES", str(cfg))
    result = await preview(rooms=[before], devices=["sensor"])
    assert result["rules_origin"] == "custom" and result["total_area"] == 25
    cfg2 = tmp_path / "override.json"
    cfg2.write_text(
        json.dumps({"devices": {"another": {"label": "T", "protect_radius": 8500}}}), encoding="utf-8"
    )
    result = await preview(rooms=[before], devices=["another"], rules_path=str(cfg2))
    assert result["devices"]["another"]["points_placed"] == 1


@pytest.mark.parametrize("modules", [("fire",), ("fire", "tianzheng")])
async def test_room_record_is_accepted_by_both_json_schema_and_runtime(modules):
    from cad_mcp_odd.extensions.geometry import Room

    raw = Room("A", [(0, 0), (4000, 0), (4000, 5000), (0, 5000)], area=120).to_dict()
    params = {"rooms": [raw], "devices": ["smoke"]}
    schema = build_registry(modules)["suggest_fire_device_layout"].input_schema(read_only=True)
    Draft202012Validator(schema).validate(params)
    result = await preview(modules=modules, **params)
    assert result["total_area"] == 20


async def test_extracted_records_are_in_millimetres_and_must_be_complete():
    from cad_mcp_odd.extensions.geometry import Room

    record = Room("A", [(0, 0), (4000, 0), (4000, 5000), (0, 5000)], area=20).to_dict()
    await preview(devices=["smoke"], rooms=[record], units="in", expected_error="INVALID_ARGS")
    await preview(devices=["smoke"], rooms=[{**ROOM, "area": 20}], expected_error="INVALID_ARGS")
    await preview(devices=["smoke"], rooms=[{**record, "area": "20"}], expected_error="INVALID_ARGS")


def _structure_without_descriptions(node):
    if isinstance(node, list):
        return [_structure_without_descriptions(v) for v in node]
    if isinstance(node, dict):
        return {k: _structure_without_descriptions(v) for k, v in node.items() if k != "description"}
    return node


def _all_descriptions(node):
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "description":
                yield v
            else:
                yield from _all_descriptions(v)
    if isinstance(node, list):
        for item in node:
            yield from _all_descriptions(item)


@pytest.mark.parametrize("cli,selected,extra", MODULES)
@pytest.mark.parametrize("read_only", [True, False])
def test_english_tool_help_changes_only_documentation(cli, selected, extra, read_only):
    import re

    from cad_mcp_odd.server import list_catalog

    registry = build_registry(selected)
    cfg = AppConfig(modules=selected, tool_language="en", read_only=read_only)
    english = list_catalog(cfg, registry)
    chinese = list_catalog(cfg.model_copy(update={"tool_language": "zh"}), registry)
    assert [item.name for item in english] == [item.name for item in chinese]
    for en, zh in zip(english, chinese, strict=True):
        assert _structure_without_descriptions(en.input_schema) == _structure_without_descriptions(
            zh.input_schema
        )
        assert en.annotations == zh.annotations
        assert en.description and en.description != zh.description
        descriptions = list(_all_descriptions(en.input_schema))
        assert len(descriptions) == len(list(_all_descriptions(zh.input_schema)))
        for entry in [en.description, *descriptions]:
            assert entry and not re.search("[一-鿿]", entry), (en.name, entry)
    if "fire" in selected:
        desc = next(s for s in english if s.name == "suggest_fire_device_layout").description
        assert "compliance" in desc and "rooms" in desc
        assert ("required" in desc) == ("tianzheng" not in selected)
    else:
        assert "fire" not in str(english).lower()
    if "tianzheng" not in selected:
        assert "tianzheng" not in str(english).lower()


def test_english_language_is_explicit_and_respects_configuration_precedence(monkeypatch):
    monkeypatch.setenv("CAD_MCP_ODD_TOOL_LANGUAGE", "en")
    assert load_config().tool_language == "en"
    assert load_config(overrides={"tool_language": "zh"}).tool_language == "zh"
    assert load_config(use_env=False).tool_language == "zh"
    with pytest.raises(ValueError):
        load_config(overrides={"tool_language": "unknown"})
