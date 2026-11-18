"""Tools that exist only on the Rosalina-MCP link. This slice: ``n3ds_reboot`` (PLAN 4.8).

Gate order is unchanged (PLAN 9.2), so the tool is a CONSOLE tool: it needs the guard's lease like every console tool, and an
UNKNOWN it returns is latched by the gate until a human clears it.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import anyio

from threeds_mcp.link import client as link
from threeds_mcp.link.detect import CAP_REBOOT
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, refused
from threeds_mcp.server.routing import RouteTable, settled_result
from threeds_mcp.server.spec import Kind, ToolSpec

REBOOT_BUDGET = ToolBudget.of(link.RECONNECT_REBOOT_S + 45.0)  # the command, up to 120 s for the link to return, STATUS reads
LinkFactory = Callable[[link.LinkTarget], link.Link]


def _default_factory(target: link.LinkTarget) -> link.Link:
    return link.Link(target)


def build_link_tools(
    routes: RouteTable,
    *,
    link_target: Callable[[], Any] | None = None,
    link_factory: LinkFactory | None = None,
) -> list[ToolSpec]:
    """The link-only tool specs. ``link_target`` returns a ``LinkTarget`` or None (default: the config folder's);
    ``link_factory`` builds the ``Link`` (a test passes one with a fast clock)."""
    factory = link_factory or _default_factory

    async def n3ds_reboot(session: GateSession, force: bool = False) -> ToolResult:
        """Restart the console through the Rosalina-MCP link (link only). OK only after the console is back and its boot
        count is one higher; no return within 120 s is UNKNOWN and latches. While an application runs the console refuses
        (FAILED, code running_title) because the application loses its unsaved state: set force=true only when the user
        has said that is fine. Refused with BUSY during a file or install job, always."""
        decision = await routes.resolve("auto", bit=CAP_REBOOT, link_only=True, tool="n3ds_reboot")
        if decision.refusal is not None:
            return decision.refusal
        target = (link_target or link.default_link_target)()
        if target is None:
            return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")

        def run() -> link.Settled:
            with factory(target) as lk:
                settled = lk.reboot(force)
                routes.note_status(lk.last_status)
                return settled

        settled = await anyio.to_thread.run_sync(run)
        result = settled_result(settled, "reboot", route="link")
        if settled.kind is link.ResultKind.OK or settled.code in {"link_lost", "no_reconnect", "no_restart"}:
            routes.mark_lost("the console was told to restart")  # the next call looks for the fork again
        if result.cls is ResultClass.FAILED and settled.code == "running_title":
            result = ToolResult(result.cls, result.reason,
                                f"{result.text}; an application is running and would lose its unsaved state. Call again with "
                                "force=true only if the user agrees.", result.data, result.latch)
        return result

    return [ToolSpec("n3ds_reboot", n3ds_reboot, Kind.CONSOLE, n3ds_reboot.__doc__ or "", REBOOT_BUDGET)]
