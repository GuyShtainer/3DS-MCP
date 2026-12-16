"""Shrink a failing action sequence to the smallest one that still fails the same way (B2 plan section 4).

Generic over the items: this module never imports ``explore/model.py``. The caller passes the items, a ``test``
coroutine that replays a candidate and says what happened, and a few small hooks (how to remove an item and keep the
survivors' times, how to read and set a gap, how to estimate a replay's cost).

Invariant: the current sequence is replaced only by a candidate that reproduced, so the best sequence so far fails
the same way whatever stops the shrink (budget, an UNKNOWN child, a stuck stop).

An UNKNOWN verdict stops the shrink at once, writes the checkpoint and returns ``stopped_by = "latched"``. Nothing
here retries, waits out or clears a latch.
"""

from __future__ import annotations

import hashlib
import inspect
import time
from dataclasses import dataclass, field, replace
from typing import Any, Awaitable, Callable, Generic, Sequence, TypeVar

T = TypeVar("T")

# Stops this module itself produces. A ``Verdict`` of kind "stop" may add its own (fault_on_console, stuck_stop,
# close_failed, launch_failed), which are passed through unchanged.
STOP_DONE = "done"
STOP_BUDGET = "budget"
STOP_BUDGET_UNCONFIRMED = "budget_unconfirmed"
STOP_NOT_REPRODUCIBLE = "not_reproducible"
STOP_LATCHED = "latched"

TRIM_MAX = 8  # compress: at most this many gap halvings (M7)
GAP_FLOOR_MS = 100
CONSOLE_CONFIRM = (3, 2)  # (tries, need)
EMULATOR_CONFIRM = (2, 2)
ESTIMATE_MARGIN = 1.2  # a replay starts only if shrink_s left >= margin * its estimate

PHASES = ("confirm", "ddmin", "onemin", "compress", "simplify", "done")


@dataclass(frozen=True)
class Verdict:
    """What one replay showed. ``kind``: reproduced, other (no failure or a different one), unknown, stop."""

    kind: str
    stop: str | None = None
    detail: str = ""


REPRODUCED = Verdict("reproduced")
OTHER = Verdict("other")


def unknown(detail: str = "") -> Verdict:
    """An UNKNOWN child: the shrink stops at once, latched."""
    return Verdict("unknown", detail=detail)


def stop(reason: str, detail: str = "") -> Verdict:
    """A replay that ends the whole shrink for a named reason (fault_on_console, stuck_stop, close_failed, ...)."""
    return Verdict("stop", stop=reason, detail=detail)


@dataclass
class ShrinkBudget:
    """Replay count and wall-time budget. ``clock`` is injectable so tests need no real time."""

    max_replays: int
    shrink_s: float
    clock: Callable[[], float] = time.monotonic
    margin: float = ESTIMATE_MARGIN
    time_knob: str = "shrink_s ran out"  # what the time cap was, for the stop's detail (the call's total budget may be the smaller cap)
    _t0: float | None = field(default=None, init=False, repr=False)

    def begin(self) -> None:
        """Start the wall clock (once per shrink call)."""
        if self._t0 is None:
            self._t0 = self.clock()

    def elapsed(self) -> float:
        """Seconds since ``begin``."""
        return 0.0 if self._t0 is None else self.clock() - self._t0

    def left(self) -> float:
        """Seconds of ``shrink_s`` left."""
        return self.shrink_s - self.elapsed()

    def allows(self, replays_done: int, est_s: float) -> bool:
        """True if another replay of estimated cost ``est_s`` may start (count and time)."""
        if replays_done >= self.max_replays:
            return False
        return self.left() >= self.margin * est_s


@dataclass
class ShrinkState(Generic[T]):
    """The checkpoint: enough to continue in a later call. ``cache`` maps a candidate's key to reproduced or not."""

    items: list[T]
    cache: dict[str, bool] = field(default_factory=dict)
    replays: int = 0
    confirmed: bool = False
    phase: str = "confirm"
    input_ms: int | None = None  # the console's input wall, frozen once per shrink so one drop keeps one cache key (B2 fix D N1)


@dataclass
class ShrinkResult(Generic[T]):
    """The outcome. ``items`` always reproduces when ``confirmed`` is true."""

    items: list[T]
    stopped_by: str
    replays: int
    wall_s: float
    from_len: int
    to_len: int
    confirmed: bool
    detail: str = ""
    state: ShrinkState[T] | None = None


@dataclass
class GapOps(Generic[T]):
    """How to read and set an item's gap (ms before it), for the compress phase."""

    get: Callable[[T], int]
    put: Callable[[T, int], T]
    floor_ms: int = GAP_FLOOR_MS


class _Stop(Exception):
    """Internal: unwinds the phases to the one place that builds the result."""

    def __init__(self, reason: str, detail: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = detail


def _default_key(items: Sequence[Any]) -> str:
    return hashlib.sha256(repr(list(items)).encode()).hexdigest()


def _plain_drop(items: Sequence[T], indices: Sequence[int]) -> list[T]:
    gone = set(indices)
    return [it for i, it in enumerate(items) if i not in gone]


def _chunks(n_items: int, parts: int) -> list[list[int]]:
    """Split ``range(n_items)`` into ``parts`` contiguous, near-equal, non-empty index lists."""
    parts = max(1, min(parts, n_items))
    size, extra = divmod(n_items, parts)
    out: list[list[int]] = []
    start = 0
    for p in range(parts):
        end = start + size + (1 if p < extra else 0)
        out.append(list(range(start, end)))
        start = end
    return out


class _Engine(Generic[T]):
    def __init__(
        self,
        state: ShrinkState[T],
        test: Callable[[list[T]], Awaitable[Verdict]],
        budget: ShrinkBudget,
        tries: int,
        confirm: tuple[int, int],
        drop: Callable[[Sequence[T], Sequence[int]], list[T]],
        checkpoint: Callable[[ShrinkState[T]], Any] | None,
        estimate: Callable[[Sequence[T]], float] | None,
        key: Callable[[Sequence[T]], str],
        base_replays: int,
    ) -> None:
        self.state = state
        self.test = test
        self.budget = budget
        self.tries = tries
        self.confirm_tries, self.confirm_need = confirm
        self.drop = drop
        self.checkpoint = checkpoint
        self.estimate = estimate
        self.key = key
        self.base_replays = base_replays  # replays of earlier calls: they do not count against this budget

    async def save(self) -> None:
        """Write the checkpoint (sync or async callable)."""
        if self.checkpoint is None:
            return
        res = self.checkpoint(self.state)
        if inspect.isawaitable(res):
            await res

    async def replay_once(self, cand: list[T]) -> bool:
        """One replay, with the budget check before it and the checkpoint after it. True if it reproduced."""
        est = self.estimate(cand) if self.estimate is not None else 0.0
        if not self.budget.allows(self.state.replays - self.base_replays, est):
            done = self.state.replays - self.base_replays
            knob = f"max_replays ({self.budget.max_replays}) reached" if done >= self.budget.max_replays else self.budget.time_knob
            raise _Stop(STOP_BUDGET, f"{knob}: raise it to shrink further")
        verdict = await self.test(list(cand))
        self.state.replays += 1
        await self.save()
        if verdict.kind == "unknown":
            raise _Stop(STOP_LATCHED, verdict.detail)
        if verdict.kind == "stop":
            raise _Stop(verdict.stop or "stopped", verdict.detail)
        return verdict.kind == "reproduced"

    async def probe(self, cand: list[T]) -> bool:
        """Does ``cand`` reproduce within ``tries`` replays? Cached: a candidate is never replayed twice."""
        k = self.key(cand)
        if k in self.state.cache:
            return self.state.cache[k]
        ok = False
        for _ in range(self.tries):
            if await self.replay_once(cand):
                ok = True
                break
        self.state.cache[k] = ok
        return ok

    async def confirm(self) -> bool:
        """Replay the cut log ``confirm_tries`` times; reproduced if at least ``confirm_need`` hit."""
        hits = 0
        cand = list(self.state.items)
        for done in range(self.confirm_tries):
            if await self.replay_once(cand):
                hits += 1
            if hits >= self.confirm_need:
                return True
            if hits + (self.confirm_tries - done - 1) < self.confirm_need:
                return False
        return hits >= self.confirm_need

    def set_phase(self, phase: str) -> None:
        self.state.phase = phase

    async def ddmin(self) -> None:
        cur = self.state.items
        n = 2
        while len(cur) >= 2:
            n = min(n, len(cur))
            chunks = _chunks(len(cur), n)
            progressed = False
            for chunk in chunks:  # complements only: a subset pass cost 25% more replays on scattered triggers
                cand = self.drop(cur, chunk)
                if cand and await self.probe(cand):
                    cur = self.state.items = cand
                    n = max(n - 1, 2)
                    progressed = True
                    break
            if not progressed:
                if n >= len(cur):
                    break
                n = min(len(cur), 2 * n)

    async def one_minimal(self) -> None:
        i = 0
        while i < len(self.state.items) and len(self.state.items) > 1:
            cand = self.drop(self.state.items, [i])
            if cand and await self.probe(cand):
                self.state.items = cand
            else:
                i += 1

    async def compress(self, gaps: GapOps[T]) -> None:
        cur = self.state.items
        floor = gaps.floor_ms
        if all(gaps.get(it) <= floor for it in cur):
            return
        flat = [gaps.put(it, min(gaps.get(it), floor)) for it in cur]
        if await self.probe(flat):
            self.state.items = flat
            return
        blocked: set[int] = set()
        for _ in range(TRIM_MAX):  # at most TRIM_MAX halvings in all (M7)
            live = [i for i in range(len(self.state.items))
                    if i not in blocked and gaps.get(self.state.items[i]) > floor]
            if not live:
                break
            i = max(live, key=lambda j: gaps.get(self.state.items[j]))  # longest first
            cand = list(self.state.items)
            cand[i] = gaps.put(cand[i], max(floor, gaps.get(cand[i]) // 2))
            if await self.probe(cand):
                self.state.items = cand
            else:
                blocked.add(i)

    async def simplify(self, alts: Callable[[T], Sequence[T]]) -> None:
        for i in range(len(self.state.items)):
            for alt in alts(self.state.items[i]):
                cand = list(self.state.items)
                cand[i] = alt
                if await self.probe(cand):
                    self.state.items = cand
                    break


async def shrink(
    items: Sequence[T],
    test: Callable[[list[T]], Awaitable[Verdict]],
    *,
    budget: ShrinkBudget,
    tries: int = 1,
    confirm: tuple[int, int] = EMULATOR_CONFIRM,
    keep_time: Callable[[Sequence[T], Sequence[int]], list[T]] | None = None,
    checkpoint: Callable[[ShrinkState[T]], Any] | None = None,
    estimate: Callable[[Sequence[T]], float] | None = None,
    gaps: GapOps[T] | None = None,
    simplify: Callable[[T], Sequence[T]] | None = None,
    key: Callable[[Sequence[T]], str] | None = None,
    resume: ShrinkState[T] | None = None,
) -> ShrinkResult[T]:
    """Shrink ``items`` (the tail already cut) to a smaller list that still reproduces.

    ``test(candidate)`` replays and returns a ``Verdict``. ``tries`` is how many replays a candidate gets
    (console 2, emulator 1); ``confirm`` is (tries, need) for the first check of the cut log. ``keep_time(items,
    indices)`` removes items and folds their time into the next survivor (None: plain removal). ``checkpoint`` is
    called after every replay and once at the end. ``resume`` continues a stopped shrink: confirmed and finished
    phases are skipped and the cache keeps already-tested candidates from being replayed. Budget counts this call's
    replays; ``state.replays`` counts the total over calls.

    Returns a ``ShrinkResult`` and never raises for a stop: ``stopped_by`` names it. Never retries an UNKNOWN.
    """
    state = resume if resume is not None else ShrinkState(items=list(items))
    from_len = len(state.items)
    budget.begin()
    base_replays = state.replays
    eng: _Engine[T] = _Engine(
        state, test, budget, tries, confirm,
        keep_time or _plain_drop, checkpoint, estimate, key or _default_key, base_replays,
    )
    stopped = STOP_DONE
    detail = ""
    try:
        if state.phase == "confirm":
            if not await eng.confirm():
                state.phase = "done"
                raise _Stop(STOP_NOT_REPRODUCIBLE)
            state.confirmed = True
            eng.set_phase("ddmin")
        if state.phase == "ddmin":
            await eng.ddmin()
            eng.set_phase("onemin")
        if state.phase == "onemin":
            await eng.one_minimal()
            eng.set_phase("compress")
        if state.phase == "compress":
            if gaps is not None:
                await eng.compress(gaps)
            eng.set_phase("simplify")
        if state.phase == "simplify":
            if simplify is not None:
                await eng.simplify(simplify)
            eng.set_phase("done")
    except _Stop as halt:
        stopped, detail = halt.reason, halt.detail
        if stopped == STOP_BUDGET and not state.confirmed:
            stopped = STOP_BUDGET_UNCONFIRMED
    if stopped == STOP_DONE and state.phase == "done" and not state.confirmed:
        stopped = STOP_NOT_REPRODUCIBLE  # a resumed checkpoint of a shrink that never reproduced keeps its stop
    await eng.save()
    return ShrinkResult(
        items=list(state.items), stopped_by=stopped, replays=state.replays, wall_s=budget.elapsed(),
        from_len=from_len, to_len=len(state.items), confirmed=state.confirmed, detail=detail,
        state=replace(state, items=list(state.items), cache=dict(state.cache)),
    )

