"""A fake sound source for ``n3ds_audio_capture(input="link")`` (mcp-336): the console side of the tool without a console.

It answers the start like an MCPPROBE app with the sound tap, and drops chunk files (built from the table of the plan, 3.3,
independent of ``appprobe/sound.py``) into a dict the tool's pull reads. It never touches a vFile road: ``stock_calls`` stays 0
and a test asserts it.
"""

from __future__ import annotations

import math
import struct
import zlib
from dataclasses import dataclass, field

from threeds_mcp.appprobe.sound import SoundBusy, SoundLinkError, StartAnswer, chunk_name
from threeds_mcp.server.results import Reason, Refused

RATE = 16364
TPS = 268_111_856
SESSION, SEQ = 7, 3
LAST, TAP, STOPPED, SUSPENDED, SD = 1, 2, 4, 8, 16


def ticks(ms: float) -> int:
    return int(ms * TPS / 1000)


def chunk(n: int, samples: list[int], *, flags: int = 0, tick_ms: float = 0.0, rate: int = RATE, channels: int = 1, dry: int = 0xFFFFFFFF, dropped: int = 0) -> bytes:  # dropped: header 0x34, libctru's ndsp dropped frames
    """One chunk file: a 64-byte header (CRCs), then the 16-bit samples."""
    payload = struct.pack(f"<{len(samples)}h", *samples)
    head = bytearray(64)
    head[0:4] = b"MCPA"
    struct.pack_into("<HHII", head, 4, 1, 64, n, flags)
    struct.pack_into("<IHH", head, 0x10, rate, channels, 16)
    struct.pack_into("<II", head, 0x18, len(samples) // channels, 0)
    struct.pack_into("<QQ", head, 0x20, 0, ticks(tick_ms))
    struct.pack_into("<II", head, 0x30, dry, dropped)
    struct.pack_into("<I", head, 0x38, zlib.crc32(payload))
    struct.pack_into("<I", head, 0x3C, zlib.crc32(bytes(head[:0x3C])))
    return bytes(head) + payload


def tone(seconds: float, hz: float = 1000.0, amp: float = 0.5, *, starve: tuple[int, ...] = (), rate: int = RATE, block: int = 1700, offset: int = 0) -> list[int]:
    """A sine; ``starve`` lists block numbers (of ``block`` samples) that are silent: the starve pattern."""
    out = []
    for i in range(round(seconds * rate)):
        quiet = ((i + offset) // block) in starve
        out.append(0 if quiet else int(amp * 32767 * math.sin(2 * math.pi * hz * (i + offset) / rate)))
    return out


def two_second_chunks(samples: list[int], *, end: bool = True, dry: tuple[int, int] | None = None) -> dict[int, bytes]:
    """``samples`` cut into 2 s chunks (n = 0, 1, ...), then the end chunk (bit 0)."""
    per = 2 * RATE
    files: dict[int, bytes] = {}
    n = 0
    for at in range(0, len(samples), per):
        part = samples[at : at + per]
        files[n] = chunk(n, part, tick_ms=at * 1000 / RATE, dry=dry[n % 2] if dry else 0xFFFFFFFF)
        n += 1
    if end:
        files[n] = chunk(n, [], flags=LAST, tick_ms=len(samples) * 1000 / RATE)
    return files


def start_answer(status: int = 0, rate: int = RATE, channels: int = 1) -> StartAnswer:
    return StartAnswer(status, rate, channels, 2 * rate, 16, 0)


@dataclass
class FakeSoundSource:
    """``SoundSource``: ``files`` by chunk number, a scripted start, a link that can go down or die mid-capture."""

    files: dict[int, bytes] = field(default_factory=dict)
    answer: StartAnswer = field(default_factory=start_answer)
    up: bool = True
    debugger: bool = False
    status_unreadable: bool = False
    start_error: Exception | None = None
    die_after_gets: int | None = None  # the link fails on every exists after this many gets
    busy: list[int] = field(default_factory=list)
    stop_fails: bool = False  # the stop rides the same dead link
    counter_reads: list = field(default_factory=list)  # (snd_chunks_dropped, snd_seq_next) answers in order; empty or None: unreadable
    counter_calls: int = 0
    app: str = "probeapp"
    starts: list[tuple[str, int, str]] = field(default_factory=list)
    stops: list[str] = field(default_factory=list)
    gets: list[int] = field(default_factory=list)
    stock_calls: int = 0
    closed: int = 0

    def resolve_app(self, requested: str) -> str:
        return requested or self.app

    def start_budget_s(self) -> float:
        return 10.0

    async def link_up(self) -> bool:
        return self.up

    async def debugger_on(self) -> bool:
        return self.debugger or self.status_unreadable

    async def start(self, session, app: str, seconds: int, mode: str):  # noqa: ANN001, ANN201
        from threeds_mcp.screens.audio import SoundStart  # noqa: PLC0415 - the name is new in SW-2b

        self.starts.append((app, seconds, mode))
        if self.start_error is not None:
            raise self.start_error
        return SoundStart(self.answer, SESSION, SEQ, app)

    async def stop(self, session, app: str) -> None:  # noqa: ANN001
        if self.stop_fails:
            raise SoundLinkError("the link was lost")
        self.stops.append(app)

    async def snd_counters(self, session, app: str):  # noqa: ANN001, ANN201
        self.counter_calls += 1
        return self.counter_reads.pop(0) if self.counter_reads else None

    def _n(self, name: str) -> int:
        return int(name[-12:-4], 16)

    def _dead(self) -> bool:
        return self.die_after_gets is not None and len(self.gets) >= self.die_after_gets

    async def exists(self, start, name: str) -> bool:
        if self._dead():
            raise SoundLinkError("the link was lost")
        return self._n(name) in self.files

    async def get(self, start, name: str) -> bytes:
        if self._dead():
            raise SoundLinkError("the link was lost")
        n = self._n(name)
        self.gets.append(n)
        if self.busy and self.busy[0] == n:
            self.busy.pop(0)
            raise SoundBusy(name)
        return self.files[n]

    def close(self) -> None:
        self.closed += 1


def refused_abi() -> Refused:
    return Refused(Reason.PROBE_ABI, "the probe is older than 1.4")


class Clock:
    """A fake monotonic clock the pull's sleeps advance."""

    def __init__(self) -> None:
        self.t = 0.0

    async def sleep(self, s: float) -> None:
        self.t += s

    def __call__(self) -> float:
        return self.t


__all__ = ["Clock", "FakeSoundSource", "chunk", "chunk_name", "start_answer", "tone", "two_second_chunks"]
