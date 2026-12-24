"""What the Mac does about services the link armed (M5-1 lane B; PLAN 2.5, 9.2). The Mac stops only a service the link started
(byte 2), never one started by hand (1). Functions over a ``Link``; the byte readings are in ``armstate``."""

from __future__ import annotations

from threeds_mcp.link import frames
from threeds_mcp.link.armstate import armed_bits
from threeds_mcp.link.client import Link, ResultKind, Settled


def _read_status(lk: Link) -> Settled:
    return lk.read_only(frames.ROLE_CONTROL, lambda client: lk._observed(client.status_info()))  # noqa: SLF001


def _names(bits: int) -> str:
    return " and ".join(name for name, bit in (("input", 1), ("the debugger", 2)) if bits & bit)


def release_link_armed_bits(lk: Link, budget_s: float | None = None, *, arm_carried: bool = False) -> tuple[Settled | None, int]:
    """``release_link_armed`` and the ARM bits whose ``DISARM`` was answered OK (0 when nothing was stopped). A caller that refuses
    for another reason afterwards says what changed with ``after_disarm``. ``budget_s`` is the time the caller has left: the
    ``DISARM``'s settle never runs past it (M5-1 B fix 2, S-1). ``arm_carried`` is True for a console with CAP_ARM: a byte 110
    or 111 that STATUS does not carry or cannot read then ends REFUSED ``arm_unreadable`` before any ``DISARM`` (N4)."""
    return _release(lk, budget_s, arm_carried)


def _refused_unreadable() -> Settled:
    return Settled(ResultKind.REFUSED, "arm_unreadable", "nothing_sent",
                   "STATUS byte 110 or 111 (who started input and the debugger) cannot be read on this console, so the job cannot tell what "
                   "the link armed; nothing was stopped. Restart the link from the Rosalina menu (the Rosalina-MCP page), or reboot the console")


def after_disarm(settled: Settled, stopped: int) -> Settled:
    """A REFUSED that comes after a ``DISARM`` already stopped the link's service is FAILED, naming what was stopped: REFUSED
    means nothing changed (M5-1 B S5). Every other kind, and a call that stopped nothing, passes through."""
    if not stopped or settled.kind is not ResultKind.REFUSED:
        return settled
    note = f"before that the link's {_names(stopped)} was stopped (DISARM), and it is off now"
    return Settled(ResultKind.FAILED, settled.code, settled.proof, f"{settled.message}; {note}" if settled.message else note)


def _release(lk: Link, budget_s: float | None = None, arm_carried: bool = False) -> tuple[Settled | None, int]:
    seen = _read_status(lk)
    if seen.kind is not ResultKind.OK:
        return seen, 0
    if arm_carried and (seen.value.input_arm is None or seen.value.debugger_arm is None):  # type: ignore[union-attr]
        return _refused_unreadable(), 0
    bits = armed_bits(seen.value)  # type: ignore[arg-type]
    if not bits:
        return None, 0
    done = lk.arm(bits, disarm=True, budget_s=budget_s)
    if done.kind is not ResultKind.OK:
        return done, 0
    again = _read_status(lk)
    if again.kind is not ResultKind.OK:
        return again, bits
    left = armed_bits(again.value)  # type: ignore[arg-type]
    if left:
        return Settled(ResultKind.FAILED, "still_on", "status_byte", f"DISARM was answered but STATUS still says bits {left} are the link's"), bits
    return None, bits


def release_link_armed(lk: Link) -> Settled | None:
    """Bulk jobs disarm first (PLAN 2.5, ruling Q1): ``DISARM`` what bytes 110 and 111 say the link armed (input with the neutral
    step, which ``Link.arm`` runs), then read STATUS again. Returns ``None`` when nothing was the link's or all of it stopped,
    else the ``Settled`` that says why the job must not start (a failed read, a failed or unproven ``DISARM`` which keeps its
    kind, a service still on). A service on by hand (1) is left alone: the caller's own check refuses it as before."""
    return _release(lk)[0]


__all__ = ["after_disarm", "release_link_armed", "release_link_armed_bits"]
