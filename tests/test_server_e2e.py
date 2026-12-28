"""端到端：真的起一个 MCP stdio 服务器进程并对话。不需要安装 CAD。

覆盖的关键契约：
  * 握手 / 工具清单 / schema 形状；
  * 非法参数在碰 CAD 之前就被拦下，并给出可修正的字段级说明；
  * 没有 CAD 时优雅降级成结构化错误，而不是让服务器崩掉。
"""

from __future__ import annotations

import json
import os
import sys
from contextlib import asynccontextmanager

import pytest

pytest.importorskip("mcp", reason="需要 mcp SDK")

from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def isolated_mcp_environment(monkeypatch, tmp_path):
    for key in list(os.environ):
        if key.startswith("CAD_MCP_ODD_"):
            monkeypatch.delenv(key)
    monkeypatch.setenv("CAD_MCP_ODD_OUTPUT_DIR", str(tmp_path / "mcp-output"))


def _params(*, absent=False, read_only=False, modules=None) -> StdioServerParameters:
    env = dict(os.environ)
    # 模拟“没有活动实例”，即使开发机已开业务图纸也不访问运行对象表。
    args = ["-m", "cad_mcp_odd"]
    if absent:
        args = [
            "-c",
            (
                "from cad_mcp_odd.controller import CadController;"
                "CadController._attach_running=lambda *a: (False, []);"
                "from cad_mcp_odd.__main__ import main; raise SystemExit(main())"
            ),
        ]
    if modules is not None:
        args.extend(["--modules", modules])
    if read_only:
        args.append("--read-only")
    env["PYTHONIOENCODING"] = "utf-8"
    return StdioServerParameters(
        command=sys.executable,
        args=[*args, "--log-level", "ERROR"],
        env=env,
        cwd=PROJECT_ROOT,
    )


@asynccontextmanager
async def session(**kwargs):
    """必须在测试函数体内 `async with`，不能做成 fixture。

    stdio_client / ClientSession 内部都是 anyio task group，async-generator
    fixture 会让进入和退出落在不同的 task 上，anyio 会直接报
    "Attempted to exit cancel scope in a different task"。
    """
    async with stdio_client(_params(**kwargs)) as (read, write):
        async with ClientSession(read, write) as sess:
            await sess.initialize()
            yield sess


def _payload(result) -> dict:
    return json.loads(result.content[0].text)


async def test_tool_surface_is_well_formed():
    async with session(modules="all") as sess:
        tools = (await sess.list_tools()).tools

        assert len(tools) == 50
        assert {t.name for t in tools} >= {
            "cad_batch",
            "capture_view",
            "cad_status",
            "query_entities",
            "open_drawing",
            "drawing_summary",
            "plot_to_pdf",
            "block_attributes",
            "suggest_fire_device_layout",
            "place_fire_devices",
            "generate_three_view",
            "generate_support_frame_drawing",
            "generate_step_model",
            "generate_assembly_step",
            "project_step_to_dxf",
        }

        for tool in tools:
            assert tool.input_schema["type"] == "object", tool.name
            assert tool.description, tool.name

        batch = next(t for t in tools if t.name == "cad_batch")
        defs = set(batch.input_schema["$defs"])
        assert len(defs) == 20, "20 种操作都要出现在 schema 里"
        assert {"LineOp", "MoveOp", "EraseOp", "DimRotatedOp", "HatchOp", "InsertBlockOp"} <= defs
        assert batch.input_schema["properties"]["ops"]["minItems"] == 1
        for name in ("close_document", "reopen_document", "drawing_snapshot"):
            schema = next(t for t in tools if t.name == name).input_schema
            assert "expected_binding" in schema["required"]
        close_schema = next(t for t in tools if t.name == "close_document").input_schema
        assert "save_policy" in close_schema["required"]


async def test_bad_arguments_are_rejected_before_reaching_cad():
    """参数错误必须在 Pydantic 层拦下——不该浪费一次 COM 往返。"""
    async with session() as sess:
        for name in ("close_document", "reopen_document", "drawing_snapshot"):
            missing_binding = await sess.call_tool(name, {})
            assert missing_binding.is_error
            assert _payload(missing_binding)["error"]["code"] == "INVALID_ARGS"
        for args in ({"text": ""}, {"text": "X\u0003"}, {"text": "X", "timeout_seconds": 0}):
            invalid = await sess.call_tool("send_command", args)
            assert invalid.is_error
            assert _payload(invalid)["error"]["code"] == "INVALID_ARGS"
        # 半径为 0
        result = await sess.call_tool("draw_circle", {"center": [0, 0], "radius": 0})
        assert result.is_error
        error = _payload(result)["error"]
        assert error["code"] == "INVALID_ARGS"
        assert error["details"]["problems"][0]["field"] == "radius"

        # 孔径虽然为正，但孔位越过构件边界，也必须在触碰 CAD 前拦下
        result = await sess.call_tool(
            "generate_three_view",
            {
                "length": 100,
                "width": 60,
                "thickness": 8,
                "holes": [{"x": 2, "y": 30, "diameter": 10}],
            },
        )
        assert result.is_error
        assert _payload(result)["error"]["code"] == "INVALID_ARGS"

        # 字段名拼错要报错，不能被静默忽略
        result = await sess.call_tool("draw_circle", {"center": [0, 0], "radius": 5, "colour": "red"})
        assert result.is_error
        assert _payload(result)["error"]["code"] == "INVALID_ARGS"

        # 未知工具要给出可用清单
        result = await sess.call_tool("draw_dragon", {})
        error = _payload(result)["error"]
        assert error["code"] == "INVALID_ARGS"
        assert "cad_batch" in error["hint"]


async def test_three_view_preview_does_not_need_cad():
    """默认 draw=false 时只生成可审阅计划，不建立 CAD 连接。"""
    async with session() as sess:
        result = await sess.call_tool(
            "generate_three_view",
            {
                "length": 120,
                "width": 80,
                "thickness": 10,
                "holes": [{"x": 30, "y": 40, "diameter": 12}],
            },
        )
        assert not result.is_error
        payload = _payload(result)
        assert payload["status"] == "candidate_preview"
        assert payload["drawn"] is False
        assert payload["features"]["through_holes"] == 1


async def test_support_frame_preview_does_not_need_cad():
    async with session() as sess:
        result = await sess.call_tool(
            "generate_support_frame_drawing",
            {"draw": False},
        )
        assert not result.is_error
        payload = _payload(result)
        assert payload["result_type"] == "support_frame_three_view"
        assert payload["drawn"] is False
        assert payload["features"]["base_mounting_holes"] == 4


async def test_step_model_source_preview_does_not_need_cad():
    async with session() as sess:
        result = await sess.call_tool(
            "generate_step_model",
            {
                "model_name": "mcp_plate_preview_e2e",
                "length": 120,
                "width": 80,
                "thickness": 10,
                "write_step": False,
                "overwrite": True,
            },
        )
        assert not result.is_error
        payload = _payload(result)
        assert payload["status"] == "source_plan"
        assert payload["backend"] == "build123d_step"


async def test_assembly_step_source_preview_does_not_need_cad():
    async with session() as sess:
        result = await sess.call_tool(
            "generate_assembly_step",
            {
                "assembly_name": "mcp_support_frame_e2e",
                "components": [
                    {
                        "name": "base_plate",
                        "kind": "box",
                        "length": 1200,
                        "width": 650,
                        "height": 12,
                        "origin": [0, 0, 0],
                    }
                ],
                "write_step": False,
                "overwrite": True,
            },
        )
        assert not result.is_error
        payload = _payload(result)
        assert payload["status"] == "source_plan"
        assert payload["features"]["components"] == 1


async def test_step_projection_source_preview_does_not_need_cad(tmp_path):
    step_path = tmp_path / "input.step"
    dxf_path = tmp_path / "projection.dxf"
    step_path.write_text("ISO-10303-21;\nEND-ISO-10303-21;\n", encoding="ascii")

    async with session() as sess:
        result = await sess.call_tool(
            "project_step_to_dxf",
            {
                "step_path": str(step_path),
                "output_path": str(dxf_path),
                "write_dxf": False,
                "overwrite": True,
            },
        )
        assert not result.is_error
        payload = _payload(result)
        assert payload["status"] == "source_plan"
        assert payload["backend"] == "build123d_to_dxf"


async def test_missing_cad_degrades_gracefully():
    """没有运行中的 CAD 时，必须回结构化错误并保持会话可用。"""
    async with session(absent=True) as sess:
        result = await sess.call_tool("cad_connect", {"launch_if_absent": False})
        assert result.is_error

        error = _payload(result)["error"]
        assert error["code"] in {"CAD_NOT_RUNNING", "BACKEND_UNAVAILABLE"}
        assert error["hint"]

        # 服务器必须活着——一次失败不能把会话打死
        assert (await sess.list_tools()).tools


async def test_read_only_stdio_catalog_matches_enforced_policy():
    async with session(read_only=True, absent=True) as sess:
        catalog = {tool.name: tool for tool in (await sess.list_tools()).tools}
        assert {"query_entities", "drawing_snapshot", "generate_three_view"} <= catalog.keys()
        assert (
            not {"send_command", "close_document", "new_drawing", "plot_to_pdf", "draw_line"} & catalog.keys()
        )
        assert catalog["query_entities"].annotations.read_only_hint
        assert catalog["cad_connect"].input_schema["properties"]["launch_if_absent"]["const"] is False
        result = await sess.call_tool("cad_connect", {"launch_if_absent": True})
        assert result.is_error and _payload(result)["error"]["code"] == "READ_ONLY"
        result = await sess.call_tool("send_command", {"text": "TEST"})
        assert result.is_error and _payload(result)["error"]["code"] == "READ_ONLY"
        result = await sess.call_tool("generate_support_frame_drawing", {"draw": True})
        assert result.is_error and _payload(result)["error"]["code"] == "READ_ONLY"
        result = await sess.call_tool("generate_support_frame_drawing", {})
        assert not result.is_error and _payload(result)["drawn"] is False


@pytest.mark.parametrize(
    "modules,n,tz,fire",
    [
        (None, 47, False, False),
        ("fire", 49, False, True),
        ("tianzheng", 48, True, False),
        ("all", 50, True, True),
    ],
)
async def test_modular_stdio_contract_and_direct_calls(modules, n, tz, fire):
    async with session(modules=modules, absent=True) as sess:
        names = {tool.name for tool in (await sess.list_tools()).tools}
        assert len(names) == n
        assert ("extract_rooms" in names) is tz
        assert ("suggest_fire_device_layout" in names) is fire
        assert ("place_fire_devices" in names) is fire
        body = _payload(await sess.call_tool("cad_status", {}))
        assert not body["connected"]
        assert set(body["modules"]) == ({"tianzheng"} if tz else set()) | ({"fire"} if fire else set())
        if not tz:
            hidden = await sess.call_tool("extract_rooms", {"draw": True})
            assert hidden.is_error and _payload(hidden)["error"]["code"] == "INVALID_ARGS"
        args = {"devices": ["smoke"], "units": "m", "rooms": [{"polygon": [[0, 0], [8, 0], [8, 6], [0, 6]]}]}
        result = await sess.call_tool("suggest_fire_device_layout", args)
        assert result.is_error is not fire
        if fire:
            preview = _payload(result)
            assert preview["source"] == "rooms" and preview["total_area"] == 48
            assert preview["devices"]["smoke"]["points_placed"] == 1
        else:
            assert _payload(result)["error"]["code"] == "INVALID_ARGS"
        assert not _payload(await sess.call_tool("cad_status", {}))["connected"]


async def test_english_discovery_via_real_stdio():
    params = _params(modules="fire", read_only=True)
    params.args.extend(["--tool-language", "en"])
    async with stdio_client(params) as (read, write), ClientSession(read, write) as sess:
        hello = await sess.initialize()
        assert "Read-only" in hello.instructions
        tools = {t.name: t for t in (await sess.list_tools()).tools}
        assert len(tools) == 24
        assert "required" in tools["suggest_fire_device_layout"].description
        assert "next_cursor" in tools["query_entities"].description
        assert _payload(await sess.call_tool("cad_status", {}))["tool_language"] == "en"
