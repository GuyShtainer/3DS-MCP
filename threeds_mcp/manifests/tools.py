"""The ``n3ds_manifest_accept`` tool.

Kind CONSOLE (not SAFETY, not LOCAL), on purpose: accepting a manifest widens what the server may do, and the
confirm prompt lives in the guard window. As a CONSOLE tool it passes all gate steps, so it is refused while
the latch is set or no grant is active, and it queues behind a running macro instead of opening a second
prompt in the middle of one (R2-m3: one prompt at a time). It sends nothing to the console itself.
"""

from __future__ import annotations

from threeds_mcp.manifests.registry import ManifestRegistry
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ToolResult, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

CONFIRM_BOUND_S = 130.0  # the guard client's confirm reply bound (asyncguard.confirm)
ACCEPT_BUDGET = ToolBudget.of(CONFIRM_BOUND_S + 5.0)


def build_manifest_tools(registry: ManifestRegistry) -> list[ToolSpec]:
    """Return the manifest ``ToolSpec`` list for ``app.assemble(extra_specs=...)``."""

    async def n3ds_manifest_accept(session: GateSession, name: str) -> ToolResult:
        """Ask the human, in the guard window, to accept the pending manifest ``name``."""
        outcome = await registry.accept(name, session)
        if not outcome.accepted:
            if getattr(outcome, "needs_human", False):
                return refused(Reason.NEEDS_HUMAN, f"manifest '{name}': {outcome.reason}")
            return refused(Reason.BAD_ARGUMENT, f"manifest '{name}': {outcome.reason}")
        return ok(f"manifest '{name}' accepted" + (f" ({outcome.reason})" if outcome.reason else ""), name=name)

    return [
        ToolSpec(
            "n3ds_manifest_accept",
            n3ds_manifest_accept,
            Kind.CONSOLE,
            "Ask the user to accept a manifest that is new or whose safety-relevant fields changed. "
            "The question appears in the guard window; only an explicit yes counts.",
            budget=ACCEPT_BUDGET,
            reasons=frozenset({Reason.NEEDS_HUMAN}),
        )
    ]
