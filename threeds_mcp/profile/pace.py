"""Pacing for the sampling profiler (plan §3.5, §4.2, §4.3). Pure: no I/O, no clock, nothing from ``gdb/`` or ``server/``.

The gap after each sample is K22's share rule, word for word at the cap, and only stricter below it::

    gap = max(1/hz - h, h_max / s, floor) * j        j uniform in [1.0, 1.5]

``h`` is the last halt, ``h_max`` the largest so far, ``s`` the allowed halted share (at most 0.10), ``floor`` 0.6 s before the
second sample and 0.4 s after. The jitter only lengthens a gap, so it never weakens the share. Every cycle (halt plus gap) is
then at most s/(1+s) halted. A pacer measures nothing: the caller passes halts and the time left.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

# K22's constants, copied (a test pins them equal to the ones in K22's inspect module).
HALT_SHARE = 10
HALT_FLOOR_FIRST_S = 0.6
HALT_FLOOR_NEXT_S = 0.4

SHARE_MAX = 1.0 / HALT_SHARE  # 0.10: the share is never above K22's
SHARE_MIN = 0.01
HZ_MIN = 0.2
HZ_MAX = 2.5
JITTER_MIN = 1.0  # jitter only lengthens a gap
JITTER_MAX = 1.5
OFFLINE_RESERVE_S = 20.0
SAMPLE_HALT_CAP_S = 1.0  # one sample's halt, checked between its reads (a starting point; sitting row PR-2 decides)


class _Uniform(Protocol):
    def uniform(self, a: float, b: float) -> float: ...


@dataclass(frozen=True)
class PaceReport:
    """What the pacer saw: ``samples``, halted seconds (total, largest), the wall seconds they are measured against, the
    share ``halted_total_s / elapsed_s`` and the rate ``samples / elapsed_s`` (0.0 when there is no elapsed time)."""

    samples: int
    halted_total_s: float
    halted_max_s: float
    elapsed_s: float
    halted_share: float
    effective_hz: float


class Pacer:
    """Decides how long to wait after each sample. Raises ``ValueError`` for ``hz`` or ``share`` out of range (the tool refuses
    them before any packet, so this is a second line)."""

    def __init__(self, hz: float, share: float, rng: _Uniform) -> None:
        if not HZ_MIN <= hz <= HZ_MAX:
            raise ValueError(f"hz {hz} outside {HZ_MIN}..{HZ_MAX}")
        if not SHARE_MIN <= share <= SHARE_MAX:
            raise ValueError(f"share {share} outside {SHARE_MIN}..{SHARE_MAX}")
        self.hz = hz
        self.share = share
        self._rng = rng
        self._samples = 0
        self._halted_total = 0.0
        self._halted_max = 0.0
        self._gaps_total = 0.0

    def gap(self, halted_s: float) -> float:
        """Record one sample's halt and return the seconds to wait before the next interrupt (never under the floor)."""
        if halted_s < 0:
            raise ValueError("a halt cannot be negative")
        self._samples += 1
        self._halted_total += halted_s
        self._halted_max = max(self._halted_max, halted_s)
        floor = HALT_FLOOR_FIRST_S if self._samples == 1 else HALT_FLOOR_NEXT_S
        base = max(1.0 / self.hz - halted_s, self._halted_max / self.share, floor)
        gap = base * self._rng.uniform(JITTER_MIN, JITTER_MAX)
        self._gaps_total += gap
        return gap

    def report(self, elapsed_s: float | None = None) -> PaceReport:
        """The totals so far. ``elapsed_s`` is the loop's wall time on our side; without it the halts plus the gaps handed out."""
        elapsed = self._halted_total + self._gaps_total if elapsed_s is None else elapsed_s
        share = self._halted_total / elapsed if elapsed > 0 else 0.0
        hz = self._samples / elapsed if elapsed > 0 else 0.0
        return PaceReport(self._samples, self._halted_total, self._halted_max, elapsed, share, hz)


def may_start(time_left_s: float, reserve_s: float) -> bool:
    """A sample starts only with at least ``reserve_s`` left (offline reserve + halt budget + two rsp timeouts, §4.2)."""
    return time_left_s >= reserve_s


def may_read(time_left_s: float, halted_so_far_s: float, rsp_s: float) -> bool:
    """One more read inside a sample needs time for this read and the resume (two rsp timeouts) on top of the offline reserve,
    and the sample's halt so far under ``SAMPLE_HALT_CAP_S``. A read that is not allowed is skipped, never cancelled."""
    return time_left_s >= OFFLINE_RESERVE_S + 2 * rsp_s and halted_so_far_s < SAMPLE_HALT_CAP_S
