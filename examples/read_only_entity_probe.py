"""Read selected handles through real MCP without commands, new drawings or saves.

Requires the existing CAD process and drawing path to match explicit arguments.
Output is a new JSON evidence file; existing files are never replaced.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def probe(args) -> int:
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONPATH": str(root / "src")}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cad_mcp_odd", "--read-only", "--log-level", "ERROR"],
        cwd=str(root),
        env=env,
    )
    report = {
        "started_at": datetime.now(UTC).isoformat(),
        "read_only": True,
        "expected_process_id": args.process_id,
        "expected_path": str(args.document.resolve()),
        "calls": [],
        "status": "unknown",
    }

    async def call(session, name, arguments):
        result = await session.call_tool(name, arguments)
        payload = json.loads(next(x.text for x in result.content if x.type == "text"))
        report["calls"].append({"tool": name, "arguments": arguments, "result": payload})
        if result.is_error:
            raise RuntimeError(json.dumps(payload, ensure_ascii=False))
        return payload

    # Reserve a new evidence file before contacting CAD.
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as stream:
        try:
            async with stdio_client(params) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    connected = await call(session, "cad_connect", {"launch_if_absent": False})
                    binding = connected["binding"]
                    if binding["process_id"] != args.process_id or os.path.normcase(
                        binding["path"]
                    ) != os.path.normcase(str(args.document.resolve())):
                        raise RuntimeError(
                            "Connected CAD does not match the explicit target; no entities queried"
                        )
                    entities = []
                    for handle in args.handles:
                        entities.append(
                            await call(session, "get_entity", {"handle": handle, "expected_binding": binding})
                        )
                    report["entities"] = entities
                    report["final_status"] = await call(session, "cad_status", {})
                    # Validate the supplied binding is still current with a guarded read.
                    await call(session, "command_status", {"expected_binding": binding})
                    report["status"] = "read_completed"
        except Exception as exc:
            report["error"] = str(exc)
        finally:
            report["finished_at"] = datetime.now(UTC).isoformat()
            json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({"status": report["status"], "output": str(args.output)}, ensure_ascii=False))
    return 0 if report["status"] == "read_completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--process-id", type=int, required=True)
    parser.add_argument("--document", type=Path, required=True)
    parser.add_argument("--handles", nargs="+", required=True)
    parser.add_argument("--output", type=Path, required=True)
    raise SystemExit(asyncio.run(probe(parser.parse_args())))
