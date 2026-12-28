"""配置与工具注册表测试。"""

from __future__ import annotations

import json

import pytest

from cad_mcp_odd.colors import resolve_color, resolve_lineweight
from cad_mcp_odd.config import (
    ENV_CAD_TYPE,
    ENV_LOG_LEVEL,
    discover_progids,
    load_config,
)
from cad_mcp_odd.tools import build_registry


# ------------------------------------------------------------------ 配置
def test_defaults_work_without_any_config_file():
    """参考实现在 import 时就读 config.json，缺文件直接崩。这里必须能零配置启动。"""
    cfg = load_config(use_env=False)
    assert cfg.cad.type == "autocad"
    assert cfg.cad.progid == "AutoCAD.Application"
    assert cfg.cad.text_style.charset == 136  # 兼容已验证的宿主配置


def test_file_then_env_then_override_precedence(tmp_path, monkeypatch):
    path = tmp_path / "cfg.json"
    path.write_text(
        json.dumps({"cad": {"type": "zwcad", "startup_wait_time": 5}, "log_level": "WARNING"}),
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_CAD_TYPE, "gstarcad")
    monkeypatch.setenv(ENV_LOG_LEVEL, "debug")

    cfg = load_config(path, overrides={"cad": {"type": "gcad"}})

    assert cfg.cad.type == "gcad"  # overrides 优先级最高
    assert cfg.log_level == "DEBUG"  # 环境变量覆盖文件
    assert cfg.cad.startup_wait_time == 5  # 深合并保留了文件里的其他字段


def test_env_alone_selects_cad(monkeypatch):
    monkeypatch.setenv(ENV_CAD_TYPE, "zwcad")
    cfg = load_config()
    assert cfg.cad.progid == "ZWCAD.Application"
    assert cfg.cad.display_name == "中望CAD"


def test_gstarcad_and_gcad_share_progid():
    assert (
        load_config(overrides={"cad": {"type": "gstarcad"}}, use_env=False).cad.progid
        == load_config(overrides={"cad": {"type": "gcad"}}, use_env=False).cad.progid
    )


def test_missing_config_file_is_explicit():
    with pytest.raises(FileNotFoundError):
        load_config("不存在的文件.json", use_env=False)


# ------------------------------------------------------------------ ProgID 探测
def test_generic_progid_is_always_tried_first():
    candidates = discover_progids("AutoCAD.Application")
    assert candidates[0] == "AutoCAD.Application"
    assert len(candidates) == len(set(candidates)), "候选不该重复"


def test_versioned_progids_are_ordered_newest_first():
    """装了多版本 CAD 时，通用 ProgID 可能指向没在运行的那个版本；
    必须还能按版本号从新到旧逐个尝试。"""
    versioned = [c for c in discover_progids("AutoCAD.Application") if c.count(".") > 1]
    if not versioned:
        pytest.skip("本机未注册版本化的 AutoCAD ProgID")

    def key(name: str) -> tuple[int, ...]:
        return tuple(int(p) for p in name.rsplit("Application.", 1)[1].split("."))

    assert [key(v) for v in versioned] == sorted((key(v) for v in versioned), reverse=True)


def test_unknown_base_progid_degrades_to_itself():
    assert discover_progids("NoSuchCad.Application") == ["NoSuchCad.Application"]


# ------------------------------------------------------------------ 颜色
@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("红色", 1),
        ("红", 1),
        ("red", 1),
        ("RED", 1),
        ("蓝色", 5),
        (3, 3),
        ("7", 7),
        ("随层", 256),
        (None, None),
        ("不存在的颜色", None),
        (999, None),
        (-1, None),
        (True, None),
    ],
)
def test_resolve_color(value, expected):
    assert resolve_color(value) == expected


@pytest.mark.parametrize(("value", "expected"), [(30, 30), (0, 0), (-1, -1), (7, None), (None, None)])
def test_resolve_lineweight_rejects_invalid_instead_of_silently_zeroing(value, expected):
    """参考实现把非法线宽静默改成 0；这里返回 None（不设置），避免悄悄改变外观。"""
    assert resolve_lineweight(value) == expected


# ------------------------------------------------------------------ 工具注册表
def test_registry_exposes_expected_tools():
    registry = build_registry(("tianzheng", "fire"))
    for name in (
        "cad_connect",
        "cad_status",
        "cad_batch",
        "capture_view",
        "send_command",
        "command_status",
        "wait_for_idle",
        "cancel_command",
        "zoom_extents",
        "set_current_layer",
        "save_drawing",
        "draw_line",
        "draw_circle",
        "draw_arc",
        "draw_polyline",
        "draw_rectangle",
        "draw_text",
        "create_block",
        "list_blocks",
        "block_attributes",
        "explode_block",
        "plot_to_pdf",
        "list_layouts",
        "activate_layout",
        "drawing_settings",
        "suggest_fire_device_layout",
        "place_fire_devices",
        "generate_three_view",
        "generate_support_frame_drawing",
        "generate_step_model",
        "generate_assembly_step",
        "project_step_to_dxf",
    ):
        assert name in registry, f"缺少工具 {name}"


def test_every_tool_generates_a_valid_json_schema():
    for name, spec in build_registry(("tianzheng", "fire")).items():
        schema = spec.input_schema()
        assert schema["type"] == "object", name
        assert spec.description.strip(), f"{name} 缺少描述"


def test_capture_view_is_the_only_image_producing_tool():
    registry = build_registry(("tianzheng", "fire"))
    image_tools = [n for n, s in registry.items() if s.image_key]
    assert image_tools == ["capture_view"]


def test_batch_schema_carries_the_discriminator():
    schema = build_registry(("tianzheng", "fire"))["cad_batch"].input_schema()
    ops = schema["properties"]["ops"]
    assert ops["minItems"] == 1
    # 判别联合必须在 schema 里体现出来，模型才知道要写 op 字段
    assert "$defs" in schema
    assert {"LineOp", "CircleOp", "ArcOp", "PolylineOp", "RectangleOp", "TextOp"} <= set(schema["$defs"])


def test_single_draw_tools_steer_toward_batch():
    """单图元工具的描述必须提示批量用法，否则模型会一个个画。"""
    registry = build_registry(("tianzheng", "fire"))
    for name in ("draw_line", "draw_circle", "draw_text"):
        assert "cad_batch" in registry[name].description


def test_fire_tools_prefer_candidate_language_and_keep_a_deprecated_alias():
    registry = build_registry(("tianzheng", "fire"))

    preferred = registry["suggest_fire_device_layout"]
    legacy = registry["place_fire_devices"]
    assert "候选" in preferred.description
    assert "合规" in preferred.description
    assert "已弃用" in legacy.description
    assert "suggest_fire_device_layout" in legacy.description


def test_three_view_tool_schema_requires_confirmed_dimensions():
    spec = build_registry(("tianzheng", "fire"))["generate_three_view"]
    schema = spec.input_schema()

    assert {"length", "width", "thickness", "projection"} <= set(schema["properties"])
    assert schema["properties"]["draw"]["default"] is False


def test_support_frame_tool_schema_exposes_confirmed_msfa_dimensions():
    spec = build_registry(("tianzheng", "fire"))["generate_support_frame_drawing"]
    schema = spec.input_schema()

    assert {"length", "width", "base_thickness", "overall_height", "shaft_diameter"} <= set(
        schema["properties"]
    )
    assert schema["properties"]["draw"]["default"] is False


def test_step_model_tool_schema_is_step_first_and_explicit():
    spec = build_registry(("tianzheng", "fire"))["generate_step_model"]
    schema = spec.input_schema()

    assert {"model_name", "length", "width", "thickness", "holes"} <= set(schema["properties"])
    assert schema["properties"]["write_step"]["default"] is True
    assert schema["properties"]["overwrite"]["default"] is False


def test_assembly_step_tool_schema_requires_explicit_components():
    spec = build_registry(("tianzheng", "fire"))["generate_assembly_step"]
    schema = spec.input_schema()

    assert {"assembly_name", "components"} <= set(schema["properties"])
    assert schema["properties"]["components"]["minItems"] == 1


def test_project_step_to_dxf_schema_is_explicit_about_projection():
    spec = build_registry(("tianzheng", "fire"))["project_step_to_dxf"]
    schema = spec.input_schema()

    assert {"step_path", "projection", "write_dxf", "output_path"} <= set(schema["properties"])
    assert schema["properties"]["write_dxf"]["default"] is True


@pytest.mark.parametrize(
    "bad",
    [
        {"cad": {"tpye": "zwcad"}},
        {"cad": {"call_timeout": "Infinity"}},
        {"capture": {"zoom_extnt": True}},
        {"output": {"dicrectory": "./wrong"}},
        {"read_onyl": True},
    ],
)
def test_config_never_silently_ignores_typos_or_infinite_numbers(bad):
    with pytest.raises(ValueError):
        load_config(overrides=bad, use_env=False)


def test_batch_schema_marks_the_runtime_discriminator_required():
    registry = build_registry(("tianzheng", "fire"))
    definitions = registry["cad_batch"].input_schema()["$defs"]
    assert all("op" in op["required"] for op in definitions.values())
    assert "op" not in registry["draw_line"].input_schema()["required"]


@pytest.mark.parametrize(
    "tool,arguments",
    [
        ("draw_circle", {"center": [0, False], "radius": 5}),
        ("draw_circle", {"center": [0, 0], "radius": "Infinity"}),
        ("draw_circle", {"center": [0, 0], "radius": 1, "color": True}),
        ("draw_circle", {"center": [0, 0], "radius": 1, "color": "no-such-color"}),
        ("draw_line", {"start": [0, 0], "end": [1, 2], "lineweight": 7}),
        ("extract_rooms", {"region": [0, 0, 1, float("nan")]}),
        ("generate_three_view", {"length": 5, "width": 5, "thickness": float("inf")}),
        ("cad_batch", {"ops": [{"op": "offset", "handle": "1", "distance": 0}]}),
        (
            "cad_batch",
            {"ops": [{"op": "hatch", "boundary_handles": ["1"], "points": [[0, 0], [1, 0], [0, 1]]}]},
        ),
    ],
)
def test_bad_numeric_and_appearance_input_fails_before_com(tool, arguments):
    with pytest.raises(ValueError):
        build_registry(("tianzheng", "fire"))[tool].model.model_validate(arguments)


@pytest.mark.parametrize(
    "bad",
    [
        {"op": "line", "start": [1, 2], "end": [1, 2, 0]},
        {"op": "rectangle", "corner1": [0, 0], "corner2": [1, 2, 1]},
        {"op": "rectangle", "corner1": [1, 2], "corner2": [1, 3]},
        {"op": "mirror", "handle": "A", "point1": [1, 2], "point2": [1, 2]},
        {"op": "arc", "center": [0, 0], "start_angle": 0, "end_angle": 360, "radius": 1},
        {"op": "polyline", "points": [[1, 2], [1, 2]]},
        {"op": "text", "position": [1, 2], "text": "A\nB"},
        {"op": "hatch", "points": [[0, 0], [0, 1], [0, 2]]},
        {"op": "hatch", "boundary_handles": ["A", "a"]},
        {"op": "hatch", "points": [[0, 0], [0, 1, 50], [1, 1]]},
    ],
)
def test_invalid_later_geometry_is_rejected_before_the_first_batch_operation(bad):
    valid = {"op": "circle", "center": [0, 0], "radius": 1}
    with pytest.raises(ValueError):
        build_registry(("tianzheng", "fire"))["cad_batch"].model.model_validate({"ops": [valid, bad]})


@pytest.mark.parametrize("tool", ["generate_three_view", "generate_step_model"])
@pytest.mark.parametrize("x", [10, 12, 16, 19])
def test_plate_geometry_agrees_between_drawing_and_model(tool, x):
    args = {
        "length": 22,
        "width": 20,
        "thickness": 2,
        "holes": [{"x": 10, "y": 10, "diameter": 6}, {"x": x, "y": 10, "diameter": 6}],
    }
    if tool == "generate_step_model":
        args["model_name"] = "demo"
    with pytest.raises(ValueError):
        build_registry(("tianzheng", "fire"))[tool].model.model_validate(args)


@pytest.mark.parametrize(
    "name,options",
    [
        ("activate_document", {}),
        ("activate_document", {"index": 0, "name": "a.dwg"}),
        ("query_entities", {"types": [""]}),
        ("create_block", {"name": "a", "base_point": [0, 0], "entity_handles": ["A", "a"]}),
        ("block_attributes", {"handle": "1", "values": {}}),
        ("save_drawing", {"file_path": ""}),
        ("extract_rooms", {"region": [1, 5, 1, 90]}),
        ("suggest_fire_device_layout", {"devices": ["smoke"], "region": [1, 8, 20, 8]}),
    ],
)
def test_ambiguous_target_or_empty_update_is_an_error_before_connection(name, options):
    with pytest.raises(ValueError):
        build_registry(("tianzheng", "fire"))[name].model.model_validate(options)


def test_version_and_new_config_example_are_consistent():
    from pathlib import Path

    from cad_mcp_odd import __version__

    cfg = load_config(Path(__file__).parents[1] / "config.example.json", use_env=False)
    assert cfg.server_version == __version__ == "0.2.0"
    assert "regen_after_each_op" not in cfg.cad.model_dump()
    assert "method" not in cfg.capture.model_dump()


def test_legacy_inert_config_keys_are_accepted_but_retired():
    old = {"cad": {"regen_after_each_op": False}, "capture": {"method": "window"}}
    with pytest.warns(DeprecationWarning) as notices:
        cfg = load_config(overrides=old, use_env=False)
    assert len(notices) == 2
    assert cfg == load_config(use_env=False)
    assert old["capture"]["method"] == "window"


def test_config_errors_describe_bad_root_and_duplicate_fields(tmp_path, monkeypatch):
    from cad_mcp_odd.config import ENV_READ_ONLY

    monkeypatch.setenv(ENV_READ_ONLY, "true")
    path = tmp_path / "settings.json"
    for raw in ("[]", '{"read_only": true, "read_only": false}'):
        path.write_text(raw, encoding="utf-8")
        with pytest.raises(ValueError):
            load_config(path)


def test_powershell_utf8_bom_config_is_readable(tmp_path):
    path = tmp_path / "settings.json"
    path.write_text('{"read_only":true}', encoding="utf-8-sig")
    assert load_config(path, use_env=False).read_only is True
