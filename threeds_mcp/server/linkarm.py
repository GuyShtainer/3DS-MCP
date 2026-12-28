"""The link's ARM for the gate (M5-1 lane B; PLAN 9.2): ``debugger on`` and ``input on`` on the link route become ``ARM`` plus
today's proofs. The gate asks, this module sends. ``gate.py`` may not import ``server/linkrun``, so it holds only the
``ArmService`` protocol and ``ArmLink`` is handed to it by the wiring.

- ``arm_debugger``: gate check 7 found port 4000 closed. ``ARM`` bit 2; the gate then repeats its own proof.
- ``arm_input``: the first play of a call. STATUS byte 110 (read here) says 0: ``ARM`` bit 1, and the gate owes a health check
  (``n3ds_ir_health`` or ``n3ds_screenshot``); no input is sent in that call. 1 or 2: already on, nothing sent. A byte that is
  0xFF, not carried or out of range: this console does not say, so no ARM is sent and the play goes the old way (``unreadable``: the
  gate logs a warning and puts ``arm_byte: unreadable`` in the result's data).

- ``prove_menu_closed``: a tool's input under a deferred Rosalina menu. ``ARM`` bit 1 is sent whatever byte 110 reads: the console
  answers BUSY while the menu is open, so its own "started" or "already on" proves the menu closed.

Time (B1): each step has its own time, ``ARM_STEP_S`` per link call, made room for in the gate's deadline (``GateSession.extra_time``)
and not taken out of the tool's own budget, which is a few seconds for a short play or a read. A step that sent nothing (no time, no
route, not paired, unreachable) changes nothing for the call: input goes the old way, and check 7 refuses ``debugger_off`` as before.
"""

from __future__ import annotations

from collections.abc import Callable

from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armstate import started_by_link, with_low_memory
from threeds_mcp.link.detect import CAP_ARM
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.gate import ArmOutcome, GateSession, Look, MenuProof
from threeds_mcp.server.lastwrite import NOT_A_WRITE
from threeds_mcp.server.linkrun import LinkRunner
from threeds_mcp.server.results import ok
from threeds_mcp.unattended.toolswitch import CONFIG_CAP, LUMA_CONFIG

INPUT_BIT = 1
DEBUGGER_BIT = 2
NO_LINK = ArmOutcome("none")
INPUT_ARMED_TEXT = "input was armed by the link"
ARM_STEP_S = 40.0  # the time of one link call of the arming step (the same as the GDB tools' LINK_STEP_S); its own, outside the tool's budget


ARM_BUSY_STATE = (3, -10)  # state "failed", the module's own busy code: its menu is open, or an earlier stop timed out
BUSY_TEXT = ("the console is busy: close the Rosalina menu if it is open; if it is closed, an earlier stop of this service timed "
             "out, so wait a minute and try again, and if it still answers busy, reboot the console")


def _outcome(settled: link.Settled, what: str, bit: int = DEBUGGER_BIT) -> ArmOutcome:
    """A ``Settled`` of ``ARM`` as the gate's outcome. UNKNOWN stays UNKNOWN; nothing is weakened. ``ERR BUSY`` is REFUSED: the
    console is as it was, and the words say what to do (M5-1C N-C)."""
    text = f"{what}: {settled.message or settled.code}"
    if settled.kind is link.ResultKind.OK:
        return ArmOutcome("armed", text, started=started_by_link(settled, bit))
    if settled.kind is link.ResultKind.FAILED and settled.code == "busy":
        return ArmOutcome("refused", f"{what}: {BUSY_TEXT}")
    if settled.kind is link.ResultKind.REFUSED:
        return ArmOutcome("refused", text)
    if settled.kind is link.ResultKind.UNKNOWN:
        return ArmOutcome("unknown", text)
    return ArmOutcome("failed", text)


def _nothing_sent(settled: link.Settled) -> bool:
    """A connect that failed before any command went out (``settle_connect_error``): the console did not change."""
    return settled.kind in (link.ResultKind.FAILED, link.ResultKind.REFUSED) and settled.proof == "nothing_sent"


def _menu_refusal(got: link.Settled) -> bool:
    """The module's own answer to ARM of input while its menu is open: a normal reply that says "failed, busy" for input."""
    try:
        return got.code == "arm_failed" and tuple(got.value[0]) == ARM_BUSY_STATE  # type: ignore[index]
    except (TypeError, IndexError):
        return False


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
            box.append(with_low_memory(got, lk.last_status))  # S-2: the cause and the way out ride on the outcome's text
            return got

        async with session.extra_time(ARM_STEP_S):
            await self._runner.run(session, tool, tool, with_box, decision=decision, render_with=lambda _s: ok(""),
                                   own_budget_s=ARM_STEP_S, effect=effect, notices=False, wrote=NOT_A_WRITE)
        return box[0] if box else None

    async def arm_debugger(self, session: GateSession) -> ArmOutcome:
        got = await self._link_call(session, "n3ds_arm", lambda lk, b: lk.arm(DEBUGGER_BIT, budget_s=b), "ARM the debugger")
        if got is None:
            return NO_LINK
        if _nothing_sent(got):  # no time, no route, unreachable: nothing was sent, so check 7 refuses ``debugger_off`` as before
            return ArmOutcome("refused", f"ARM of the debugger: {got.message or got.code}")
        return _outcome(got, "ARM of the debugger")

    async def prove_menu_closed(self, session: GateSession) -> MenuProof:
        """Always sends ``ARM`` bit 1 (no STATUS byte and no recent reading stands in for it): the console answers BUSY while the
        Rosalina menu is open, so its own answer "started" or "already on" proves the menu was closed at that moment."""
        got = await self._link_call(session, "n3ds_arm", lambda lk, b: lk.arm(INPUT_BIT, budget_s=b), "ARM input")
        if got is None:
            return MenuProof("unproven", "the link cannot ARM on this console (no link route or an older module)")
        said = got.message or got.code
        if got.kind is link.ResultKind.UNKNOWN:
            return MenuProof("unknown", said)
        if got.kind is link.ResultKind.FAILED and (got.code == "busy" or _menu_refusal(got)):
            return MenuProof("open_or_busy", BUSY_TEXT)
        if got.kind is not link.ResultKind.OK:
            return MenuProof("unproven", f"ARM of input did not succeed ({said})")
        if got.proof != "console_reply":
            return MenuProof("unproven", "the reply to ARM was lost and STATUS settled it, which says nothing about the menu")
        try:
            state = got.value[0][0]  # type: ignore[index]
        except (TypeError, IndexError):
            state = None
        if state not in (1, 2):
            return MenuProof("unproven", "the console's answer to ARM does not say that input is on")
        return MenuProof("closed", INPUT_ARMED_TEXT if state == 1 else "input was on", started=state == 1)

    async def delete_setting(self, session: GateSession) -> str | None:
        """What the console lets the Mac delete ("off", "own", "any"), from one STATUS read; None when it cannot be read."""
        seen = await self._link_call(session, "n3ds_arm", lambda lk, _b: lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info()), None)
        if seen is None or seen.kind is not link.ResultKind.OK:
            return None
        return seen.value.delete_setting  # type: ignore[union-attr]

    async def look(self, session: GateSession, wants_picture: Callable[[int | None], bool]) -> Look | None:
        """The running title from one STATUS and, when ``wants_picture`` says so of it, both screens, on the same link call. A torn
        or refused picture is no picture; None when the call failed (nothing is known then)."""

        def read(client: link.LinkClient) -> Look:
            title = client.status_info().running_title
            if not wants_picture(title):
                return Look(title, None)
            try:
                got = client.shot_exact(frames.SCREEN_TOP | frames.SCREEN_BOTTOM)
            except link.LinkUnsupported:
                return Look(title, None)
            torn = got.late_torn or any(header.torn for header in got.headers.values())
            return Look(title, None if torn else got.pixels)

        seen = await self._link_call(session, "n3ds_arm", lambda lk, _b: lk.read_only(frames.ROLE_CONTROL, read), None)
        if seen is None or seen.kind is not link.ResultKind.OK:
            return None
        return seen.value  # type: ignore[return-value]

    async def menu_config(self, session: GateSession) -> str | None:
        """The text of Luma's settings file on the card; None when it cannot be read."""
        got = await self._link_call(session, "n3ds_arm", lambda lk, b: FsOps(lk).get(LUMA_CONFIG, CONFIG_CAP, b), None)
        if got is None or got.kind is not link.ResultKind.OK:
            return None
        return got.value.decode("utf-8", "replace")  # type: ignore[union-attr]

    async def arm_input(self, session: GateSession, *, strict: bool = False) -> ArmOutcome:
        """``strict`` (two or more consoles configured, R2-B1): a STATUS that cannot be read is ``unproven``, not "the old way". The
        link's handshake proves the key, so an authenticated STATUS on this slot's host is the proof of which console it is."""
        if self._runner.routes.recent_input_arm() is not None:
            return ArmOutcome("on")  # a STATUS a few seconds old already says input is on: no new connection for it
        seen = await self._link_call(session, "n3ds_arm", lambda lk, _b: lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info()), None)
        if seen is None or seen.kind is not link.ResultKind.OK:
            if strict:
                return ArmOutcome("unproven", "no authenticated STATUS" if seen is None else (seen.message or seen.code))
            return NO_LINK  # a STATUS that cannot be read is not a failed play: nothing was sent, input goes the old way
        byte = seen.value.input_arm  # type: ignore[union-attr]
        if byte is None:  # 0xFF, out of range or not carried on a console with ARM (N4): never an ARM on a guess, never a refusal
            return ArmOutcome("unreadable", "STATUS byte 110 cannot be read")
        if byte != 0:
            return ArmOutcome("on")  # 1 by hand, 2 by the link: nothing to start
        got = await self._link_call(session, "n3ds_arm", lambda lk, b: lk.arm(INPUT_BIT, budget_s=b), "ARM input")
        if got is None or _nothing_sent(got):
            return NO_LINK
        out = _outcome(got, "ARM of input", INPUT_BIT)
        return ArmOutcome("armed", INPUT_ARMED_TEXT) if out.kind == "armed" else out


__all__ = ["ArmLink", "INPUT_ARMED_TEXT"]
