"""The link's ARM for the gate (M5-1 lane B; PLAN 9.2): ``debugger on`` and ``input on`` on the link route become ``ARM`` plus
today's proofs. The gate asks, this module sends. ``gate.py`` may not import ``server/linkrun``, so it holds only the
``ArmService`` protocol and ``ArmLink`` is handed to it by the wiring.

- ``arm_debugger``: gate check 7 found port 4000 closed. ``ARM`` bit 2; the gate then repeats its own proof.
- ``arm_input``: the first play of a call. STATUS byte 110 (read here) says 0: ``ARM`` bit 1, and the gate owes a health check
  (``n3ds_ir_health`` or ``n3ds_screenshot``); no input is sent in that call. 1 or 2: already on, nothing sent. A byte that is
  0xFF, not carried or out of range: this console does not say, so nothing changes (the old behaviour).

Time (B1): each step has its own time, ``ARM_STEP_S`` per link call, made room for in the gate's deadline (``GateSession.extra_time``)
and not taken out of the tool's own budget, which is a few seconds for a short play or a read. A step that sent nothing (no time, no
route, not paired, unreachable) changes nothing for the call: input goes the old way, and check 7 refuses ``debugger_off`` as before.
"""

from __future__ import annotations

from collections.abc import Callable

from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armstate import started_by_link
from threeds_mcp.link.detect import CAP_ARM
from threeds_mcp.server.gate import ArmOutcome, GateSession
from threeds_mcp.server.linkrun import LinkRunner
from threeds_mcp.server.results import ok

INPUT_BIT = 1
DEBUGGER_BIT = 2
NO_LINK = ArmOutcome("none")
INPUT_ARMED_TEXT = "input was armed by the link"
ARM_STEP_S = 40.0  # the time of one link call of the arming step (the same as the GDB tools' LINK_STEP_S); its own, outside the tool's budget


def _outcome(settled: link.Settled, what: str) -> ArmOutcome:
    """A ``Settled`` of ``ARM`` as the gate's outcome. UNKNOWN stays UNKNOWN; nothing is weakened."""
    text = f"{what}: {settled.message or settled.code}"
    if settled.kind is link.ResultKind.OK:
        return ArmOutcome("armed", text, started=started_by_link(settled))
    if settled.kind is link.ResultKind.REFUSED:
        return ArmOutcome("refused", text)
    if settled.kind is link.ResultKind.UNKNOWN:
        return ArmOutcome("unknown", text)
    return ArmOutcome("failed", text)


def _nothing_sent(settled: link.Settled) -> bool:
    """A connect that failed before any command went out (``settle_connect_error``): the console did not change."""
    return settled.kind in (link.ResultKind.FAILED, link.ResultKind.REFUSED) and settled.proof == "nothing_sent"


class ArmLink:
    """``ArmService`` over a ``LinkRunner``."""

    def __init__(self, runner: LinkRunner) -> None:
        self._runner = runner

    async def _link_call(self, session: GateSession, tool: str, call: Callable[[link.Link, float], link.Settled],
                         effect: str | None) -> link.Settled | None:
        """One link call, or None when the link route is not there for it (a stock console, no ARM capability)."""
        decision = await self._runner.decide(tool, bit=CAP_ARM, link_only=True)
        if decision.refusal is not None or decision.route != "link":
            return None
        box: list[link.Settled] = []

        def with_box(lk: link.Link, budget_s: float) -> link.Settled:
            got = call(lk, budget_s)
            box.append(got)
            return got

        async with session.extra_time(ARM_STEP_S):
            await self._runner.run(session, tool, tool, with_box, decision=decision, render_with=lambda _s: ok(""),
                                   own_budget_s=ARM_STEP_S, effect=effect, notices=False)
        return box[0] if box else None

    async def arm_debugger(self, session: GateSession) -> ArmOutcome:
        got = await self._link_call(session, "n3ds_arm", lambda lk, _b: lk.arm(DEBUGGER_BIT), "ARM the debugger")
        if got is None:
            return NO_LINK
        if _nothing_sent(got):  # no time, no route, unreachable: nothing was sent, so check 7 refuses ``debugger_off`` as before
            return ArmOutcome("refused", f"ARM of the debugger: {got.message or got.code}")
        return _outcome(got, "ARM of the debugger")

    async def arm_input(self, session: GateSession) -> ArmOutcome:
        if self._runner.routes.recent_input_arm() is not None:
            return ArmOutcome("on")  # a STATUS a few seconds old already says input is on: no new connection for it
        seen = await self._link_call(session, "n3ds_arm", lambda lk, _b: lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info()), None)
        if seen is None or seen.kind is not link.ResultKind.OK:
            return NO_LINK  # a STATUS that cannot be read is not a failed play: nothing was sent, input goes the old way
        byte = seen.value.input_arm  # type: ignore[union-attr]
        if byte != 0:
            return ArmOutcome("on")  # 1 by hand, 2 by the link, or not reported (None): nothing to start
        got = await self._link_call(session, "n3ds_arm", lambda lk, _b: lk.arm(INPUT_BIT), "ARM input")
        if got is None or _nothing_sent(got):
            return NO_LINK
        out = _outcome(got, "ARM of input")
        return ArmOutcome("armed", INPUT_ARMED_TEXT) if out.kind == "armed" else out


__all__ = ["ArmLink", "INPUT_ARMED_TEXT"]
