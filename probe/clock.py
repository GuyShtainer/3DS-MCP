"""Injectable clock: every timing decision in the probes goes through one of these."""
from __future__ import annotations

import time
from typing import Protocol


class Clock(Protocol):
    """Time source with a monotonic and a wall reading (seconds) and a sleep."""

    def mono(self) -> float: ...

    def wall(self) -> float: ...

    def sleep(self, seconds: float) -> None: ...


class RealClock:
    """The system clock."""

    def mono(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()

    def sleep(self, seconds: float) -> None:
        if seconds > 0:
            time.sleep(seconds)
