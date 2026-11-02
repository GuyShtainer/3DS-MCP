"""The probe clock fit (PLAN 3.4): how far the app's tick clock is from the server's monotonic clock.

``offset = app_ms - server_ms``. An answer carries ``app_ms`` (sampled by the app after the listing that showed the
marker and before the rename). The marker's creation began at server time ``t_go`` and the server saw the answer at
``t_seen``, so ``offset`` lies in ``[app_ms - t_seen, app_ms - t_go]``. The fit keeps the largest lower bound ``lo``
and the smallest upper bound ``hi`` over all answers of one (pid, boot nonce), each bound widened by ``probe_clock_ppm``
of its age. Two sources of unsafety are named, not hidden:

* bounds that CROSS (``lo > hi + margin``) mean the tick rate or the conversion is wrong and the expiry's safety (an
  app clock at least as fast as assumed) is gone: ``crossed`` becomes true and stays true until :meth:`reset`;
* a jump (an unseen pause of the tick) shows up as a crossing at the next answer, or as ``hi - lo`` growing.

The system tick runs at 268 111 856 Hz in both CPU modes (n3ds-systems consult, section 3); whether it counts in sleep
is open (the app bumps ``clock_epoch`` on wake and accepts only a hello after it). The app clock is a u32 in ms: it
wraps after 49.7 days of uptime, which this fit does not model (the app would restart long before a probe sitting).
"""

from __future__ import annotations

import math
from dataclasses import dataclass

U32 = 1 << 32


@dataclass
class ClockFit:
    """One fit; times are server monotonic milliseconds (floats)."""

    ppm: float
    margin_ms: float
    lo: float | None = None
    hi: float | None = None
    stamp: float = 0.0  # server time at which ``lo`` and ``hi`` were last combined
    crossed: bool = False
    observations: int = 0

    def reset(self) -> None:
        """Forget everything (a new pid, a new boot nonce, a NO_ANSWER)."""
        self.lo = self.hi = None
        self.crossed = False
        self.observations = 0

    def _widened(self, now_ms: float) -> tuple[float, float] | None:
        if self.lo is None or self.hi is None:
            return None
        slack = abs(now_ms - self.stamp) * self.ppm / 1e6
        return self.lo - slack, self.hi + slack

    def observe(self, app_ms: int, t_go_ms: float, t_seen_ms: float) -> None:
        """Fold in one answer: ``app_ms`` sampled between the marker's creation start and the server seeing the answer."""
        if t_seen_ms < t_go_ms:
            raise ValueError("an answer cannot be seen before its marker was started")
        new_lo, new_hi = app_ms - t_seen_ms, app_ms - t_go_ms
        old = self._widened(t_seen_ms)
        lo, hi = (new_lo, new_hi) if old is None else (max(old[0], new_lo), min(old[1], new_hi))
        self.lo, self.hi, self.stamp = lo, hi, t_seen_ms
        self.observations += 1
        if lo > hi + self.margin_ms:
            self.crossed = True

    @property
    def valid(self) -> bool:
        """True when there is a fit that has not crossed."""
        return self.lo is not None and not self.crossed

    def bounds(self, now_ms: float) -> tuple[float, float] | None:
        """(lo, hi) of the offset at ``now_ms``, widened by the ppm rule; None without a fit."""
        return self._widened(now_ms)

    def uncertainty(self, now_ms: float) -> float | None:
        """``hi - lo`` at ``now_ms`` in ms (never negative); None without a fit."""
        span = self._widened(now_ms)
        return None if span is None else max(0.0, span[1] - span[0])

    def expiry(self, expiry_server_ms: float, now_ms: float) -> int:
        """The marker's ``<exp>`` for a request that must be dead by server time ``expiry_server_ms``: ``E + lo``.

        The true offset is at least ``lo``, so the app's clock reaches this value no later than server time ``E``.
        Masked to 32 bits like the app clock (it wraps after 49.7 days). It may come out as exactly 0, which a marker
        name cannot carry for anything but a hello: the caller must then send a hello first (new bounds move it)."""
        span = self._widened(expiry_server_ms)  # widened at E, the moment the bound is used, not at "now" (review m7)
        if span is None:
            raise ValueError("no fit: send a hello first")
        value = math.floor(expiry_server_ms + span[0]) % U32  # floor, not int(): a negative sum must round DOWN (earlier)
        return value

    def server_ms_at_least(self, app_ms: float, now_ms: float) -> float:
        """The latest server time an app-clock reading ``app_ms`` can correspond to: ``app_ms - lo`` (offset >= lo)."""
        span = self._widened(now_ms)
        if span is None:
            raise ValueError("no fit")
        return app_ms - span[0]

    def server_ms_at_most(self, app_ms: float, now_ms: float) -> float:
        """The earliest server time ``app_ms`` can correspond to: ``app_ms - hi``."""
        span = self._widened(now_ms)
        if span is None:
            raise ValueError("no fit")
        return app_ms - span[1]
