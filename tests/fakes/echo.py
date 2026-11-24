"""Fakes for the echo-test driver (threeds_mcp/input/echo.py): a guard, an edges log and a load that share one fake clock.

The fake console's clock is the guard's clock plus ``offset_ms`` and ``drift_ppm``; a press lands after ``latency_ms`` (plus
``load_extra_ms`` while a load round is running; ``phase_extra`` adds more per phase: A before the first round, L during a round,
B after the last one; ``jitter_ms`` adds a uniform 0 to jitter each press; read number ``stale_read`` leaves out the newest press, as a slow SD flush would), is rounded up to a 16.7 ms frame with a random phase, and then a 0 to 10 ms
input poll. All randomness comes from the seeded ``random.Random`` given to the fakes."""

from __future__ import annotations

import random
from dataclasses import dataclass, field

from threeds_mcp.input.echo import EdgesUnavailable

FRAME_MS = 1000.0 / 60.0
POLL_MS = 10.0


class FakeClock:
    def __init__(self, start_ms: float = 1_000_000.0) -> None:
        self.ms = start_ms

    def now(self) -> float:
        return self.ms

    async def sleep(self, seconds: float) -> None:
        self.ms += seconds * 1000.0


@dataclass
class FakeStatus:
    reachable: bool = True
    bound: bool = True


@dataclass
class FakeOutcome:
    ok: bool = True
    error: str = ""
    sent_ms: list[float] = field(default_factory=list)
    reached: bool = True
    lost: bool = False


class FakeGuard:
    """``play`` stamps the fake clock, then advances it by the script's length (the real guard blocks that long)."""

    def __init__(self, clock: FakeClock, *, reachable: bool = True, bound: bool = True, lost: bool = False, not_ok: bool = False,
                 lost_at: int | None = None) -> None:
        self.clock, self.reachable, self.bound, self.lost, self.not_ok = clock, reachable, bound, lost, not_ok
        self.lost_at = lost_at  # the play made after this many good ones loses its reply
        self.plays: list[float] = []  # the send time of every play, in order
        self.calls = 0  # every play call, lost or not

    async def status(self) -> FakeStatus:
        return FakeStatus(self.reachable, self.bound)

    async def play(self, steps) -> FakeOutcome:  # noqa: ANN001
        self.calls += 1
        if self.lost or self.lost_at == len(self.plays):
            return FakeOutcome(ok=False, lost=True, error="reply lost")
        if self.not_ok:
            return FakeOutcome(ok=False, error="guard said no")
        sent = self.clock.now()
        self.plays.append(sent)
        self.clock.ms += sum(step.ms for step in steps)
        return FakeOutcome(sent_ms=[sent] + [sent] * (len(steps) - 1))


class FakeLoadHandle:
    def __init__(self, load: FakeLoad) -> None:
        self._load = load
        self.first_ms = load.clock.now()
        self.end_ms: float | None = None
        self.bytes = 8_294_400
        self._end = self.first_ms + load.round_ms

    @property
    def error(self) -> str:
        load = self._load
        if load.fail_after_ms is not None and load.clock.now() >= self.first_ms + load.fail_after_ms:
            return "LinkLost: the load broke"
        return ""

    def done(self) -> bool:
        if self.end_ms is None and self._load.clock.now() >= self._end:
            self.end_ms = self._end
        return self.end_ms is not None


class FakeLoad:
    def __init__(self, clock: FakeClock, *, round_ms: float = 12_000.0, unavailable: str | None = None,
                 fail_after_ms: float | None = None) -> None:  # fmt: skip
        self.clock, self.round_ms, self.unavailable, self.fail_after_ms = clock, round_ms, unavailable, fail_after_ms
        self.rounds: list[FakeLoadHandle] = []

    def precheck(self) -> str | None:
        return self.unavailable

    def start(self) -> FakeLoadHandle:
        handle = FakeLoadHandle(self)
        self.rounds.append(handle)
        return handle

    def active(self, t_ms: float) -> bool:
        return any(h.first_ms <= t_ms < h._end for h in self.rounds)  # noqa: SLF001


class FakeEdges:
    """``read`` returns the test app's edges.csv as it would be now, built from the fake guard's plays."""

    def __init__(self, clock: FakeClock, guard: FakeGuard, load: FakeLoad, rng: random.Random, *, offset_ms: float = 5_000_000.0,
                 drift_ppm: float = 0.0, latency_ms: float = 12.0, load_extra_ms: float = 0.0, quantize: bool = True,
                 drop_press: int | None = None, extra_edge_after: int | None = None, replace_at_read: int | None = None,
                 missing: str | None = None, missing_after_reads: int = 0, phase_extra: dict[str, float] | None = None,
                 jitter_ms: float = 0.0, stale_read: int | None = None) -> None:  # fmt: skip
        self.clock, self.guard, self.load, self.rng = clock, guard, load, rng
        self.offset_ms, self.drift_ppm, self.latency_ms, self.load_extra_ms = offset_ms, drift_ppm, latency_ms, load_extra_ms
        self.quantize, self.drop_press, self.extra_edge_after = quantize, drop_press, extra_edge_after
        self.replace_at_read, self.missing, self.missing_after_reads = replace_at_read, missing, missing_after_reads
        self.phase_extra, self.jitter_ms, self.stale_read = phase_extra or {}, jitter_ms, stale_read
        self.reads = 0
        self._landed: dict[int, int] = {}  # play index -> landing ms (drawn once, so the file only grows)
        self._phase0 = rng.uniform(0.0, FRAME_MS)

    def _phase(self, sent: float) -> str:
        if not self.load.rounds or sent < self.load.rounds[0].first_ms:
            return "A"
        return "L" if self.load.active(sent) else "B"

    def _land(self, index: int, sent: float) -> int:
        if index not in self._landed:
            lat = self.latency_ms + (self.load_extra_ms if self.load.active(sent) else 0.0) + self.phase_extra.get(self._phase(sent), 0.0)
            lat += self.rng.uniform(0.0, self.jitter_ms) if self.jitter_ms else 0.0
            true = self.offset_ms + sent * (1.0 + self.drift_ppm * 1e-6) + lat
            if self.quantize:
                frames = (true - self._phase0) // FRAME_MS + 1
                true = self._phase0 + frames * FRAME_MS + self.rng.uniform(0.0, POLL_MS)
            self._landed[index] = int(true)
        return self._landed[index]

    async def read(self) -> bytes:
        self.reads += 1
        if self.missing is not None and self.reads > self.missing_after_reads:
            raise EdgesUnavailable(self.missing)
        lines = ["ms,frame,input,edge"]
        for index, sent in enumerate(self.guard.plays):
            if index == self.drop_press or (self.reads == self.stale_read and index == len(self.guard.plays) - 1):  # a slow flush
                continue
            ms = self._land(index, sent)
            lines += [f"{ms},{ms // 17},X,down", f"{ms + 100},{ms // 17 + 6},X,up", f"{ms + 120},{ms // 17 + 7},A,down"]
            if self.extra_edge_after == index:
                lines.append(f"{ms + 50},{ms // 17 + 3},X,down")
        text = "\n".join(lines) + "\n"
        if self.replace_at_read is not None and self.reads >= self.replace_at_read:
            text = "ms,frame,input,edge\n1,1,B,down\n"
        return text.encode()
