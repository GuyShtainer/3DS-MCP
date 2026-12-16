"""Stdio MCP probe: does a client re-read tools/list after notifications/tools/list_changed? See README.md."""
from __future__ import annotations

import argparse
import time
from pathlib import Path

from mcp.server import MCPServer
from mcp.server.mcpserver import Context

SECRET_WORD = "lantern-42"


def build_server(log_path: Path | None) -> MCPServer:
    """Build the probe server; every request it receives is appended to ``log_path`` as 'time request <method>'."""
    server = MCPServer("list-changed-probe", log_level="WARNING")

    def log(line: str) -> None:
        if log_path is not None:
            with log_path.open("a", encoding="utf-8") as handle:
                handle.write(f"{time.time():.3f} {line}\n")

    async def log_request(ctx, call_next):
        log(f"request {ctx.method}")
        return await call_next(ctx)

    server.middleware.append(log_request)

    def probe_secret() -> str:
        """Returns the secret word."""
        return SECRET_WORD

    async def probe_unlock(ctx: Context) -> str:
        """Unlocks a second tool and sends tools/list_changed."""
        server.add_tool(probe_secret, name="probe_secret")
        await ctx.request_context.session.send_tool_list_changed()
        log("notify notifications/tools/list_changed")
        return "unlocked"

    server.add_tool(probe_unlock, name="probe_unlock")
    return server


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--log", type=Path, default=None)
    build_server(parser.parse_args().log).run("stdio")
