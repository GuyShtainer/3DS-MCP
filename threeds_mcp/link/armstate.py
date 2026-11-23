"""Who started the services, read from STATUS bytes 110 (input) and 111 (debugger): 0 off, 1 by hand, 2 by the link (PROTOCOL.md
8.1). Pure functions over a decoded ``Status``; imports only ``frames``, so the route table may use them without a cycle."""

from __future__ import annotations

import dataclasses
from typing import Any

from threeds_mcp.link import frames

INPUT_BIT = 1
DEBUGGER_BIT = 2
_BY_LINK = 2
LOW_MEMORY_FIX = ("A low-memory console ends the link by itself. Close any open applet; if the link is down, start it again from the "
                  "Rosalina menu (the Rosalina-MCP page, A).")


def armed_bits(status: frames.Status) -> int:
    """The ARM bits of the services STATUS says the link started (byte 2). A byte that is 0xFF, not carried or out of range
    (``None``) counts as not ours."""
    return (INPUT_BIT if status.input_arm == _BY_LINK else 0) | (DEBUGGER_BIT if status.debugger_arm == _BY_LINK else 0)


def arm_notice(status: frames.Status) -> str | None:
    """The words for the user when a service the link started is still on and the Mac did not just start it. It is made at the
    first STATUS after a loss, which proves the link is back: the service stayed on through the loss and is still the Mac's (low
    memory with an applet open ends the link by itself and does not stop input or the debugger, PLAN 4.4). ``None`` when no service
    is the link's."""
    names = [name for name, bit in (("input", INPUT_BIT), ("the debugger", DEBUGGER_BIT)) if armed_bits(status) & bit]
    if not names:
        return None
    low = f" {LOW_MEMORY_FIX}" if status.low_memory is not None else ""
    return (f"{' and '.join(names)} stayed on through the loss of the link and {'is' if len(names) == 1 else 'are'} still the Mac's; "
            f"the link is back.{low} To stop {'it' if len(names) == 1 else 'them'}: use the Rosalina menu's Stop item for each. "
            "Nothing was stopped for you.")


def low_memory_notice(status: frames.Status | None) -> str | None:
    """The words for a call or job whose link dropped and came back (or was settled) with the low-memory sign, so the user hears
    the cause and the way out before anything is settled or cancelled (PLAN 4.4). ``None`` when STATUS shows no low memory."""
    if status is None or status.low_memory is None:
        return None
    return f"The console reports {status.low_memory}. {LOW_MEMORY_FIX}"


def with_low_memory(settled: Any, status: frames.Status | None) -> Any:
    """``settled`` with the low-memory words (cause and the way out) added to its message when the call did not end OK and its last
    STATUS shows the sign (M5-1 B fix 2, S-2). The kind, code and proof are untouched; a call that ended OK passes through. For a
    step whose result the user never sees on its own (the arming step, a launch or kill hook): ``LinkRunner`` leaves the arm
    notice alone there, but the cause of a lost link must still reach the outcome."""
    note = None if getattr(settled.kind, "value", None) == "OK" else low_memory_notice(status)
    if note is None:
        return settled
    message = f"{settled.message}. {note}" if settled.message else note
    return dataclasses.replace(settled, message=message)


def started_by_link(settled: Any, bit: int = DEBUGGER_BIT) -> bool:
    """Who started a service, from an ``ARM`` answer (a ``Settled``). A console reply: the first service's state 1 is the link, 2
    already on. A STATUS-byte settle (a lost reply): 2 is the link, 1 by hand (PROTOCOL.md 11). The ARM of one bit carries one value
    in the settle and a pair per service in the reply: the pair read is the one ``bit`` asked for (input the first, the debugger the
    second; N-5)."""
    value = settled.value
    if settled.proof == "status_byte":
        return isinstance(value, tuple) and len(value) == 1 and value[0] == 2
    try:
        return value[0 if bit == INPUT_BIT else 1][0] == 1  # type: ignore[index]
    except (TypeError, IndexError):
        return False


__all__ = ["DEBUGGER_BIT", "INPUT_BIT", "LOW_MEMORY_FIX", "arm_notice", "armed_bits", "low_memory_notice", "started_by_link", "with_low_memory"]
