"""Sound over the link, host side (mcp-336, plan SOUND-WIFI-PLAN 3.2-3.5 and 4.1): parse, check and stitch the chunks.

Pure decode, standard library only. It builds against the golden bytes of the plan (3.5), never against the helper's
code. The pull loop takes ``exists`` and ``get`` callables, so the tool (SW-2b) only wires it; no tool lives here.
"""

from __future__ import annotations

import asyncio
import json
import math
import os
import struct
import sys
import time
import wave
import zlib
from array import array
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path

TICKS_PER_SECOND = 268_111_856  # the system tick, 8,192.1 ticks per DSP frame at 32,728 Hz
CHUNK_MAGIC = b"MCPA"
HEADER_BYTES = 64
RATES = (16364, 32728)
POLL_S = 0.5
KEEP_WINDOW = 16  # the helper's keep window K: it deletes chunk n - K, so only the newest K numbers are on the card (an outage leaves a run of any length missing below them)
END_SLACK_S = 10.0  # the pull ends at seconds + one chunk length + this
FLAG_LAST, FLAG_TAP, FLAG_STOPPED, FLAG_SUSPENDED, FLAG_SD, FLAG_EXIT, FLAG_EARLY = (1 << i for i in range(7))
_SEGMENT_FLAGS = FLAG_TAP | FLAG_STOPPED | FLAG_SUSPENDED | FLAG_SD  # bits 1-4 start a new segment
# the list a span before a flagged chunk goes in; one name per span, so this is the order when several bits are set
_SPAN_BY_FLAG = ((FLAG_TAP, "tap_gaps"), (FLAG_SD, "sd_drops"), (FLAG_SUSPENDED, "suspended"), (FLAG_STOPPED, "stopped"))


class ChunkError(Exception):
    """A chunk (or the set of chunks) is not usable. ``cause`` is ``crc`` for a bad chunk, ``format`` for a clip-wide fault."""

    def __init__(self, cause: str, text: str) -> None:
        super().__init__(text)
        self.cause = cause
        self.text = text


class SoundBusy(Exception):
    """The link answered BUSY (another connection's transfer): the pull retries at its next poll."""


class SoundLinkError(Exception):
    """The link is unreachable for this call (the tool maps its ``link_unreachable`` here)."""


@dataclass(frozen=True)
class Chunk:
    n: int
    flags: int
    rate: int
    channels: int
    frames: int
    gap_frames_before: int
    first_frame: int
    first_tick: int
    dry: int
    dropped: int
    payload_crc: int
    header_crc: int
    samples: tuple[int, ...]

    @property
    def last(self) -> bool:
        return bool(self.flags & FLAG_LAST)

    @property
    def tap_overrun(self) -> bool:
        return bool(self.flags & FLAG_TAP)

    @property
    def stopped(self) -> bool:
        return bool(self.flags & FLAG_STOPPED)

    @property
    def suspended(self) -> bool:
        return bool(self.flags & FLAG_SUSPENDED)

    @property
    def sd_drop(self) -> bool:
        return bool(self.flags & FLAG_SD)

    @property
    def closed_early(self) -> bool:
        return bool(self.flags & FLAG_EARLY)


def parse_chunk(data: bytes) -> Chunk:
    """Strict decode of one ``snd-`` file (3.3): sizes, both CRCs, magic, version, flags and format fields."""
    data = bytes(data)
    if len(data) < HEADER_BYTES:
        raise ChunkError("crc", f"chunk is {len(data)} bytes, under the 64-byte header")
    if zlib.crc32(data[:0x3C]) & 0xFFFFFFFF != struct.unpack_from("<I", data, 0x3C)[0]:
        raise ChunkError("crc", "chunk header CRC mismatch")
    if data[:4] != CHUNK_MAGIC:
        raise ChunkError("crc", "chunk magic is not MCPA")
    version, hbytes, n, flags = struct.unpack_from("<HHII", data, 4)
    rate, channels, bits = struct.unpack_from("<IHH", data, 0x10)
    frames, gap = struct.unpack_from("<II", data, 0x18)
    first_frame, first_tick = struct.unpack_from("<QQ", data, 0x20)
    dry, dropped, payload_crc, header_crc = struct.unpack_from("<IIII", data, 0x30)
    if (version, hbytes, bits) != (1, HEADER_BYTES, 16) or flags >> 7 or rate not in RATES or channels not in (1, 2):
        raise ChunkError("crc", "chunk header fields are outside the format of 3.3")
    if len(data) != HEADER_BYTES + frames * channels * 2:
        raise ChunkError("crc", f"chunk size {len(data)} does not match {frames} frames of {channels} channel(s)")
    payload = data[HEADER_BYTES:]
    if zlib.crc32(payload) & 0xFFFFFFFF != payload_crc:
        raise ChunkError("crc", "chunk payload CRC mismatch")
    samples = struct.unpack(f"<{frames * channels}h", payload)
    return Chunk(n, flags, rate, channels, frames, gap, first_frame, first_tick, dry, dropped, payload_crc, header_crc, samples)


@dataclass(frozen=True)
class StartAnswer:
    status: int  # 0 started, 1 unsupported (no tap), 2 stopped, 3 replaced
    rate: int
    channels: int
    chunk_frames: int
    keep: int
    start_tick: int


def parse_start_answer(payload: bytes) -> StartAnswer:
    """The 28-byte answer of cmd 13 (3.4)."""
    if len(payload) != 28:
        raise ValueError(f"the sound answer is 28 bytes, not {len(payload)}")
    status, rate, channels, _pad, chunk_frames, keep, start_tick = struct.unpack("<IIHHIIQ", payload)
    return StartAnswer(status, rate, channels, chunk_frames, keep, start_tick)


def chunk_name(session: int, seq: int, n: int) -> str:
    return f"snd-{session:08x}-{seq:08x}-{n:08x}.bin"


# --------------------------------------------------------------------------- the pull loop (4.1 step 2)


@dataclass
class PullResult:
    chunks: dict[int, Chunk] = field(default_factory=dict)
    lost: dict[int, str] = field(default_factory=dict)  # n -> cause: lost, busy, crc, link
    ended: str = ""  # "end" (the bit-0 chunk came) or "deadline"
    tail_lost: str | None = None  # at the deadline with no end chunk: the cause of what never came
    busy_retries: int = 0


async def _first_present(exists: Callable[[str], Awaitable[bool]], session: int, seq: int, numbers: Iterable[int], busy: set[int],
                         out: "PullResult", expired: Callable[[], bool]) -> int | None:
    """The first of ``numbers`` that exists; None when none does, when a BUSY answer leaves it unknown, or at the deadline (checked
    before every stat, so a scan never outlives the pull)."""
    for ahead in numbers:
        if expired():
            return None
        try:
            if await exists(chunk_name(session, seq, ahead)):
                return ahead
        except SoundBusy:
            busy.add(ahead)
            out.busy_retries += 1
            return None  # unknown, not absent: nothing between is booked lost until the answer is real
    return None


async def _find_ahead(exists: Callable[[str], Awaitable[bool]], newest: Callable[[], Awaitable[int | None]] | None, session: int, seq: int,
                      nxt: int, keep: int, limit: int, busy: set[int], out: "PullResult", expired: Callable[[], bool]) -> int | None:
    """R2: the lowest live chunk above ``nxt`` after a long stall. The live ones are the last ``keep`` numbers, so with the newest known
    (the helper's ``snd_seq_next`` counter) the scan starts at ``newest - keep + 1``; without it, the next ``keep + 1`` numbers are tried,
    then one stat every ``keep`` numbers (up to ``limit``) lands in that window whatever its position, and the scan starts ``keep`` numbers under the hit."""
    lo = nxt + 1
    top = None
    if newest is not None:
        try:
            top = await newest()
        except Exception:  # noqa: BLE001 - a counter that cannot be read leaves the stride probe to do it
            top = None
    if top is None:
        near = await _first_present(exists, session, seq, range(lo, lo + keep + 1), busy, out, expired)  # a card-refused hole is short
        if near is not None:
            return near
        hit = await _first_present(exists, session, seq, range(lo + keep + 1, limit + 1, keep), busy, out, expired)
        if hit is None:
            return None
        top = hit
    return await _first_present(exists, session, seq, range(max(lo, top - keep + 1), top + 1), busy, out, expired)


async def pull_chunks(
    exists: Callable[[str], Awaitable[bool]],
    get: Callable[[str], Awaitable[bytes]],
    session: int,
    seq: int,
    *,
    seconds: float,
    chunk_seconds: float,
    sleep: Callable[[float], Awaitable[object]] = asyncio.sleep,
    clock: Callable[[], float] = time.monotonic,
    poll_s: float = POLL_S,
    keep: int = KEEP_WINDOW,
    newest: Callable[[], Awaitable[int | None]] | None = None,
) -> PullResult:
    """Pull ``snd-`` chunks in order. ``next`` is declared lost only when a later chunk exists (silent spans make no
    chunks, so there is no per-chunk timeout); the whole pull ends at the bit-0 chunk or at ``seconds + chunk + 10 s``.
    On an ordinary miss only ``next + 1`` is asked (R2: one stat, as before). Once ``next`` has been missing for more than two chunk
    lengths with no progress, :func:`_find_ahead` finds the live window (at most once per two chunk lengths) and the pull jumps to its
    lowest chunk; the numbers skipped are lost. ``newest`` (optional) returns the newest chunk number written, from the helper's
    ``snd_seq_next``. ``exists`` and ``get`` raise :class:`SoundBusy` for a BUSY answer (the same chunk is asked again at the next
    poll; a BUSY is never booked as a loss). A :class:`SoundLinkError` before the
    first chunk propagates; after it, the pull keeps trying and the unreached chunks are a link gap."""
    out = PullResult()
    started = clock()
    deadline = started + seconds + chunk_seconds + END_SLACK_S
    limit = 2 * math.ceil(seconds / chunk_seconds) + keep + 2 if chunk_seconds > 0 else keep + 2  # no chunk number lies above this
    stall = 2 * chunk_seconds
    last_progress, last_deep = started, float("-inf")

    def expired() -> bool:
        return clock() >= deadline

    nxt, busy, link_err = 0, set(), False
    while True:
        progressed = False
        busy_before = out.busy_retries
        try:
            try:
                here = await exists(chunk_name(session, seq, nxt))
            except SoundBusy:  # BUSY is "not known yet", never "absent": ask again at the next poll (M2)
                busy.add(nxt)
                out.busy_retries += 1
                here = None
            if here:
                try:
                    data = await get(chunk_name(session, seq, nxt))
                except SoundBusy:
                    busy.add(nxt)
                    out.busy_retries += 1
                except FileNotFoundError:
                    pass  # gone between the stat and the read: the next poll sorts it out
                else:
                    try:
                        chunk = parse_chunk(data)
                        if chunk.n != nxt:
                            raise ChunkError("crc", "chunk number is not the one asked for")
                    except ChunkError as exc:
                        out.lost[nxt] = exc.cause
                    else:
                        out.chunks[nxt] = chunk
                        if chunk.last:
                            out.ended = "end"
                            return out
                    nxt += 1
                    progressed = True
            elif here is not None:
                found = await _first_present(exists, session, seq, (nxt + 1,), busy, out, expired)
                now = clock()
                if found is None and out.busy_retries == busy_before and now - last_progress > stall and now - last_deep >= stall:
                    last_deep = now
                    found = await _find_ahead(exists, newest, session, seq, nxt, keep, limit, busy, out, expired)
                if found is not None:
                    for missing in range(nxt, found):
                        out.lost[missing] = "busy" if missing in busy else "lost"
                    nxt = found
                    progressed = True
            link_err = False
        except SoundLinkError:
            if not out.chunks and not out.lost:
                raise
            link_err = True
        if progressed:
            last_progress = clock()
            continue
        if clock() >= deadline:
            out.ended = "deadline"
            out.tail_lost = "link" if link_err else ("busy" if out.busy_retries > busy_before else "lost")  # R8: a BUSY at the end is not a loss
            return out
        await sleep(poll_s)


# --------------------------------------------------------------------------- the stitch (3.2, "the timeline")


@dataclass
class Clip:
    rate: int
    channels: int
    frames: int
    samples: array  # int16, interleaved
    tap_gaps: list[dict] = field(default_factory=list)
    sd_drops: list[dict] = field(default_factory=list)
    link_gaps: list[dict] = field(default_factory=list)  # each with a ``cause``
    stopped: list[dict] = field(default_factory=list)
    suspended: list[dict] = field(default_factory=list)
    exited: list[dict] = field(default_factory=list)  # the app exited mid-capture: from its end chunk to the end of the clip
    bad_chunks: list[int] = field(default_factory=list)
    chunk_table: list[dict] = field(default_factory=list)


def stitch(
    chunks: dict[int, Chunk],
    lost: dict[int, str],
    *,
    rate: int,
    channels: int,
    seconds: float,
    start_tick: int,
    tail_lost: str | None = None,
) -> Clip:
    """Lay the chunks on a ``seconds`` x ``rate`` clip. Segments (runs with no flag bits 1-4 between them) lie back to
    back by sample count; only a segment's first chunk, or one after a lost number, is placed by ``first_tick``. Every
    span between is zeros, named by the flag of the chunk after it, or a link gap when a number is missing."""
    total = round(seconds * rate)
    clip = Clip(rate, channels, total, array("h", bytes(2 * total * channels)))

    def span(name: str, a: int, b: int, **extra: object) -> None:
        if b > a:
            getattr(clip, name).append({"start_ms": round(a * 1000 / rate, 1), "end_ms": round(b * 1000 / rate, 1), **extra})

    cursor, prev, ended, exit_at = 0, None, False, None
    for n in sorted(chunks):
        c = chunks[n]
        if c.rate != rate or c.channels != channels:
            raise ChunkError("format", f"chunk {n} changes the rate or channels mid-clip")
        gap_causes = [lost[m] for m in range((prev if prev is not None else -1) + 1, n) if m in lost]
        after_loss = n != (0 if prev is None else prev + 1)
        flagged = c.flags & _SEGMENT_FLAGS
        placed = prev is None or after_loss or bool(flagged)
        start = cursor
        if placed and c.frames:
            start = max(cursor, min(total, round((c.first_tick - start_tick) * rate / TICKS_PER_SECOND)))
        if start > cursor:
            if after_loss and c.flags & FLAG_SD and all(cause == "lost" for cause in gap_causes):
                # m3: the helper numbers a chunk the card refused and then says bit 4 on the next one; the missing number is the card's, not the link's
                span("sd_drops", cursor, start)
            elif after_loss:
                span("link_gaps", cursor, start, cause=gap_causes[0] if gap_causes else "lost")
            else:
                name = next((nm for bit, nm in _SPAN_BY_FLAG if c.flags & bit), "stopped")
                span(name, cursor, start)
        if c.frames:
            room = max(0, min(c.frames, total - start))
            clip.samples[start * channels : (start + room) * channels] = array("h", c.samples[: room * channels])
            cursor = start + c.frames
        clip.chunk_table.append({"n": n, "flags": c.flags, "frames": c.frames, "first_tick": c.first_tick,
                                 "gap_frames_before": c.gap_frames_before, "dry": c.dry, "dropped": c.dropped})
        prev = n
        if c.last:
            ended = True
            if c.flags & FLAG_EXIT:  # the helper's end chunk of an app that quit: the time is the chunk's tick, else the data's end
                exit_at = max(cursor, min(total, round((c.first_tick - start_tick) * rate / TICKS_PER_SECOND))) if c.first_tick else cursor
            break
    clip.bad_chunks = sorted(n for n, cause in lost.items() if cause == "crc")
    cursor = min(cursor, total)
    if exit_at is not None:
        span("stopped", cursor, min(exit_at, total))  # R3: silence before the exit chunk's tick (no chunk was open) is a stop, as it was before M3
        span("exited", min(exit_at, total), total)
    elif cursor < total:
        if ended or tail_lost is None:
            span("stopped", cursor, total)
        else:
            span("link_gaps", cursor, total, cause=tail_lost)
    return clip


# --------------------------------------------------------------------------- writing (4.1 step 6)


def _open_new(path: Path) -> int:
    """0600, new, and never through a symlink: the file must not exist."""
    return os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)


def write_clip(clip: Clip, wav_path: Path, json_path: Path) -> None:
    """``audio-<stamp>.wav`` (16-bit, the clip's rate and channels) and its ``.json`` sidecar. Numbers only."""
    samples = array("h", clip.samples)
    if sys.byteorder == "big":
        samples.byteswap()
    with os.fdopen(_open_new(Path(wav_path)), "wb") as fh, wave.open(fh, "wb") as w:
        w.setnchannels(clip.channels)
        w.setsampwidth(2)
        w.setframerate(clip.rate)
        w.writeframes(samples.tobytes())
    side = {"input": "link", "rate": clip.rate, "channels": clip.channels, "frames": clip.frames,
            "seconds": round(clip.frames / clip.rate, 3), "tap_gaps": clip.tap_gaps, "sd_drops": clip.sd_drops,
            "link_gaps": clip.link_gaps, "stopped": clip.stopped, "suspended": clip.suspended,
            "exited": clip.exited, "bad_chunks": clip.bad_chunks, "chunks": clip.chunk_table,
            "first_ticks": [row["first_tick"] for row in clip.chunk_table]}
    with os.fdopen(_open_new(Path(json_path)), "w") as fh:
        json.dump(side, fh, indent=1)
