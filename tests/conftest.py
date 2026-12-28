"""Isolate test calls from any server profile or regional rules on this machine."""

import pytest


@pytest.fixture(autouse=True)
def isolated_server_environment(monkeypatch):
    for key in ("CONFIG", "CAD_TYPE", "LOG_LEVEL", "MODULES", "READ_ONLY", "FIRE_RULES", "TOOL_LANGUAGE"):
        monkeypatch.delenv(f"CAD_MCP_ODD_{key}", raising=False)
