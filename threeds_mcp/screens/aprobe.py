"""The A-probe (PLAN 3.2): one lone A, then a look at the shot-name window.

While the Rosalina menu is deferred, an A that FBI should receive might instead land in the open menu (cursor 0:
it takes a screenshot). The probe plays ``(A held A_HOLD_MS, neutral)`` with origin ``a_probe`` and watches the narrow
name window for a new ``_top`` file:

* **no BMP** -- ``note_aprobe(False)``; the A reached FBI (the caller shows it with the next template or effect);
* **one BMP** -- the menu was open: ``arm_tail()``, wait for ``_bot``, play the close script (B held through the
  write, neutral, B) with origin ``macro``, ``note_aprobe(True)``, then ``Unknown(MENU_UNPROVEN)`` (the gate latches).
  No retry A, no recovery A;
* **two BMPs** -- ambiguous: ``Unknown(MENU_UNPROVEN)``, no tail.

A missed real BMP (a lookup false negative) is harmless: the tool believes the A reached FBI, the next template or
effect fails and the tool stops.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass

import anyio

from threeds_mcp.screens.clockfit import WindowPlan
from threeds_mcp.screens.macro import find_top
from threeds_mcp.screens.menuscripts import script_ms
from threeds_mcp.screens.sdcard import ShotCard
from threeds_mcp.screens.timing import (
    A_HOLD_MS,
    B2_HOLD_MS,
    BOT_WAIT_MS,
    NEUTRAL_AFTER_B1_MS,
    PLAY_MARGIN_S,
    POLL_MS,
    SHIELD_MARGIN_S,
    host_1900_ms,
)
from threeds_mcp.script import ScriptError, Step, validate_script
from threeds_mcp.server.deadlines import input_budget
from threeds_mcp.server.facade import ClockFacade
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, Unknown

Sleep = Callable[[float], Awaitable[None]]
A_PROBE_NEUTRAL_MS = 50  # the neutral step after the A (a script step is at least 17 ms)


@dataclass(frozen=True)
class AProbeResult:
    """``bmp`` is True only on the paths that raise (kept for completeness); ``stem`` the file seen, ``window_ms`` the half window."""

    bmp: bool
    stem: str | None
    window_ms: float


async def run_a_probe(
    session: GateSession,
    *,
    card: ShotCard,
    clock: ClockFacade,
    sleep: Sleep,
    seen: set[str],
    plan: WindowPlan,
    delay_default_ms: float,
    b1_hold_ms: int,
) -> AProbeResult:
    """Play one lone A and look for a screenshot. Raises ``Refused`` (nothing sent: the tracker said no) or ``Unknown``."""
    try:
        probe = validate_script((Step(("A",), A_HOLD_MS), Step((), A_PROBE_NEUTRAL_MS)))
        close = validate_script(
            (Step(("B",), b1_hold_ms), Step((), NEUTRAL_AFTER_B1_MS), Step(("B",), B2_HOLD_MS))
        )
    except (ScriptError, ValueError) as exc:
        raise Refused(Reason.BAD_ARGUMENT, f"the A-probe scripts cannot be played: {exc}") from exc
    context = session.console.context
    limit_s = session.budget.deadline_s + SHIELD_MARGIN_S
    result: AProbeResult | None = None
    async with session.shielded(limit_s) as bound:
        try:
            result = await _probe(
                session, context, probe, close, card, clock, sleep, seen, plan, delay_default_ms
            )
        except TimeoutError as exc:
            raise Unknown(Reason.MENU_UNPROVEN, f"A-probe: a call inside the section timed out ({exc})") from exc
        finally:
            context.disarm_tail()  # an unused tail never outlives its call
    if bound.cancelled_caught or result is None:
        raise Unknown(Reason.MENU_UNPROVEN, f"A-probe: the section did not end within {limit_s:.1f} s")
    return result


async def _probe(session, context, probe, close, card, clock, sleep, seen, plan, delay_default_ms):  # noqa: ANN001, PLR0913
    played = await _play(session, probe, None, first=True)
    if not played.ok or not played.sent_ms:
        raise Unknown(Reason.PLAY_FAILED, played.error or "the guard did not play the A-probe script")
    a_wall = played.anchor_wall + played.sent_ms[0] / 1000.0 - played.anchor_mono
    found = await find_top(card, clock, seen, host_1900_ms(a_wall), plan, delay_default_ms, sleep)
    if found.stem is None and found.why == "missed":
        context.note_aprobe(False)  # no BMP: the A reached the app (a false negative is caught by the next effect)
        return AProbeResult(False, None, plan.half_ms)
    if found.stem is None:
        context.note_aprobe(True)
        raise Unknown(Reason.MENU_UNPROVEN, "A-probe: two screenshots in the window (ambiguous); the Rosalina menu may be open")
    stem = found.stem
    seen.add(stem)
    context.arm_tail()
    deadline = clock.mono() + BOT_WAIT_MS / 1000.0
    bot = card.path(stem, "_bot.bmp")
    while not await card.exists(bot) and clock.mono() < deadline:
        await sleep(POLL_MS / 1000.0)
    await _play(session, close, input_budget(script_ms(close)).lease_required_s, first=False)
    context.note_aprobe(True)
    raise Unknown(
        Reason.MENU_UNPROVEN,
        f"A-probe: the A took a screenshot ({stem}): the Rosalina menu was open. The B tail was played; "
        "no retry and no recovery A. The files stay on the SD card",
    )


async def _play(session: GateSession, script, lease_s: float | None, *, first: bool):  # noqa: ANN001
    """One play with its own bound. Before the first packet a refusal stays a refusal; after it, it is UNKNOWN."""
    try:
        with anyio.fail_after(script_ms(script) / 1000.0 + PLAY_MARGIN_S):
            return await session.play(script, lease_required_s=lease_s, origin="macro" if not first else "a_probe")
    except Refused as exc:
        if first:
            raise
        raise Unknown(
            Reason.MENU_UNPROVEN,
            f"A-probe: the closing Bs could not be sent ({exc.reason.value}); the Rosalina menu may be open",
        ) from exc
