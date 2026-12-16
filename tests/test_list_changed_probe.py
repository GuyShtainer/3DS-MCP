"""The list_changed probe: after probe_unlock a fresh tools/list shows both tools and the notification was sent."""
from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

PROBE = Path(__file__).resolve().parent.parent / "probe" / "mcp" / "list_changed_probe.py"


def test_unlock_adds_the_second_tool_and_notifies(tmp_path: Path) -> None:
    log = tmp_path / "probe.log"
    seen: list[str] = []

    async def run() -> None:
        params = StdioServerParameters(command=sys.executable, args=[str(PROBE), "--log", str(log)])
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                assert [t.name for t in (await session.list_tools()).tools] == ["probe_unlock"]
                await session.call_tool("probe_unlock", {})
                seen.extend(t.name for t in (await session.list_tools()).tools)
                result = await session.call_tool("probe_secret", {})
                seen.append(result.content[0].text)

    anyio.run(run)
    assert seen == ["probe_unlock", "probe_secret", "lantern-42"]
    assert "notify notifications/tools/list_changed" in log.read_text()
