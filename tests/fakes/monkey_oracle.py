"""Pure fake for the shrinker (B2 plan section 8, lane X2): a hidden trigger subsequence fails with a fixed signature.

A candidate "reproduces" when the trigger tags appear in it in order, with any noise between. No console, no I/O,
no real time. Variants: flaky (a seeded chance per replay), UNKNOWN at the n-th replay, slow (advances a fake clock
per replay), and a gap need (a tag that fails unless its gap is long enough, to exercise gap compression).
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from typing import Callable, Sequence

SIGNATURE = ("fault", "f1")
OTHER_SIGNATURE = ("exit",)


@dataclass(frozen=True)
class Elem:
    """One generic action: ``tag`` is its identity, ``gap_ms`` the wait before it, ``dur_ms`` how long it lasts."""

    tag: int
    gap_ms: int = 500
    dur_ms: int = 100


def start_ms(items: Sequence[Elem], index: int) -> int:
    """When item ``index`` starts, in ms from the log start."""
    return sum(it.gap_ms for it in items[: index + 1]) + sum(it.dur_ms for it in items[:index])


def fold_gaps(items: Sequence[Elem], indices: Sequence[int]) -> list[Elem]:
    """Keep-time removal: a removed item's gap and duration are added to the next survivor's gap."""
    gone = set(indices)
    out: list[Elem] = []
    carry = 0
    for i, it in enumerate(items):
        if i in gone:
            carry += it.gap_ms + it.dur_ms
            continue
        out.append(replace(it, gap_ms=it.gap_ms + carry) if carry else it)
        carry = 0
    return out


def make_log(n: int, gap_ms: int = 500) -> list[Elem]:
    """``n`` elements with tags 0..n-1."""
    return [Elem(tag=i, gap_ms=gap_ms) for i in range(n)]


@dataclass(frozen=True)
class OracleOutcome:
    """What one fake replay showed: a signature (None: nothing failed) or UNKNOWN."""

    signature: tuple | None
    unknown: bool = False


class MonkeyOracle:
    """The hidden trigger. ``calls`` records every replayed candidate (as a tuple) for cache tests."""

    def __init__(
        self,
        trigger: Sequence[int],
        *,
        signature: tuple = SIGNATURE,
        flaky: float | None = None,
        seed: int = 0,
        unknown_at: int | None = None,
        advance: Callable[[float], None] | None = None,
        replay_s: float = 0.0,
        need_gap: dict[int, int] | None = None,
    ) -> None:
        self.trigger = list(trigger)
        self.signature = signature
        self.flaky = flaky
        self.rng = random.Random(seed)
        self.unknown_at = unknown_at
        self.advance = advance
        self.replay_s = replay_s
        self.need_gap = dict(need_gap or {})
        self.calls: list[tuple[Elem, ...]] = []

    def reproduces(self, items: Sequence[Elem]) -> bool:
        """Pure truth: the trigger is a subsequence and every gap need is met. Ignores flakiness."""
        want = iter(self.trigger)
        nxt = next(want, None)
        for it in items:
            if nxt is not None and it.tag == nxt:
                if it.gap_ms < self.need_gap.get(it.tag, 0):
                    return False
                nxt = next(want, None)
        return nxt is None

    async def replay(self, items: Sequence[Elem]) -> OracleOutcome:
        """One fake replay."""
        self.calls.append(tuple(items))
        if self.advance is not None:
            self.advance(self.replay_s)
        if self.unknown_at is not None and len(self.calls) == self.unknown_at:
            return OracleOutcome(None, unknown=True)
        if not self.reproduces(items):
            return OracleOutcome(None)
        if self.flaky is not None and self.rng.random() >= self.flaky:
            return OracleOutcome(None)
        return OracleOutcome(self.signature)
