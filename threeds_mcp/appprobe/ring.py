"""The frame hash ring and the touch log dump (ABI 1.3, cmds 10 and 11): decode, the drop rule, the CRC check.

Pure Python, standard library only. The payload is a 64-byte dump header and ``count`` entries, oldest first
(layout in ``debugprobe/ABI.md``). The reader's drop rule: entry ``idx = h0 - count + i`` is dropped when its
``frame`` is 0xFFFFFFFF (it was being written) or when ``idx < h1 - cap`` (its slot was written again during the
copy). A dropped entry is counted, never guessed.
"""

from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass, field

from .abi import REASON_BAD_ANSWER, ProbeDecodeError

DUMP_HEADER_BYTES = 64
FRAME_ENTRY_BYTES, TOUCH_ENTRY_BYTES = 40, 12
KINDS = {"frames": (b"MCDF", FRAME_ENTRY_BYTES), "touches": (b"MCDT", TOUCH_ENTRY_BYTES)}
BUSY = 0xFFFFFFFF
UP = 0xFFFF  # a touch entry's raw point on the up edge; the mapped point when the app mapped nothing
_HEAD = struct.Struct("<4sIIIIIIIIIQIIQ")  # magic version entry_bytes count h0 h1 cap crc flags ticks_max ticks_sum frames hz first_tick
_FRAME = struct.Struct("<IIIHH6I")
_TOUCH = struct.Struct("<IHHHH")
FLAG_SLOTS_ON, FLAG_FROZEN, FLAG_NO_LINEAR = 1, 2, 4
SCREEN_SLOT_BITS = 0x30  # slot_mask bits 4 and 5: the entry hashed a screen (cmd 12 had the slots on for that frame)
TIMING_NOTE = "slots on: not timing evidence"


class RingMismatch(Exception):
    """The dump's CRC-32 does not match its entries (FAILED ``ring_hash_mismatch``)."""


@dataclass(frozen=True)
class FrameEntry:
    frame: int
    tick_delta: int
    script_frame: int  # 0xFFFFFFFF: none
    slot_mask: int
    gpu_mask: int
    hashes: tuple[int, ...]


@dataclass(frozen=True)
class TouchEntry:
    frame: int
    raw_x: int
    raw_y: int
    mapped_x: int
    mapped_y: int

    @property
    def up(self) -> bool:
        return self.raw_x == UP


@dataclass
class RingDump:
    kind: str
    count: int  # entries in the dump
    h0: int
    h1: int
    cap: int  # 0: no ring in this build
    hash_flags: int
    hash_ticks_max: int
    hash_ticks_sum: int
    hash_frames: int
    tick_hz: int
    script_first_tick: int
    entries: list = field(default_factory=list)  # the kept entries, oldest first
    dropped: int = 0

    @property
    def slots_on(self) -> bool:
        return bool(self.hash_flags & FLAG_SLOTS_ON)

    @property
    def screen_rows(self) -> bool:
        """Any kept frame entry hashed a screen: its own slot_mask says so, not the flag at read time."""
        return any(isinstance(e, FrameEntry) and row_has_screens(e) for e in self.entries)


def row_has_screens(entry: object) -> bool:
    return isinstance(entry, FrameEntry) and bool(entry.slot_mask & SCREEN_SLOT_BITS)


def _bad(text: str) -> ProbeDecodeError:
    return ProbeDecodeError(REASON_BAD_ANSWER, text)


def frame_dump_header(count: int, h0: int, h1: int, cap: int, body: bytes) -> bytes:
    """A frames-dump header (version 1) for ``body`` (``count`` entries, ``h0``/``h1`` as the dump header says them), CRC included.
    For a ring read out of guest memory that must go through :func:`parse_ring_dump` like a console's dump."""
    crc = zlib.crc32(body) & 0xFFFFFFFF
    return _HEAD.pack(KINDS["frames"][0], 1, FRAME_ENTRY_BYTES, count, h0, h1, cap, crc, 0, 0, 0, 0, 0, 0)


def parse_ring_dump(payload: bytes, kind: str) -> RingDump:
    """Decode a dump payload. ``ProbeDecodeError`` for a malformed one; :class:`RingMismatch` for a CRC that does not match."""
    magic, entry_bytes = KINDS[kind]
    if len(payload) < DUMP_HEADER_BYTES:
        raise _bad(f"the {kind} dump is {len(payload)} bytes, shorter than its 64-byte header")
    (m, version, ebytes, count, h0, h1, cap, crc, flags, t_max, t_sum, n_frames, hz, first) = _HEAD.unpack_from(payload, 0)
    if m != magic or version != 1 or ebytes != entry_bytes:
        raise _bad(f"the {kind} dump header is wrong (magic {m!r}, version {version}, entry size {ebytes})")
    body = payload[DUMP_HEADER_BYTES:]
    if len(body) != count * entry_bytes:
        raise _bad(f"the {kind} dump has {len(body)} entry bytes for {count} entries")
    if count > cap or (cap == 0 and count):
        raise _bad(f"the {kind} dump holds {count} entries in a ring of {cap}")
    if h0 < count or h1 < h0:
        raise _bad(f"the {kind} dump header is wrong (h0 {h0}, h1 {h1}, count {count})")
    if zlib.crc32(body) & 0xFFFFFFFF != crc:
        raise RingMismatch(f"the {kind} dump's CRC-32 does not match its {count} entries")
    dump = RingDump(kind, count, h0, h1, cap, flags, t_max, t_sum, n_frames, hz, first)
    floor = h1 - cap if h1 > cap else 0
    for i in range(count):
        idx = h0 - count + i
        raw = body[i * entry_bytes : (i + 1) * entry_bytes]
        if kind == "frames":
            f, delta, sf, sm, gm, *hs = _FRAME.unpack(raw)
            entry = FrameEntry(f, delta, sf, sm, gm, tuple(hs))
        else:
            f, rx, ry, mx, my = _TOUCH.unpack(raw)
            entry = TouchEntry(f, rx, ry, mx, my)
        if f == BUSY or idx < floor:
            dump.dropped += 1
        else:
            dump.entries.append(entry)
    return dump


def dump_bytes(count: int, kind: str) -> int:
    """The size of the answer file for ``count`` entries: the 32-byte response header, the dump header and the entries."""
    return 32 + DUMP_HEADER_BYTES + count * KINDS[kind][1]


def summarize(dump: RingDump) -> dict[str, object]:
    """The numbers a reply carries (see ``n3ds_probe_ring``)."""
    hz = dump.tick_hz or 1
    out: dict[str, object] = {
        "kind": dump.kind, "entries_read": len(dump.entries), "entries_dropped": dump.dropped, "ring_capacity": dump.cap,
        "entries_total": dump.h1, "screen_slots": "on" if dump.slots_on else "off",
        "frozen": bool(dump.hash_flags & FLAG_FROZEN), "screen_without_linear_buffer": bool(dump.hash_flags & FLAG_NO_LINEAR),
    }  # fmt: skip
    if dump.kind == "frames":
        slow = [e for e in dump.entries if e.tick_delta >= 1.5 * hz / 59.83 and e.tick_delta != 0]
        out["frames_of_two_or_more_periods"] = len(slow)
        out["slow_frames"] = [e.frame for e in slow[:20]]
        out["hash_us_max"] = round(dump.hash_ticks_max * 1e6 / hz, 1)
        out["hash_us_mean"] = round(dump.hash_ticks_sum * 1e6 / hz / dump.hash_frames, 1) if dump.hash_frames else 0.0
        out["hash_frames"] = dump.hash_frames
    else:
        pairs = [e for e in dump.entries if not e.up and e.mapped_x != UP and e.mapped_y != UP]
        far = max((((e.raw_x - e.mapped_x) ** 2 + (e.raw_y - e.mapped_y) ** 2) ** 0.5 for e in pairs), default=0.0)
        out["touches"] = len(dump.entries)
        out["mapped_entries"] = len(pairs)
        out["largest_mapped_distance"] = round(far, 2)
    if dump.screen_rows:
        out["timing_note"] = TIMING_NOTE
    return out
