"""Run a JSON command suite through the local MCP server in a new CAD drawing.

Usage (AutoCAD must already be running):
    python examples/plugin_test_runner.py
    python examples/plugin_test_runner.py my_suite.json --output-dir E:/test-runs/run-001

Entity expectations are absolute counts in the new test drawing. Commands run
serially; the first failed or unknown case stops the suite. Nothing is retried,
cancelled, closed, or erased automatically. A case without entity assertions is
recorded as unknown, because an idle command line alone is not a test verdict.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import sys
import uuid
from contextvars import ContextVar
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from cad_mcp_odd.commands import normalize_text
from cad_mcp_odd.errors import CadError
from cad_mcp_odd.inputs import BindingInput

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUITE = Path(__file__).with_name("plugin_smoke_suite.json")
GEOMETRY_FIELDS = {"radius", "length", "center", "start", "end", "constant_width"}
EXPECTED_BINDING: ContextVar[dict[str, Any] | None] = ContextVar("runner_binding", default=None)


class ToolFailure(RuntimeError):
    def __init__(self, tool: str, payload: dict[str, Any], *, uncertain: bool = False):
        self.tool = tool
        self.payload = payload
        error = payload.get("error", {})
        details = error.get("details", {})
        self.uncertain = bool(
            uncertain
            or details.get("outcome_unknown")
            or payload.get("status") in {"timeout", "outcome_unknown", "document_changed"}
            or error.get("code") in {"TIMEOUT", "COM_DISCONNECTED"}
        )
        super().__init__(error.get("message") or f"{tool} failed")


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def without_image_data(value: Any) -> Any:
    """JSON reports contain image paths/metadata, never embedded base64 images."""
    if isinstance(value, dict):
        return {key: without_image_data(item) for key, item in value.items() if key != "data"}
    if isinstance(value, list):
        return [without_image_data(item) for item in value]
    return value


def tool_payload(result: Any) -> dict[str, Any]:
    for block in result.content:
        if getattr(block, "type", None) == "text":
            try:
                payload = json.loads(block.text)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(payload, dict):
                return without_image_data(payload)
    raise RuntimeError("MCP response did not contain a JSON object")


async def call_tool(
    session: ClientSession, name: str, arguments: dict[str, Any], trace: list[dict[str, Any]]
) -> dict[str, Any]:
    if EXPECTED_BINDING.get() is not None and name not in {
        "cad_connect",
        "cad_status",
        "cad_bind_session",
        "command_receipt",
    }:
        arguments = {**arguments, "expected_binding": EXPECTED_BINDING.get()}
    record: dict[str, Any] = {"tool": name, "arguments": arguments, "started_at": utc_now()}
    trace.append(record)
    try:
        result = await session.call_tool(name, arguments)
        payload = tool_payload(result)
    except Exception as exc:
        record.update(finished_at=utc_now(), transport_error=str(exc))
        raise ToolFailure(
            name,
            {"error": {"message": str(exc), "details": {"outcome_unknown": True}}},
            uncertain=True,
        ) from exc
    record.update(finished_at=utc_now(), result=payload)
    if result.is_error or payload.get("ok") is False:
        raise ToolFailure(name, payload)
    return payload


def expectations_for(case: dict[str, Any]) -> list[dict[str, Any]]:
    expected = case.get("expected_entities", [])
    return [expected] if isinstance(expected, dict) else expected


def load_suite(path: Path) -> dict[str, Any]:
    suite = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(suite, dict) or not isinstance(suite.get("cases"), list) or not suite["cases"]:
        raise ValueError("Suite must be an object containing a nonempty cases array")
    names: set[str] = set()
    for case in suite["cases"]:
        if not isinstance(case, dict) or not isinstance(case.get("name"), str) or not case["name"].strip():
            raise ValueError("Every case needs a nonempty name")
        if case["name"] in names:
            raise ValueError(f"Duplicate case name: {case['name']}")
        names.add(case["name"])
        if not isinstance(case.get("steps"), list) or not case["steps"]:
            raise ValueError(f"{case['name']}: steps must be a nonempty array")
        for step in case["steps"]:
            if not isinstance(step, dict) or set(step) - {"text", "mode", "wait", "responses"}:
                raise ValueError(f"{case['name']}: each step accepts text, mode, wait, responses only")
            if not isinstance(step.get("text"), str):
                raise ValueError(f"{case['name']}: step text must be a string")
            if step.get("mode", "command") not in {"command", "input"}:
                raise ValueError(f"{case['name']}: mode must be command or input")
            if not isinstance(step.get("wait", False), bool):
                raise ValueError(f"{case['name']}: wait must be a boolean")
            try:
                normalize_text(
                    step["text"],
                    mode=step.get("mode", "command"),
                    append_enter=True,
                    responses=step.get("responses"),
                )
            except CadError as exc:
                raise ValueError(f"{case['name']}: {exc.message}") from exc
        expected_items = expectations_for(case)
        if not isinstance(expected_items, list):
            raise ValueError(f"{case['name']}: expected_entities must be an object or array")
        for expected in expected_items:
            if not isinstance(expected, dict):
                raise ValueError(f"{case['name']}: invalid entity expectation")
            if set(expected) - {"type", "count", "tolerance", *GEOMETRY_FIELDS}:
                raise ValueError(f"{case['name']}: unsupported entity expectation field")
            if not isinstance(expected.get("type"), str) or not expected["type"].strip():
                raise ValueError(f"{case['name']}: expectation needs an entity type")
            count = expected.get("count")
            if isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError(f"{case['name']}: count must be a nonnegative integer")
            tolerance = expected.get("tolerance", 1e-6)
            if (
                isinstance(tolerance, bool)
                or not isinstance(tolerance, (int, float))
                or not math.isfinite(tolerance)
                or tolerance < 0
            ):
                raise ValueError(f"{case['name']}: tolerance must be finite and nonnegative")
            for key in GEOMETRY_FIELDS & expected.keys():
                values = expected[key] if key in {"center", "start", "end"} else [expected[key]]
                if (
                    not isinstance(values, list)
                    or not values
                    or any(
                        isinstance(value, bool)
                        or not isinstance(value, (int, float))
                        or not math.isfinite(value)
                        for value in values
                    )
                ):
                    raise ValueError(f"{case['name']}: {key} must contain finite numbers")
                if key in {"center", "start", "end"} and len(values) not in {2, 3}:
                    raise ValueError(f"{case['name']}: {key} must have 2 or 3 coordinates")
                if count == 0:
                    raise ValueError(f"{case['name']}: geometry assertions require count > 0")
    return suite


def require_binding(
    tool: str,
    payload: dict[str, Any],
    *,
    previous: dict[str, Any] | None = None,
    new: bool = False,
) -> dict[str, Any]:
    """Never let an older or unbound server redirect the suite to a user's drawing."""
    try:
        current = BindingInput.model_validate(payload.get("binding")).model_dump(exclude_none=True)
        if previous:
            for key in ("session_id", "process_id", "hwnd"):
                if previous[key] != current[key]:
                    raise ValueError(f"CAD host changed ({key})")
            if (current["document_id"] != previous["document_id"]) != new:
                raise ValueError("Unexpected document identity")
        return current
    except ValueError as exc:
        raise ToolFailure(
            tool, {"error": {"message": f"Missing or inconsistent binding: {exc}"}}, uncertain=True
        ) from exc


async def assert_document(
    session: ClientSession, document: str, document_id: int, trace: list[dict[str, Any]]
) -> dict[str, Any]:
    status = await call_tool(session, "command_status", {}, trace)
    if status.get("document_id") != document_id or status.get("document") != document:
        raise ToolFailure(
            "command_status",
            {"status": "document_changed", "error": {"message": "Active document changed; suite stopped"}},
            uncertain=True,
        )
    return status


def assert_geometry(entity: dict[str, Any], expected: dict[str, Any]) -> None:
    tolerance = expected.get("tolerance", 1e-6)
    for field in GEOMETRY_FIELDS & expected.keys():
        actual = entity.get(field)
        wanted = expected[field]
        if isinstance(wanted, list):
            wanted = wanted + [0.0] if len(wanted) == 2 else wanted
            valid = (
                isinstance(actual, list)
                and len(actual) == len(wanted)
                and all(
                    isinstance(value, (int, float))
                    and math.isclose(value, target, rel_tol=0, abs_tol=tolerance)
                    for value, target in zip(actual, wanted, strict=True)
                )
            )
        else:
            valid = isinstance(actual, (int, float)) and math.isclose(
                actual, wanted, rel_tol=0, abs_tol=tolerance
            )
        if not valid:
            raise AssertionError(f"Entity {entity.get('handle')}: {field} expected {wanted}, got {actual}")


async def assert_entities(
    session: ClientSession, expected: dict[str, Any], trace: list[dict[str, Any]]
) -> dict[str, Any]:
    kind = expected["type"]
    cursor = 0
    total = None
    entities: dict[str, dict[str, Any]] = {}

    def incomplete(message: str) -> ToolFailure:
        return ToolFailure("query_entities", {"error": {"message": message}}, uncertain=True)

    while True:
        page = await call_tool(
            session,
            "query_entities",
            {
                "types": [kind],
                "geometry": bool(GEOMETRY_FIELDS & expected.keys()),
                "limit": 1000,
                "cursor": cursor,
                "max_scan": 5000,
            },
            trace,
        )
        if EXPECTED_BINDING.get():
            require_binding("query_entities", page, previous=EXPECTED_BINDING.get())
        if total is None:
            total = page.get("total_in_modelspace")
        scanned = page.get("scanned")
        items = page.get("entities")
        if (
            type(total) is not int
            or total < 0
            or total != page.get("total_in_modelspace")
            or page.get("modelspace_changed") is not False
            or page.get("read_error_count") != 0
            or page.get("cursor") != cursor
            or type(scanned) is not int
            or scanned < 0
            or cursor + scanned > total
            or not isinstance(items, list)
            or len(items) != page.get("matched")
            or len(items) > scanned
        ):
            raise incomplete("Incomplete or changed ModelSpace; cannot prove count")
        for item in items:
            handle = item.get("handle")
            if not isinstance(handle, str) or not handle.strip() or handle.upper() in entities:
                raise incomplete("Missing or repeated entity handle")
            entities[handle.upper()] = item
        if not page.get("has_more"):
            if (
                cursor + scanned != total
                or not page.get("scan_complete")
                or page.get("next_cursor") is not None
            ):
                raise incomplete("Scan stopped before reaching the end")
            break
        if scanned <= 0 or page.get("next_cursor") != cursor + scanned or cursor + scanned >= total:
            raise incomplete("Invalid pagination cursor")
        cursor += scanned

    if len(entities) != expected["count"]:
        raise AssertionError(f"{kind}: expected {expected['count']} entities, got {len(entities)}")
    for entity in entities.values():
        if entity.get("geometry_error") and GEOMETRY_FIELDS & expected.keys():
            raise incomplete(f"Cannot read geometry of {entity['handle']}")
        assert_geometry(entity, expected)
    return {"expected": expected, "status": "passed", "handles": list(entities)}


async def take_screenshot(
    session: ClientSession,
    target: Path,
    document: str,
    document_id: int,
    trace: list[dict[str, Any]],
    *,
    verify_document: bool = True,
) -> dict[str, Any]:
    """Capture normal evidence or an explicitly unverified rescue window.

    A command can block COM reads while PrintWindow still works. Failure
    diagnostics must not query command_status first, since doing so would put
    the rescue capture behind the same blocked STA queue. The rescue image may
    show a changed document and is never used to establish a passing verdict.
    """
    if verify_document:
        await assert_document(session, document, document_id, trace)
    capture = await call_tool(
        session,
        "capture_view",
        {"scope": "window", "zoom_extents": False, "save_path": str(target), "overwrite": False},
        trace,
    )
    capture.update(
        document_verified=capture.get("document_verified", False),
        document_checked_before_capture=verify_document,
        window_only=True,
        document_check="before_capture" if verify_document else "skipped_for_failure_diagnostics",
        usable_as_pass_evidence=False,
    )
    return capture


def write_report(path: Path, report: dict[str, Any]) -> None:
    path.write_text(json.dumps(without_image_data(report), ensure_ascii=False, indent=2), encoding="utf-8")


async def run_suite(suite: dict[str, Any], suite_path: Path, output_dir: Path, timeout: float) -> int:
    binding_token = EXPECTED_BINDING.set(None)
    run_id = uuid.uuid4().hex
    report: dict[str, Any] = {
        "run_id": run_id,
        "suite": str(suite_path),
        "started_at": utc_now(),
        "status": "running",
        "output_dir": str(output_dir),
        "setup": [],
        "cases": [],
        "notes": [
            "Counts are absolute in the new test drawing.",
            "Idle is not a plugin success verdict.",
            "No command is retried or automatically cancelled; first failure/unknown stops the suite.",
        ],
    }
    summary_path = output_dir / "summary.json"
    write_report(summary_path, report)
    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONPATH"] = str(PROJECT_ROOT / "src") + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["CAD_MCP_ODD_OUTPUT_DIR"] = str(output_dir)
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cad_mcp_odd", "--log-level", "ERROR"],
        env=env,
        cwd=str(PROJECT_ROOT),
    )
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                connected = await call_tool(
                    session, "cad_connect", {"launch_if_absent": False}, report["setup"]
                )
                original = require_binding("cad_connect", connected)
                EXPECTED_BINDING.set(original)
                created = await call_tool(session, "new_drawing", {}, report["setup"])
                fresh = require_binding("new_drawing", created, previous=original, new=True)
                EXPECTED_BINDING.set(fresh)
                document = created.get("document")
                state = await call_tool(session, "command_status", {}, report["setup"])
                document_id = state.get("document_id")
                if not document or state.get("document") != document or not isinstance(document_id, int):
                    raise ToolFailure(
                        "new_drawing",
                        {"error": {"message": "Cannot bind the newly created test drawing"}},
                        uncertain=True,
                    )
                report["document"] = document
                report["document_id"] = document_id
                binding = require_binding("command_status", state, previous=fresh)
                if binding["document_id"] != document_id:
                    raise ToolFailure(
                        "command_status", {"error": {"message": "Inconsistent document ID"}}, uncertain=True
                    )
                EXPECTED_BINDING.set(binding)
                report["binding"] = binding
                await call_tool(
                    session,
                    "wait_for_idle",
                    {"timeout_seconds": timeout, "document_id": document_id},
                    report["setup"],
                )
                for index, case in enumerate(suite["cases"], start=1):
                    result: dict[str, Any] = {
                        "name": case["name"],
                        "status": "running",
                        "started_at": utc_now(),
                        "calls": [],
                        "assertions": [],
                    }
                    report["cases"].append(result)
                    trace = result["calls"]
                    screenshot = output_dir / f"{index:03d}-{uuid.uuid4().hex[:8]}.png"
                    try:
                        await assert_document(session, document, document_id, trace)
                        for step_index, step in enumerate(case["steps"], start=1):
                            request_id = f"{run_id}-{index}-{step_index}"
                            try:
                                await call_tool(
                                    session,
                                    "send_command",
                                    {
                                        "text": step["text"],
                                        "mode": step.get("mode", "command"),
                                        "responses": step.get("responses"),
                                        "wait": step.get("wait", False),
                                        "timeout_seconds": timeout,
                                        "expected_document": document,
                                        "document_id": document_id,
                                        "request_id": request_id,
                                    },
                                    trace,
                                )
                            finally:
                                try:
                                    receipt = await call_tool(
                                        session, "command_receipt", {"request_id": request_id}, trace
                                    )
                                    result.setdefault("receipts", []).append(receipt)
                                except Exception as receipt_error:
                                    result.setdefault("receipt_errors", []).append(str(receipt_error))
                        await call_tool(
                            session,
                            "wait_for_idle",
                            {"timeout_seconds": timeout, "document_id": document_id},
                            trace,
                        )
                        await assert_document(session, document, document_id, trace)
                        expected_items = expectations_for(case)
                        for expected in expected_items:
                            result["assertions"].append(await assert_entities(session, expected, trace))
                        result["capture"] = await take_screenshot(
                            session, screenshot, document, document_id, trace
                        )
                        result["screenshot"] = str(screenshot)
                        result["status"] = "passed" if expected_items else "unknown"
                        if not expected_items:
                            result["reason"] = (
                                "No entity assertions supplied; command success has not been established"
                            )
                    except AssertionError as exc:
                        result.update(status="failed", reason=str(exc))
                    except ToolFailure as exc:
                        result.update(
                            status="unknown" if exc.uncertain else "failed",
                            reason=str(exc),
                            error=exc.payload,
                        )
                    except Exception as exc:
                        result.update(status="unknown", reason=str(exc))
                    if result["status"] != "passed" and "screenshot" not in result:
                        try:
                            # Use a distinct path: a previous capture may have
                            # written its file even if its response was lost.
                            failure_screenshot = screenshot.with_name(screenshot.stem + "-failure.png")
                            result["capture"] = await take_screenshot(
                                session,
                                failure_screenshot,
                                document,
                                document_id,
                                trace,
                                verify_document=False,
                            )
                            result["screenshot"] = str(failure_screenshot)
                        except Exception as capture_exc:
                            result["capture_error"] = str(capture_exc)
                    result["finished_at"] = utc_now()
                    write_report(summary_path, report)
                    print(f"{case['name']}: {result['status']}", flush=True)
                    if result["status"] != "passed":
                        report["status"] = result["status"]
                        report["not_run"] = [remaining["name"] for remaining in suite["cases"][index:]]
                        break
                else:
                    report["status"] = "passed"
    except Exception as exc:
        report.update(status="unknown", setup_error=str(exc))
    finally:
        EXPECTED_BINDING.reset(binding_token)
        report["finished_at"] = utc_now()
        write_report(summary_path, report)
    print(f"Report: {summary_path}", flush=True)
    return 0 if report["status"] == "passed" else 1


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("suite", nargs="?", type=Path, default=DEFAULT_SUITE)
    parser.add_argument(
        "--output-dir", type=Path, help="New report directory; an existing directory is rejected"
    )
    parser.add_argument("--timeout-seconds", type=float, default=30.0)
    args = parser.parse_args()
    if not math.isfinite(args.timeout_seconds) or not 0 < args.timeout_seconds <= 300:
        parser.error("--timeout-seconds must be in (0, 300]")
    suite_path = args.suite.resolve()
    try:
        suite = load_suite(suite_path)
        output_dir = args.output_dir or PROJECT_ROOT / "output" / "plugin-tests" / (
            datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        )
        output_dir = output_dir.resolve()
        output_dir.mkdir(parents=True, exist_ok=False)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    return asyncio.run(run_suite(suite, suite_path, output_dir, args.timeout_seconds))


if __name__ == "__main__":
    raise SystemExit(main())
