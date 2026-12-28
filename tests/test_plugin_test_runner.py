"""Pure tests for the plugin runner's failure evidence path; no CAD process."""

from __future__ import annotations

import importlib.util
import json
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytest.importorskip("mcp")

RUNNER_PATH = Path(__file__).resolve().parents[1] / "examples" / "plugin_test_runner.py"
_spec = importlib.util.spec_from_file_location("plugin_test_runner_for_tests", RUNNER_PATH)
assert _spec is not None and _spec.loader is not None
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


async def test_rescue_capture_bypasses_document_probe_and_labels_unverified(monkeypatch, tmp_path):
    guard = AsyncMock(side_effect=RuntimeError("COM queue blocked"))
    capture = AsyncMock(return_value={"scope": "window", "saved_path": str(tmp_path / "failure.png")})
    monkeypatch.setattr(runner, "assert_document", guard)
    monkeypatch.setattr(runner, "call_tool", capture)

    result = await runner.take_screenshot(
        object(),
        tmp_path / "failure.png",
        "Test.dwg",
        2,
        [],
        verify_document=False,
    )

    guard.assert_not_awaited()
    assert capture.await_args.args[1] == "capture_view"
    args = capture.await_args.args[2]
    assert args["scope"] == "window"
    assert args["zoom_extents"] is False
    assert args["overwrite"] is False
    assert result["window_only"] is True
    assert result["document_verified"] is False
    assert result["usable_as_pass_evidence"] is False


async def test_normal_capture_keeps_document_guard(monkeypatch, tmp_path):
    guard = AsyncMock(return_value={"document_id": 2})
    capture = AsyncMock(return_value={"scope": "window"})
    monkeypatch.setattr(runner, "assert_document", guard)
    monkeypatch.setattr(runner, "call_tool", capture)
    trace = []
    session = object()

    result = await runner.take_screenshot(session, tmp_path / "normal.png", "Test.dwg", 2, trace)

    guard.assert_awaited_once_with(session, "Test.dwg", 2, trace)
    assert result["document_verified"] is False
    assert result["document_checked_before_capture"] is True
    assert result["document_check"] == "before_capture"
    assert result["window_only"] is True
    assert result["usable_as_pass_evidence"] is False


async def test_changed_document_blocks_normal_capture(monkeypatch, tmp_path):
    guard = AsyncMock(
        side_effect=runner.ToolFailure(
            "command_status",
            {"status": "document_changed"},
            uncertain=True,
        )
    )
    capture = AsyncMock()
    monkeypatch.setattr(runner, "assert_document", guard)
    monkeypatch.setattr(runner, "call_tool", capture)

    with pytest.raises(runner.ToolFailure):
        await runner.take_screenshot(object(), tmp_path / "normal.png", "Test.dwg", 2, [])

    capture.assert_not_awaited()


async def test_runner_retains_unknown_verdict_after_successful_rescue_capture(monkeypatch, tmp_path):
    """A send timeout must produce diagnostic evidence, not trigger another COM probe."""

    @asynccontextmanager
    async def fake_stdio(_params):
        yield object(), object()

    class FakeSession:
        def __init__(self, *_streams):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            pass

        async def initialize(self):
            pass

    calls = []
    timed_out = False

    async def fake_call(_session, name, arguments, trace):
        nonlocal timed_out
        calls.append((name, arguments))
        if name == "send_command":
            timed_out = True
            raise runner.ToolFailure(
                name,
                {
                    "status": "outcome_unknown",
                    "error": {
                        "code": "TIMEOUT",
                        "message": "send did not return",
                        "details": {"outcome_unknown": True},
                    },
                },
            )
        if name == "command_status":
            if timed_out:
                raise AssertionError("rescue capture must bypass blocked command_status")
            return {
                "document": "Test.dwg",
                "document_id": 2,
                "binding": {"session_id": "test", "process_id": 100, "hwnd": 10, "document_id": 2},
            }
        if name in {"cad_connect", "new_drawing"}:
            return {
                "document": "Test.dwg",
                "binding": {
                    "session_id": "test",
                    "process_id": 100,
                    "hwnd": 10,
                    "document_id": 1 if name == "cad_connect" else 2,
                },
            }
        if name == "capture_view":
            return {"scope": "window", "saved_path": arguments["save_path"]}
        return {"ok": True}

    monkeypatch.setattr(runner, "stdio_client", fake_stdio)
    monkeypatch.setattr(runner, "ClientSession", FakeSession)
    monkeypatch.setattr(runner, "call_tool", fake_call)
    suite = {
        "cases": [
            {
                "name": "blocked",
                "steps": [{"text": "PLUGIN_TEST"}],
                "expected_entities": [{"type": "circle", "count": 1}],
            },
            {"name": "must-not-run", "steps": [{"text": "SECOND_TEST"}]},
        ]
    }

    exit_code = await runner.run_suite(suite, tmp_path / "suite.json", tmp_path, 1)

    report = json.loads((tmp_path / "summary.json").read_text(encoding="utf-8"))
    case = report["cases"][0]
    assert exit_code == 1
    assert report["status"] == "unknown"
    assert case["status"] == "unknown"
    assert case["capture"]["window_only"] is True
    assert case["capture"]["document_verified"] is False
    assert case["capture"]["usable_as_pass_evidence"] is False
    assert case["screenshot"].endswith("-failure.png")
    assert report["not_run"] == ["must-not-run"]
    assert [name for name, _ in calls].count("send_command") == 1
    send_index = next(i for i, (name, _) in enumerate(calls) if name == "send_command")
    assert [name for name, _ in calls[send_index + 1 :]] == ["command_receipt", "capture_view"]


def test_width_assertion_never_accepts_missing_or_null():
    runner.assert_geometry({"handle": "312", "constant_width": 2.5}, {"constant_width": 2.5})
    for entity in (
        {"handle": "312"},
        {"handle": "312", "constant_width": None},
        {"handle": "312", "constant_width": 0},
    ):
        with pytest.raises(AssertionError):
            runner.assert_geometry(entity, {"constant_width": 2.5})


def test_suite_accepts_explicit_selection_termination_and_width(tmp_path):
    path = tmp_path / "suite.json"
    path.write_text(
        json.dumps(
            {
                "cases": [
                    {
                        "name": "width",
                        "steps": [{"text": "Y40", "responses": ["2.5", "selection", ""]}],
                        "expected_entities": [{"type": "polyline", "count": 2, "constant_width": 2.5}],
                    }
                ]
            }
        )
    )
    suite = runner.load_suite(path)
    assert suite["cases"][0]["steps"][0]["responses"][-1] == ""


def page(start, scanned, total, items=(), **changes):
    stop = start + scanned
    return {
        "cursor": start,
        "scanned": scanned,
        "total_in_modelspace": total,
        "entities": list(items),
        "matched": len(items),
        "scan_complete": stop == total,
        "has_more": stop < total,
        "next_cursor": stop if stop < total else None,
        "read_error_count": 0,
        "modelspace_changed": False,
        **changes,
    }


async def test_unknown_incomplete_page_cannot_pass_zero_count(monkeypatch):
    call = AsyncMock(return_value=page(0, 1, 1, read_error_count=1, scan_complete=False))
    monkeypatch.setattr(runner, "call_tool", call)
    with pytest.raises(runner.ToolFailure) as err:
        await runner.assert_entities(None, {"type": "circle", "count": 0}, [])
    assert err.value.uncertain


async def test_resume_empty_scan_window_and_validate_full_acdb_type(monkeypatch):
    call = AsyncMock(
        side_effect=[
            page(0, 2, 3, scan_truncated=True),
            page(2, 1, 3, [{"handle": "F", "object_name": "AcDbBlockReference"}]),
        ]
    )
    monkeypatch.setattr(runner, "call_tool", call)
    result = await runner.assert_entities(None, {"type": "AcDbBlockReference", "count": 1}, [])
    assert result["handles"] == ["F"]
    assert [c.args[2]["cursor"] for c in call.await_args_list] == [0, 2]
    assert call.await_args.args[2]["types"] == ["AcDbBlockReference"]


@pytest.mark.parametrize(
    "second",
    [
        page(1, 1, 2, [{"handle": "f"}]),
        page(1, 1, 2, [{}]),
        page(1, 1, 3, [{"handle": "E"}]),
        page(1, 1, 2, [{"handle": "E"}], scan_complete=False),
    ],
)
async def test_failure_to_prove_count_is_unknown(monkeypatch, second):
    call = AsyncMock(side_effect=[page(0, 1, 2, [{"handle": "F"}]), second])
    monkeypatch.setattr(runner, "call_tool", call)
    with pytest.raises(runner.ToolFailure) as err:
        await runner.assert_entities(None, {"type": "circle", "count": 2}, [])
    assert err.value.uncertain


def test_setup_requires_same_host_and_a_new_document():
    binding = {"session_id": "s", "process_id": 100, "hwnd": 10, "document_id": 1}
    with pytest.raises(runner.ToolFailure):
        runner.require_binding("cad_connect", {})
    for wrong in (binding, {**binding, "document_id": 2, "hwnd": 11}):
        with pytest.raises(runner.ToolFailure):
            runner.require_binding("new_drawing", {"binding": wrong}, previous=binding, new=True)
