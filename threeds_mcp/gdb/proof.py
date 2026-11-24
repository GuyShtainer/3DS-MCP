"""The resume proof, shared by the GDB tools and the catch session (KIT-PLAN 2.K1, R1.4 (c)).

After a halt expired or a catch connection was lost, the app is proven running only when its frame counter advances
across two reads ``G_FRAME_GAP_S`` apart (PLAN 3.7's g_frame rule); being listed in osdata proves nothing.
"""

from __future__ import annotations

from typing import Protocol

import anyio

from threeds_mcp.gdb.client import GdbError
from threeds_mcp.server.results import Refused, Unknown

G_FRAME_GAP_S = 0.1  # the resume proof: two frame-counter reads this far apart
RESUME_PROOF_LIMIT_S = 10.0  # the proof runs shielded (it may outlive the tool's deadline) but never longer than this


class _Reader(Protocol):
    def resolve_target(self, target: str): ...  # noqa: ANN201 (the client's Target; only .frame_symbol is used)
    async def read(self, target: str, symbol: str, count: int) -> bytes: ...


async def frame_frozen_reason(client: _Reader, target: str, gap_s: float = G_FRAME_GAP_S) -> str:
    """Empty when ``target``'s frame counter advances across two reads; else why it is not proven running."""
    try:
        symbol = client.resolve_target(target).frame_symbol
        if not symbol:
            return f"{target} has no frame counter in its manifest"
        first = await client.read(target, symbol, 4)
        await anyio.sleep(gap_s)
        second = await client.read(target, symbol, 4)
    except (Refused, Unknown, GdbError, OSError, TimeoutError) as exc:
        return f"its frame counter could not be read ({type(exc).__name__}: {exc})"
    if first == second:
        return f"{symbol} did not advance"
    return ""


async def resume_proof(client: _Reader, target: str, limit_s: float = RESUME_PROOF_LIMIT_S, gap_s: float = G_FRAME_GAP_S) -> str:
    """Run the proof once, shielded and bounded by ``limit_s``; empty when proven running, else the reason it is not."""
    with anyio.CancelScope(shield=True):
        with anyio.move_on_after(limit_s) as bound:
            why = await frame_frozen_reason(client, target, gap_s)
    if bound.cancelled_caught:
        return f"the resume proof took longer than {limit_s:.0f} s"
    return why
