"""Decode the SELFTEST 6 timing record (core ``shot_timing.h``, ``st_serialize``): pure, little-endian, no I/O.

Layout: a 68-byte record, then ``u16 n`` and ``u16 0`` (byte 68 to 71), then ``n`` entries of 28 bytes from byte 72, oldest first.
Times are ARM11 system ticks (the core's own clock), not milliseconds."""

from __future__ import annotations

import struct
from dataclasses import dataclass

REC_LEN = 68
ENT_LEN = 28
RING_MAX = 64
VERSION = 1
TORN = 0x80000000
MODES = {0: "whole", 1: "split", 2: "strip", 255: "none"}
PHASES = ("arena", "copy", "convert", "encode", "hash", "send")

_HEAD = struct.Struct("<BBBBI6I6I2iI")
_RING = struct.Struct("<HH")
_ENT = struct.Struct("<7I")
assert _HEAD.size == REC_LEN and _ENT.size == ENT_LEN


class TimingError(ValueError):
    """The bytes are not a timing record this decoder knows."""


@dataclass(frozen=True)
class RingEntry:
    seq: int  # the frame number with bit 31 cleared
    torn: bool  # bit 31 of the wire seq: the capture was torn
    bytes: int
    capture: int
    convert: int
    encode: int
    hash: int
    send: int


@dataclass(frozen=True)
class TimingRecord:
    version: int
    mode: int  # 0 whole, 1 split, 2 strip, 255 no shot yet
    lever_mask: int
    screens: int
    total_ticks: int
    phase_ticks: dict[str, int]  # arena, copy, convert, encode, hash, send
    send_calls: int
    largest_call_bytes: int
    idle_passes: int  # passes that moved nothing
    slept_ms: int
    longest_send_ticks: int
    bytes_sent: int
    nodelay_code: int  # TCP_NODELAY setsockopt result (i32)
    sndbuf_code: int  # SO_SNDBUF setsockopt result (i32)
    held_at_take: int  # bytes held in all arenas right after the shot took its own
    ring: tuple[RingEntry, ...]

    @property
    def mode_name(self) -> str:
        return MODES.get(self.mode, f"unknown({self.mode})")


def decode(data: bytes) -> TimingRecord:
    """Decode a whole SELFTEST 6 body; raises ``TimingError`` on a short body, a wrong version or a ring that does not fit."""
    if len(data) < REC_LEN + _RING.size:
        raise TimingError(f"timing record is {len(data)} bytes; at least {REC_LEN + _RING.size} are needed")
    (version, mode, mask, screens, total, *rest) = _HEAD.unpack_from(data, 0)
    if version != VERSION:
        raise TimingError(f"timing record version {version}; this decoder knows {VERSION}")
    phases = rest[0:6]
    calls, largest, idle, slept, longest, sent = rest[6:12]
    nodelay, sndbuf, held = rest[12], rest[13], rest[14]
    count, _zero = _RING.unpack_from(data, REC_LEN)
    if count > RING_MAX:
        raise TimingError(f"timing ring count {count} is above {RING_MAX}")
    need = REC_LEN + _RING.size + count * ENT_LEN
    if len(data) < need:
        raise TimingError(f"timing record is {len(data)} bytes; {count} ring entries need {need}")
    ring = []
    for i in range(count):
        seq, size, capture, convert, encode, hsh, send = _ENT.unpack_from(data, REC_LEN + _RING.size + i * ENT_LEN)
        ring.append(RingEntry(seq & ~TORN & 0xFFFFFFFF, bool(seq & TORN), size, capture, convert, encode, hsh, send))
    return TimingRecord(version, mode, mask, screens, total, dict(zip(PHASES, phases, strict=True)), calls, largest, idle, slept,
                        longest, sent, nodelay, sndbuf, held, tuple(ring))
