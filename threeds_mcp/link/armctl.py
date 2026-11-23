"""What the Mac does about services the link armed (M5-1 lane B; PLAN 2.5, 9.2). The Mac stops only a service the link started
(byte 2), never one started by hand (1). Functions over a ``Link``; the byte readings are in ``armstate``."""

from __future__ import annotations

from threeds_mcp.link import frames
from threeds_mcp.link.armstate import armed_bits
from threeds_mcp.link.client import Link, ResultKind, Settled


def _read_status(lk: Link) -> Settled:
    return lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())


def release_link_armed(lk: Link) -> Settled | None:
    """Bulk jobs disarm first (PLAN 2.5, ruling Q1): ``DISARM`` what bytes 110 and 111 say the link armed (input with the neutral
    step, which ``Link.arm`` runs), then read STATUS again. Returns ``None`` when nothing was the link's or all of it stopped,
    else the ``Settled`` that says why the job must not start (a failed read, a failed or unproven ``DISARM`` which keeps its
    kind, a service still on). A service on by hand (1) is left alone: the caller's own check refuses it as before."""
    seen = _read_status(lk)
    if seen.kind is not ResultKind.OK:
        return seen
    bits = armed_bits(seen.value)  # type: ignore[arg-type]
    if not bits:
        return None
    done = lk.arm(bits, disarm=True)
    if done.kind is not ResultKind.OK:
        return done
    again = _read_status(lk)
    if again.kind is not ResultKind.OK:
        return again
    left = armed_bits(again.value)  # type: ignore[arg-type]
    if left:
        return Settled(ResultKind.FAILED, "still_on", "status_byte", f"DISARM was answered but STATUS still says bits {left} are the link's")
    return None


__all__ = ["release_link_armed"]
