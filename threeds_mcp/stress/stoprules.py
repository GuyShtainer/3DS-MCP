"""The stop rules and the start checks (MULTI-CONSOLE 4.4, R2-S5), every one reading through an injectable reader.

``StopRules.check(readings)`` is called every 2 s with one ``Readings``; it returns the text of the first rule that fires, or None. The
readings come from ``Readers`` (real ones read ``sysctl`` and ``ps``; tests pass fakes). The pressure level is read once at start: warn
(2) at start is fine (the Mac at rest was measured at 2 with swap nearly full), a level ABOVE the start value or critical (4) stops.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

LOAD_FRACTION = 0.75
LOAD_FOR_S = 10.0
START_LOAD_FRACTION = 0.375  # half the cap
CRITICAL = 4
SWAP_GROWTH_MB = 512
SWAP_FREE_MIN_MB = 512
RSS_MAX_MB = 1024
WATCHDOG_LATE_S = 5.0
LINK_DOWN_MAX_S = 30.0
FREE_DISK_MIN_GB = 10.0
GUARD_REASONS = ("LEASE_NONE", "GUARD_NOT_BOUND")
LATCH_REASON = "LATCH_SET"  # a console refuses everything until a human clears its latch: the step would run short a console unseen (M3-3)


@dataclass(frozen=True)
class Readings:
    """One 2 s check's inputs. Times are seconds on the runner's monotonic clock."""

    now_s: float
    load1: float
    cores: int
    pressure: int
    swap_used_mb: float
    swap_free_mb: float
    server_rss_mb: float
    check_late_s: float = 0.0  # how late this check ran against its 2 s schedule
    unknown_seen: bool = False
    result_reasons: tuple[str, ...] = ()  # the reason names of the results since the last check
    link_down_s: Mapping[str, float] = field(default_factory=dict)  # console id -> seconds its link has been down
    other_heavy: str | None = None  # a pytest, a merged gate, its lock file or the "Mac busy" marker, named
    quit_pressed: bool = False


class StopRules:
    def __init__(self, start_pressure: int, swap_used_at_step_start_mb: float) -> None:
        self._start_pressure = start_pressure
        self._swap_at_step = swap_used_at_step_start_mb
        self._load_over_since: float | None = None

    def new_step(self, swap_used_mb: float) -> None:
        """A new step begins: swap growth is counted from here."""
        self._swap_at_step = swap_used_mb
        self._load_over_since = None

    def check(self, r: Readings) -> str | None:
        if r.quit_pressed:
            return "Guy pressed q"
        if r.unknown_seen:
            return "an UNKNOWN result (it latched; a human clears it)"
        hit = next((reason for reason in GUARD_REASONS if reason in r.result_reasons), None)
        if hit:
            return f"{hit}: the guard's binding or lease is gone"
        if LATCH_REASON in r.result_reasons:
            return "a console latched (LATCH_SET): a human clears it"
        if r.check_late_s > WATCHDOG_LATE_S:
            return f"the watchdog: a check ran {r.check_late_s:.1f} s late"
        if r.pressure >= CRITICAL or r.pressure > self._start_pressure:
            return f"memory pressure level {r.pressure} (read {self._start_pressure} at start)"
        if r.swap_used_mb - self._swap_at_step > SWAP_GROWTH_MB:
            return f"swap grew by {r.swap_used_mb - self._swap_at_step:.0f} MB in this step"
        if r.swap_free_mb < SWAP_FREE_MIN_MB:
            return f"swap free is {r.swap_free_mb:.0f} MB"
        if r.server_rss_mb > RSS_MAX_MB:
            return f"the server's resident memory is {r.server_rss_mb:.0f} MB"
        down = sorted(cid for cid, secs in r.link_down_s.items() if secs > LINK_DOWN_MAX_S)
        if down:
            return f"the link of {', '.join(down)} was down for more than {LINK_DOWN_MAX_S:.0f} s"
        if r.other_heavy:
            return f"another heavy job: {r.other_heavy}"
        return self._load(r)

    def _load(self, r: Readings) -> str | None:
        if r.load1 > LOAD_FRACTION * r.cores:
            if self._load_over_since is None:
                self._load_over_since = r.now_s
            if r.now_s - self._load_over_since >= LOAD_FOR_S:
                return f"load {r.load1:.1f} over {LOAD_FRACTION} x {r.cores} cores for {LOAD_FOR_S:.0f} s"
        else:
            self._load_over_since = None
        return None


def start_refusal(*, free_disk_gb: float, load1: float, cores: int, pressure: int, swap_free_mb: float, other_heavy: str | None = None) -> str | None:
    """The runner refuses to start: under 10 GB free disk, the load already over half the cap, pressure at critical (R2-S5: warn is fine),
    swap free under 512 MB, or another heavy job seen. Returns the reason or None."""
    if free_disk_gb < FREE_DISK_MIN_GB:
        return f"only {free_disk_gb:.1f} GB of disk is free (10 GB needed)"
    if load1 > START_LOAD_FRACTION * cores:
        return f"the load is already {load1:.1f} (over half the cap of {LOAD_FRACTION} x {cores} cores)"
    if pressure >= CRITICAL:
        return "the memory pressure level is critical (4)"
    if swap_free_mb < SWAP_FREE_MIN_MB:
        return f"swap free is {swap_free_mb:.0f} MB (512 MB needed)"
    if other_heavy:
        return f"another heavy job: {other_heavy}"
    return None
