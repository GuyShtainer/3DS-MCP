"""Who started the services, read from STATUS bytes 110 (input) and 111 (debugger): 0 off, 1 by hand, 2 by the link (PROTOCOL.md
8.1). Pure functions over a decoded ``Status``; imports only ``frames``, so the route table may use them without a cycle."""

from __future__ import annotations

from threeds_mcp.link import frames

INPUT_BIT = 1
DEBUGGER_BIT = 2
_BY_LINK = 2


def armed_bits(status: frames.Status) -> int:
    """The ARM bits of the services STATUS says the link started (byte 2). A byte that is 0xFF, not carried or out of range
    (``None``) counts as not ours."""
    return (INPUT_BIT if status.input_arm == _BY_LINK else 0) | (DEBUGGER_BIT if status.debugger_arm == _BY_LINK else 0)


def arm_notice(status: frames.Status) -> str | None:
    """The words for the user when a service the link started is still on and the Mac did not just start it: the link ended
    (low memory with an applet open ends it by itself and does not stop input or the debugger, PLAN 4.4) or the Mac was away.
    ``None`` when no service is the link's."""
    names = [name for name, bit in (("input", INPUT_BIT), ("the debugger", DEBUGGER_BIT)) if armed_bits(status) & bit]
    if not names:
        return None
    low = " The console is low on memory (an applet may be open)." if status.low_memory is not None else ""
    return (f"{' and '.join(names)} {'is' if len(names) == 1 else 'are'} still on from the link, which has ended or was lost.{low} "
            "To go on: close any open applet, then start the link again from the Rosalina menu (the Rosalina-MCP page, A). "
            "To stop it instead: use the menu's own Stop item for each. Nothing was stopped for you.")


__all__ = ["DEBUGGER_BIT", "INPUT_BIT", "arm_notice", "armed_bits"]
