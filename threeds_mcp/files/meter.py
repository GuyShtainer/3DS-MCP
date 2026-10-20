"""One budget for one transfer: bytes moved and wall-clock time, shared by every phase (PLAN 3.6, F13).

A ``put`` is stat, back-up read, write, read-back and (on a mismatch) restore. All of it counts against
ONE ``Meter``: the byte cap and the deadline cover the whole put, and the vFile client consults the
deadline before every request (so a stat, open or close stall is counted too), and bounds each socket
wait by the time left.
"""

from __future__ import annotations

from collections.abc import Callable


class TooLarge(Exception):
    """The transfer would move more than the cap."""


class TimedOut(Exception):
    """The time budget of one transfer is used up."""


class Meter:
    """Counts bytes moved and enforces the byte cap and the deadline. Call it with a byte count per piece."""

    def __init__(self, cap: int, deadline_s: float, mono: Callable[[], float]) -> None:
        self.cap, self.moved, self._mono = cap, 0, mono
        self._deadline = mono() + deadline_s

    def __call__(self, count: int) -> None:
        self.moved += count
        if self.moved > self.cap:
            raise TooLarge
        self.check()

    def remaining(self) -> float:
        """Seconds left before the deadline (negative once it has passed)."""
        return self._deadline - self._mono()

    def check(self) -> None:
        """Raise :class:`TimedOut` when the deadline has passed."""
        if self.remaining() < 0:
            raise TimedOut
