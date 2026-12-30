"""The "look clock" (SPEED-PLAN S2): may a live picture be called newer than the last press?

A press is noted as two Mac times: S, its first step sent, and E, its last. A console tick is tied to the Mac's clock by an
anchor: the tick of one STATUS answer, the Mac's time just before the question and the round trip. A Mac time T is then, on
the console, no later than ``tick + (T - asked) + round trip`` plus a small allowance for the anchor's age. So a picture or
a "same" record with a later tick was made after T. With no anchor, or one of another boot, nothing is proven.

Only the standard library and no I/O: the caller brings the records and the time.
"""

from __future__ import annotations

import weakref
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from threeds_mcp.link.frames import TICKS_PER_SECOND

PROOF_ON = True  # on since 2026-12-30: STATUS and the stream read one clock on n3ds and o3ds (item 364, row H2)

DRIFT = 0.001  # seconds added per second of the anchor's age (far above what the two clocks differ)
QUIET_S = 0.2  # a changed picture with nothing newer for this long is returned
MOVING_S = 0.4  # after E: a screen that keeps moving is returned; also what an "unchanged" record must be later than
LIMIT_S = 1.0  # after E: the newest picture is returned as not proven
ANCHOR_OLD_S = 30.0  # an anchor this old is replaced by any new one, however slow its round trip

CHANGED = "a new picture since the press"  # not always another scene: the console may only have changed the quality
UNCHANGED = "unchanged since the press"
MOVING = "still moving"
UNPROVEN = "not proven new"


@dataclass(frozen=True)
class Anchor:
    tick: int
    asked: float  # Mac monotonic seconds, just before the question
    rtt: float
    boot: int


class LookClock:
    """One console's last press and clock anchor."""

    def __init__(self) -> None:
        self.press: tuple[float, float] | None = None  # (S, E), Mac monotonic seconds
        self.anchor: Anchor | None = None
        self.mark: int | None = None  # the inputs the console's context had seen when the press was noted

    def note_press(self, sent_s: Sequence[float], mark: int | None = None) -> None:
        if sent_s:
            self.press, self.mark = (min(sent_s), max(sent_s)), mark

    def note_anchor(self, tick: int, asked: float, rtt: float, boot: int) -> None:
        """Take a STATUS answer as the anchor, unless the one held is of this boot, still young and tighter."""
        old = self.anchor
        if old is None or old.boot != boot or asked - old.asked > ANCHOR_OLD_S or rtt <= old.rtt + DRIFT * (asked - old.asked):
            self.anchor = Anchor(tick, asked, max(rtt, 0.0), boot)

    def saw_boot(self, boot: int) -> None:
        if self.anchor is not None and self.anchor.boot != boot:
            self.anchor = None

    def drop_anchor(self) -> None:
        self.anchor = None

    def latest_tick(self, mac_s: float) -> float | None:
        """The console tick that ``mac_s`` is no later than, or None with no anchor."""
        anchor = self.anchor
        if anchor is None:
            return None
        since = mac_s - anchor.asked
        return anchor.tick + (since + anchor.rtt + DRIFT * abs(since)) * TICKS_PER_SECOND


_CLOCKS: weakref.WeakKeyDictionary[Any, LookClock] = weakref.WeakKeyDictionary()  # one per console: its context tracker


def look_clock(context: Any) -> LookClock:
    clock = _CLOCKS.get(context)
    if clock is None:
        clock = _CLOCKS[context] = LookClock()
    return clock


def inputs_seen(context: Any) -> int | None:
    """How many inputs the context tracker was told of. A larger number than at the noted press means input went out by a way
    that notes no send times (a hold, a macro, a recipe), and then nothing is "since the press"."""
    return getattr(context, "_inputs", None)


def _picture(record: Any, name: str) -> tuple[int, bytes] | None:
    """``(tick, JPEG)`` of screen ``name`` in a real record, or None (screen 0 top, 1 bottom; 2, the top right eye, is not one)."""
    for header, jpeg in zip(record.headers, record.jpegs, strict=True):
        if header.screen == (1 if name == "bottom" else 0):
            return header.tick, jpeg
    return None


def judge(
    clock: LookClock, records: Sequence[Any], newest: dict[str, Any], first_seq: int | None,
    names: Sequence[str], now: float, quiet_s: float,
) -> str | None:  # fmt: skip
    """One of the four words for the pictures of ``names``, or None to wait for more. ``records`` is the stream's ring, oldest
    first; ``newest`` the newest real record of each screen (it outlives the ring); ``first_seq`` the stream's first real
    record, which is a picture and no change; ``quiet_s`` the time since the newest real record arrived. Call it only with a
    press noted."""
    assert clock.press is not None
    sent, ended = clock.press
    after_press, settled_by = clock.latest_tick(sent), clock.latest_tick(ended + MOVING_S)
    late = now - ended
    if after_press is None or settled_by is None:
        return UNPROVEN if late >= MOVING_S else None
    changed = unknown = False
    for name in names:
        held = [r for r in records if r.kind == "real"]
        last_of_name = newest.get(name)
        if last_of_name is None:
            unknown = True
        elif all(r.seq != last_of_name.seq for r in held):
            held.append(last_of_name)
        before: bytes | None = None
        for record in held:
            found = _picture(record, name)
            if found is None:
                continue
            tick, jpeg = found
            if tick > after_press:
                if record.seq == first_seq:
                    unknown = True  # the stream started after the press: nothing from before it to differ from
                elif jpeg != before:
                    changed = True
            before = jpeg
    if changed:
        if quiet_s >= QUIET_S:
            return CHANGED
        return MOVING if late >= MOVING_S else None
    last = records[-2:]
    if (
        not unknown
        and len(last) == 2
        and all(r.kind == "same" for r in last)
        and all(newest[name].seq == last[0].ref_seq for name in names)
        and last[0].tick > settled_by  # the record before the newest: a "same" tick is taken after the compare
    ):
        return UNCHANGED
    return UNPROVEN if late >= LIMIT_S else None


__all__ = ["CHANGED", "LookClock", "MOVING", "PROOF_ON", "UNCHANGED", "UNPROVEN", "inputs_seen", "judge", "look_clock"]
