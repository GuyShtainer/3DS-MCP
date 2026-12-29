"""Fake clock: virtual time plus the clock facade (copied from probe_fakes.FakeClock, extended)."""

from __future__ import annotations

import threading

from threeds_mcp.server.facade import ClockSample, ConsoleTime


class FakeClock:
    """Virtual time: ``advance`` moves it, nothing really waits. Implements ``ClockFacade``."""

    def __init__(self, base_wall: float = 1_800_000_000.0, base_mono: float = 1000.0) -> None:
        self._t = 0.0
        self._base_mono = base_mono
        self.base_wall = base_wall
        self._lock = threading.Lock()
        self.samples: list[ClockSample] = []
        self.console_estimate: ConsoleTime | None = None

    def _elapsed(self) -> float:
        with self._lock:
            return self._t

    def mono(self) -> float:
        return self._base_mono + self._elapsed()

    def wall(self) -> float:
        return self.base_wall + self._elapsed()

    def wall_at(self, mono: float) -> float:
        return self.base_wall + (mono - self._base_mono)

    def advance(self, seconds: float) -> None:
        with self._lock:
            self._t += max(0.0, seconds)

    def sleep(self, seconds: float) -> None:
        self.advance(seconds)

    def console_time(self) -> ConsoleTime | None:
        return self.console_estimate

    def add_sample(self, sample: ClockSample) -> None:
        self.samples.append(sample)

    def forget(self) -> None:
        self.samples.clear()
        self.console_estimate = None
