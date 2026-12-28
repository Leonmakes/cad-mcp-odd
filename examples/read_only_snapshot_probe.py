"""Capture two read-only snapshots of an explicitly named running CAD target.

No command injection, document closing/opening, save, undo, zoom or GUI input.
"""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def probe(args):
    root = Path(__file__).resolve().parents[1]
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=False)
    env = {
        **os.environ,
        "PYTHONIOENCODING": "utf-8",
        "PYTHONPATH": str(root / "src"),
        "CAD_MCP_ODD_OUTPUT_DIR": str(output),
    }
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "cad_mcp_odd", "--read-only", "--log-level", "ERROR"],
        cwd=str(root),
        env=env,
    )
    report = {"status": "unknown", "read_only": True, "calls": []}

    async def call(session, name, arguments):
        result = await session.call_tool(name, arguments)
        payload = json.loads(next(x.text for x in result.content if x.type == "text"))
        report["calls"].append(dict(tool=name, arguments=arguments, result=payload))
        if result.is_error:
            raise RuntimeError(json.dumps(payload, ensure_ascii=False))
        return payload

    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                connected = await call(session, "cad_connect", {"launch_if_absent": False})
                binding = connected["binding"]
                if (
                    binding["process_id"] != args.process_id
                    or binding["document"].casefold() != args.document.casefold()
                ):
                    raise RuntimeError("Explicit CAD process/document does not match; no snapshot attempted")
                snapshots = []
                for _ in range(2):
                    snapshots.append(
                        await call(
                            session,
                            "drawing_snapshot",
                            {
                                "expected_binding": binding,
                                "sentinels": dict(item.split("=", 1) for item in args.sentinel),
                            },
                        )
                    )
                report["diff"] = await call(
                    session,
                    "diff_snapshots",
                    {"before_id": snapshots[0]["snapshot_id"], "after_id": snapshots[1]["snapshot_id"]},
                )
                report["final_status"] = await call(session, "cad_status", {})
                report["status"] = "read_completed"
    except Exception as exc:
        report["error"] = str(exc)
    with (output / "probe.json").open("x", encoding="utf-8") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
    print(json.dumps({"status": report["status"], "output": str(output / "probe.json")}, ensure_ascii=False))
    return 0 if report["status"] == "read_completed" else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--process-id", type=int, required=True)
    parser.add_argument("--document", required=True)
    parser.add_argument("--sentinel", action="append", default=[])
    parser.add_argument("--output", type=Path, required=True)
    raise SystemExit(asyncio.run(probe(parser.parse_args())))
