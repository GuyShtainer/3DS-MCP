"""Assembly and ``3ds-mcp serve``: the real guard client, the calibration file, placeholders
for every lane that has not landed, and the stdio loop.

stdout belongs to the protocol: logging goes to stderr only, and the SDK's stdio transport
diverts fd 1 to stderr while serving so a stray ``print`` cannot corrupt a frame.
"""

from __future__ import annotations

import logging
import os
import secrets
import string
import sys
from collections.abc import Sequence
from pathlib import Path

import anyio

from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import ir_port, resolve_host
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.deadlines import LOCK_IDLE_RELEASE_S
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import Gate, ServerIdentity
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.spec import ToolSpec
from threeds_mcp.server.tools import build_small_tools
from threeds_mcp.server.unbuilt import (
    HostClock,
    UnbuiltContext,
    UnbuiltFence,
    UnbuiltFiles,
    UnbuiltGdb,
    UnbuiltManifests,
    UnbuiltRun,
    UnbuiltScreens,
)

LOG = logging.getLogger("threeds_mcp.server")
IDLE_CHECK_S = 60.0


async def direct_neutral() -> int:
    """Send neutral straight to the console over UDP (``cli.send_neutral``), off the event loop."""
    from threeds_mcp.cli import send_neutral  # late: cli imports this package for `serve`

    host = resolve_host(None)
    port = ir_port(host)
    return await anyio.to_thread.run_sync(send_neutral, host, port)


def default_console(guard: AsyncGuard | None = None) -> Console:
    """The real console: async guard client + calibration file; unbuilt lanes are placeholders
    (lane H replaces the fence, G gdb, F files, V screens and context, W1 manifests, W2 run)."""
    return Console(
        guard=guard or AsyncGuard(),
        gdb=UnbuiltGdb(),
        files=UnbuiltFiles(),
        screens=UnbuiltScreens(),
        context=UnbuiltContext(),
        clock=HostClock(),
        manifests=UnbuiltManifests(),
        run=UnbuiltRun(),
        calibration=load_calibration(),
        fence=UnbuiltFence(),
        neutral=direct_neutral,
    )


def new_identity() -> ServerIdentity:
    """This process, with a fresh 4-letter bind code (``n3ds_status`` prints it too)."""
    code = "".join(secrets.choice(string.ascii_uppercase) for _ in range(4))
    return ServerIdentity(os.getpid(), "3ds-mcp serve", code)


async def accept_calibration(console: Console) -> bool:
    """HOOK (lane W1): the first accepted calibration file, and any later change of ``digest``,
    is used only after a guard ``confirm`` that shows its widening fields (PLAN 2.1, R2-m6).
    S0 does no confirmation and returns True; W1 fills this in and records the accepted digest."""
    return True


def assemble(
    console: Console,
    *,
    identity: ServerIdentity | None = None,
    extra_specs: Sequence[ToolSpec] = (),
    directory: Path | None = None,
) -> tuple[Registry, Gate]:
    """Wire a gate, a registry and the small tools around ``console``. Lanes pass ``extra_specs``."""
    ident = identity or new_identity()
    registry: Registry
    gate = Gate(console, registered=lambda: registry.names(), identity=ident, directory=directory)
    registry = Registry(gate, console.calibration)
    registry.add(*build_small_tools(console, gate, ident, registry.names))
    registry.add(*extra_specs)
    return registry, gate


async def _idle_releaser(gate: Gate) -> None:
    while True:
        await anyio.sleep(IDLE_CHECK_S)
        if gate.lock.release_if_idle(gate.busy):
            LOG.warning("machine lock released after %.0f min idle", LOCK_IDLE_RELEASE_S / 60)


async def _serve_async() -> None:
    guard = AsyncGuard()
    console = default_console(guard)
    if console.calibration.inert:
        LOG.warning("server inert: %s", console.calibration.reason)
    elif not await accept_calibration(console):
        LOG.warning("calibration not accepted; staying inert")
        console.calibration = console.calibration.as_inert("calibration file not confirmed in the guard window")
    registry, gate = assemble(console)
    server = registry.build_mcp()
    ident = gate.identity
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_idle_releaser, gate)
        try:
            await guard.hello(pid=ident.pid, name=ident.name, code=ident.code)
            await registry.serve_stdio(server)
        finally:
            with anyio.CancelScope(shield=True):
                await guard.aclose()
            gate.lock.release()
            tasks.cancel_scope.cancel()


def serve() -> int:
    """Run the MCP server on stdio until the client disconnects; returns the exit code."""
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="3ds-mcp: %(levelname)s %(message)s")
    anyio.run(_serve_async)
    return 0
