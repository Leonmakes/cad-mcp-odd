"""Run a read-only MCP round trip with synthetic room geometry. No CAD or optional extras."""

import asyncio
import json
import os
import sys
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client


async def main() -> None:
    directory = Path(__file__).resolve().parent
    params = json.loads((directory / "fire_rooms.json").read_text(encoding="utf-8"))
    params["rules_path"] = str(directory / "fire_rules_demo.json")
    # Keep user configuration and other modules out of this self-contained example.
    env = {k: v for k, v in os.environ.items() if not k.startswith("CAD_MCP_ODD_")}
    server = StdioServerParameters(
        command=sys.executable,
        env=env,
        args=["-m", "cad_mcp_odd", "--read-only", "--modules", "fire", "--log-level", "ERROR"],
    )
    async with stdio_client(server) as (reader, writer), ClientSession(reader, writer) as mcp:
        await mcp.initialize()
        result = await mcp.call_tool("suggest_fire_device_layout", params)
        if result.is_error:
            raise RuntimeError(result.content)
        body = json.loads(result.content[0].text)
        if (
            body["drawn_total"]
            or body["compliance_verified"]
            or body["source"] != "rooms"
            or body["rules_origin"] != "custom"
            or body["total_area"] != 44
        ):
            raise RuntimeError("Unexpected preview response")
        print(
            json.dumps(
                {
                    "status": body["status"],
                    "area_m2": body["total_area"],
                    "units": body["units"],
                    "points": body["devices"]["demo"]["points"],
                    "compliance_verified": body["compliance_verified"],
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    asyncio.run(main())
