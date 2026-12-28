"""Lease arithmetic and the bind wait for ``3ds-mcp run --hardware`` (B4 plan 2.3 steps 5, 7 and 10).

Pure: the guard, the clock and the output line are passed in. Only ``status`` is ever called on the guard."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol

from threeds_mcp.server.facade import GuardStatus

LEASE_MAX_MINUTES = 120
LEASE_CAP_S = LEASE_MAX_MINUTES * 60
PER_RECIPE_EXTRA_S = 60
POLL_S = 1.0
SAY_EVERY_S = 30.0


class _Guard(Protocol):
    async def status(self) -> GuardStatus: ...


class _Clock(Protocol):
    def monotonic(self) -> float: ...
    async def sleep(self, seconds: float) -> None: ...


@dataclass(frozen=True)
class BindWait:
    """``why`` is ``bound``, ``timeout``, ``latched`` or ``unreachable``; ``status`` is the last one read."""

    ok: bool
    why: str
    status: GuardStatus | None = None


def batch_need_s(plans: Iterable[Any]) -> float:
    """Sum of every plan's ``lease_required_s`` plus 60 s per recipe."""
    return sum(plan.lease_required_s + PER_RECIPE_EXTRA_S for plan in plans)


def over_cap(need_s: float) -> bool:
    """True when one grant (at most 120 minutes) cannot cover ``need_s``."""
    return need_s > LEASE_CAP_S


def takeover_refusal(status: GuardStatus, take_over: bool) -> str | None:
    """Text refusing to bind over another client's lease or standing grant, or None to go on."""
    foreign = (not status.bound) and (status.lease_s or 0) > 0
    if foreign and not take_over:
        return ("a lease or standing grant runs for another client; binding this runner ends it "
                "(add --take-over to do that on purpose)")
    return None


async def wait_bound(guard: _Guard, need_s: float, wait_s: float, clock: _Clock,
                     say: Callable[[str], None], ask: str = "") -> BindWait:
    """Poll ``status`` each second until bound with ``lease_s >= need_s``, a latch, an unreachable guard or ``wait_s``."""
    start = clock.monotonic()
    last_said = start
    minutes = max(1, int(-(-need_s // 60)))
    while True:
        status = await guard.status()
        if not status.reachable:
            return BindWait(False, "unreachable", status)
        if status.latch:
            return BindWait(False, "latched", status)
        if status.bound and (status.lease_s or 0) >= need_s:
            return BindWait(True, "bound", status)
        now = clock.monotonic()
        if now - start >= wait_s:
            return BindWait(False, "timeout", status)
        if now - last_said >= SAY_EVERY_S:
            say(f"still waiting: {ask or f'press g for at least {minutes} min'}")
            last_said = now
        await clock.sleep(min(POLL_S, max(0.0, wait_s - (now - start))))
