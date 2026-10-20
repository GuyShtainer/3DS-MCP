"""The shot-fed clock model (PLAN 3.7, R2-m7).

The modelled quantity is ``q = name time - host time at the A packet`` (both on the 3DS 1900 epoch):
the console clock offset PLUS the A-to-name delay, which is exactly what the search window needs.

* A shot counts as a sample only when it was the single unambiguous hit and, in the test app,
  ``last_shot_match`` is true (the caller decides; this module only stores).
* The window narrows only with ``MIN_SAMPLES_NARROW`` fresh samples, to ``3 sigma + NARROW_PAD_MS``
  (the floor), never wider than the calibrated wide window.
* Samples older than ``clock_max_age_min`` are dropped (the crystal drifts about 20 ppm).
* A miss never widens anything: with fewer samples the window is the wide one, which outside the
  test app is not allowed at all (the caller refuses).
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass

from threeds_mcp.screens.timing import MIN_SAMPLES_NARROW, NARROW_PAD_MS, NARROW_SIGMA_K


@dataclass(frozen=True)
class WindowPlan:
    """Where to look for the ``_top`` name: ``center_q_ms`` after the A packet, ``half_ms`` either side."""

    center_q_ms: float
    half_ms: float
    wide: bool
    samples: int


class SampleBook:
    """Fresh ``q`` samples of this server process, newest last."""

    def __init__(self) -> None:
        self._items: list[tuple[float, float]] = []  # (host mono seconds, q ms)

    def add(self, at_mono: float, q_ms: float) -> None:
        """Record one counted sample."""
        self._items.append((at_mono, q_ms))

    def fresh(self, now_mono: float, max_age_s: float) -> list[float]:
        """The ``q`` values no older than ``max_age_s``, oldest first."""
        return [q for at, q in self._items if 0 <= now_mono - at <= max_age_s]

    def plan(self, now_mono: float, max_age_s: float, wide_ms: float, default_q_ms: float | None) -> WindowPlan | None:
        """Plan the window, or None when there is neither a sample nor a default to centre on.

        ``default_q_ms`` is the console-clock model's offset plus the calibrated A-to-name delay.
        """
        values = self.fresh(now_mono, max_age_s)
        if len(values) >= MIN_SAMPLES_NARROW:
            half = min(wide_ms, NARROW_SIGMA_K * statistics.pstdev(values) + NARROW_PAD_MS)
            return WindowPlan(statistics.fmean(values), half, False, len(values))
        if values:
            return WindowPlan(values[-1], wide_ms, True, len(values))
        if default_q_ms is None:
            return None
        return WindowPlan(default_q_ms, wide_ms, True, 0)
