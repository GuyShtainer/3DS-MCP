"""The probe's memory ABI (Phase 3 PLAN 4.1-4.5): header, counters, pub snapshot, log ring.

Pure functions over ``bytes``; standard library only; all integers little-endian. Section offsets and
sizes always come from the header, never from constants (4.1). Every decoder raises only
:class:`ProbeDecodeError`, whatever the input.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:  # typing only: request.py imports this module, so no runtime import here

    class _Answer(Protocol):
        """The two fields of a checked answer (``request.Response``) that the payload parsers read."""

        payload: bytes
        nonce: int

ABI_MAJOR = 1
ABI_MINOR = 2  # the newest minor this module knows; a larger minor is read for known fields only (4.1)

# Reason codes (PLAN 5, result reasons). Strings here; the main loop maps them into ``Reason``.
REASON_ABI = "PROBE_ABI"  # REFUSED: unknown major, bad magic, a header that disagrees with itself
REASON_BAD_ANSWER = "PROBE_BAD_ANSWER"  # FAILED: wrong magic, version, echo, size or CRC of an answer
REASON_TORN = "PROBE_TORN"  # FAILED: pub bracket or ring window unusable
REASON_BAD_REQUEST = "PROBE_BAD_REQUEST"  # not a plan reason: a request record failed to decode (fakes, tests)
REASON_HUSH_UNREADABLE = "PROBE_HUSH_UNREADABLE"  # UNKNOWN + latch: a hush answer exists but is unreadable (5)

HEADER_BYTES = 0x100
COUNTERS_BYTES = 0x800
PUB_BYTES = 0x920
PUB_HEADER_OFF = 0x10
RING_HEADER_BYTES = 16
MAX_LINE = 160  # log line cap (4.5)
MASK32 = 0xFFFFFFFF

MAGIC = b"MCPB"
STATE_BITS = {
    "ready": 0,
    "hushed": 1,
    "frame_capable": 2,
    "files_ok": 3,
    "init_error": 4,
    "busy": 5,
    "suspended": 6,
}


class ProbeDecodeError(Exception):
    """Bytes that are not a valid probe structure. ``reason`` is one of the REASON_* codes."""

    def __init__(self, reason: str, text: str, *, result_class: str = "FAILED") -> None:
        super().__init__(f"{reason}: {text}")
        self.reason = reason
        self.text = text
        self.result_class = result_class  # "REFUSED", "FAILED", or "UNKNOWN" (a latching class: hush only)


def _abi(text: str) -> ProbeDecodeError:
    return ProbeDecodeError(REASON_ABI, text, result_class="REFUSED")


def _bad(text: str) -> ProbeDecodeError:
    return ProbeDecodeError(REASON_BAD_ANSWER, text)


def _torn(text: str, *, files: bool = False) -> ProbeDecodeError:
    """TORN is a memory-source reason (5). Inside an answer FILE a retry would re-read the same bytes, so the
    same defect there is a BAD_ANSWER (``files=True``)."""
    return _bad(text) if files else ProbeDecodeError(REASON_TORN, text)


def _s32(x: int) -> int:
    return ((x + 0x80000000) & MASK32) - 0x80000000


_TEXT = bytes(b if 0x20 <= b < 0x7F else 0x3F for b in range(256))  # printable ASCII, anything else -> "?"


def _cstr(raw: bytes) -> str:
    """A NUL-terminated field as printable ASCII (so it always encodes back into the same field)."""
    return raw.split(b"\0", 1)[0].translate(_TEXT).decode("ascii")


def _put_cstr(buf: bytearray, off: int, size: int, text: str) -> None:
    raw = text.encode("ascii")
    if len(raw) > size:
        raise ValueError(f"string too long for a char[{size}] field")
    buf[off : off + len(raw)] = raw


# --------------------------------------------------------------------------- header (4.2)

# (name, offset) of every plain u32 of the header; the u16 pair at 0x04 and the strings are separate.
_HEADER_U32 = (
    ("header_bytes", 0x08), ("total_bytes", 0x0C), ("boot_nonce", 0x10), ("state", 0x14),
    ("poll_ms", 0x18), ("uptime_ms", 0x1C), ("polls", 0x20), ("poll_errors", 0x24),
    ("poll_wall_ms_total", 0x28), ("poll_us_max", 0x2C), ("fs_calls", 0x30),
    ("req_session", 0x34), ("req_seq", 0x38), ("req_result", 0x3C),
    ("req_rejected", 0x40), ("req_expired", 0x44), ("req_superseded", 0x48), ("names_overflow", 0x4C),
    ("hush_until_ms", 0x50), ("hush_polls_at_start", 0x54), ("hush_polls_at_end", 0x58),
    ("hush_fs_calls_at_start", 0x5C), ("hush_fs_calls_at_end", 0x60), ("hush_count", 0x64),
    ("clock_epoch", 0x68), ("chunk_us_max", 0x6C), ("op_us_max", 0x70), ("frame_copy_us_max", 0x74),
    ("hush_started_ms", 0x78), ("foreign_files", 0x7C),
    ("counters_off", 0xC8), ("counters_bytes", 0xCC), ("pub_off", 0xD0), ("pub_bytes", 0xD4),
    ("log_off", 0xD8), ("log_bytes", 0xDC), ("frame_off", 0xE0), ("frame_bytes", 0xE4),
    ("pub_ms", 0xE8), ("answers_skipped", 0xEC),
)  # fmt: skip


@dataclass(frozen=True)
class Header:
    """The 0x100-byte mailbox header. Fields an older minor lacks would be ``None``; minor 0 has them all."""

    abi_major: int
    abi_minor: int
    header_bytes: int
    total_bytes: int
    boot_nonce: int
    state: int
    poll_ms: int
    uptime_ms: int
    polls: int
    poll_errors: int
    poll_wall_ms_total: int
    poll_us_max: int
    fs_calls: int
    req_session: int
    req_seq: int
    req_result: int
    req_rejected: int
    req_expired: int
    req_superseded: int
    names_overflow: int
    hush_until_ms: int
    hush_polls_at_start: int
    hush_polls_at_end: int
    hush_fs_calls_at_start: int
    hush_fs_calls_at_end: int
    hush_count: int
    clock_epoch: int
    chunk_us_max: int
    op_us_max: int
    frame_copy_us_max: int
    hush_started_ms: int
    foreign_files: int
    build_id: str
    proc8: str
    counters_off: int
    counters_bytes: int
    pub_off: int
    pub_bytes: int
    log_off: int
    log_bytes: int
    frame_off: int
    frame_bytes: int
    pub_ms: int
    # 0x0EC, ABI 1.0 (appended into reserved space before any release, so no minor bump and the golden header is
    # unchanged: the field is 0 there): answers the busy rule or an APT suspend cut short; each is retried at the next poll.
    answers_skipped: int = 0

    def has_state(self, name: str) -> bool:
        return bool(self.state >> STATE_BITS[name] & 1)

    @property
    def ready(self) -> bool:
        return self.has_state("ready")

    @property
    def hushed(self) -> bool:
        return self.has_state("hushed")

    @property
    def frame_capable(self) -> bool:
        return self.has_state("frame_capable")

    @property
    def files_ok(self) -> bool:
        return self.has_state("files_ok")

    @property
    def init_error(self) -> bool:
        return self.has_state("init_error")

    @property
    def busy(self) -> bool:
        return self.has_state("busy")

    @property
    def suspended(self) -> bool:
        return self.has_state("suspended")


def parse_header(data: bytes, *, expected_total: int | None = None) -> Header:
    """Decode the header at the start of ``data`` (which may be longer: a mailbox, a pub copy).

    Unknown ``abi_major`` (or a bad magic, or sections that do not fit ``total_bytes``) raises a REFUSED
    ``PROBE_ABI``. A minor newer than ours is read for the known fields only. ``expected_total`` is the
    ELF symbol size of ``mcpprobe_mailbox`` for the cross-check of 4.2.
    """
    data = bytes(data)
    if len(data) < HEADER_BYTES:
        raise _abi(f"header too short ({len(data)} bytes)")
    if data[0:4] != MAGIC:
        raise _abi("bad mailbox magic")
    major, minor = struct.unpack_from("<HH", data, 4)
    if major != ABI_MAJOR:
        raise _abi(f"unknown abi_major {major} (this server speaks {ABI_MAJOR})")
    vals = {name: struct.unpack_from("<I", data, off)[0] for name, off in _HEADER_U32}
    if vals["header_bytes"] < HEADER_BYTES:
        raise _abi(f"header_bytes {vals['header_bytes']:#x} below {HEADER_BYTES:#x}")
    if vals["boot_nonce"] == 0:
        raise _abi("boot_nonce is 0 (4.2: nonzero)")
    total = vals["total_bytes"]
    if expected_total is not None and total != expected_total:
        raise _abi(f"total_bytes {total} disagrees with the symbol size {expected_total}")
    minimum = {"counters": COUNTERS_BYTES, "pub": PUB_BYTES, "log": RING_HEADER_BYTES}
    for name, least in minimum.items():
        off, size = vals[f"{name}_off"], vals[f"{name}_bytes"]
        if size < least:
            raise _abi(f"{name} section too small ({size} bytes)")
        if off < vals["header_bytes"] or off + size > total:
            raise _abi(f"{name} section {off:#x}+{size:#x} outside the mailbox")
    off, size = vals["frame_off"], vals["frame_bytes"]
    if size and (off < vals["header_bytes"] or off + size > total):
        raise _abi(f"frame section {off:#x}+{size:#x} outside the mailbox")
    spans = [(0, vals["header_bytes"], "header")]
    for name in ("counters", "pub", "log", "frame"):
        if vals[f"{name}_bytes"]:
            spans.append((vals[f"{name}_off"], vals[f"{name}_off"] + vals[f"{name}_bytes"], name))
    spans.sort()
    for (_, end_a, name_a), (start_b, _, name_b) in zip(spans, spans[1:]):
        if end_a > start_b:
            raise _abi(f"{name_a} section overlaps the {name_b} section")
    return Header(
        abi_major=major,
        abi_minor=minor,
        build_id=_cstr(data[0x80:0xC0]),
        proc8=_cstr(data[0xC0:0xC8]),
        **vals,
    )


def encode_header(h: Header) -> bytes:
    """Inverse of :func:`parse_header` (reserved bytes zero); used by tests and the fake app."""
    buf = bytearray(HEADER_BYTES)
    buf[0:4] = MAGIC
    struct.pack_into("<HH", buf, 4, h.abi_major, h.abi_minor)
    for name, off in _HEADER_U32:
        struct.pack_into("<I", buf, off, getattr(h, name))
    _put_cstr(buf, 0x80, 64, h.build_id)
    _put_cstr(buf, 0xC0, 8, h.proc8)
    return bytes(buf)


# --------------------------------------------------------------------------- counters (4.3)


@dataclass(frozen=True)
class Span:
    name: str
    busy_ticks: int
    count: int
    max_us: int


@dataclass(frozen=True)
class Counters:
    n_counters: int
    n_spans: int
    frames: int
    frame_us_last: int
    frame_us_max: int
    max_epoch: int
    hist: tuple[int, ...]  # < 15 / < 17.5 / < 20 / < 25 / < 33.5 / < 50 / >= 50 ms
    counters: tuple[tuple[str, int], ...]
    spans: tuple[Span, ...]
    # ABI 1.1 (KIT-PLAN 2.K9a), in the old reserved space. ``None`` = absent: a minor-0 mailbox, or a group whose
    # ``v2_present`` bit is off. The names are the C struct's (K8 reads them).
    v2_present: int | None = None
    idle_ticks: tuple[int, ...] | None = None  # per core, 4
    idle_since_ticks: int | None = None
    idle_until_ticks: int | None = None  # ABI 1.2 (K9b): 0 while counting; the stop writes ticks since probe start (0x4F0)
    mem_free: tuple[int, ...] | None = None  # application, system, base
    linear_free: int | None = None
    vram_free: int | None = None
    heap_high_water: int | None = None
    ndsp_queued: int | None = None
    ndsp_late: int | None = None
    ndsp_dry: int | None = None
    ndsp_peak_last: int | None = None
    ndsp_peak_max: int | None = None
    gpu_us_last: int | None = None
    gpu_us_max: int | None = None
    gpu_hang_count: int | None = None
    gpu_hang_frame: int | None = None
    clock_mode: int | None = None
    l2_on: int | None = None
    core2_claimed: int | None = None
    step_seq: int | None = None
    step_name: str | None = None
    selftest: tuple[int, ...] | None = None  # 32 results: 0 none, 1 pass, 2 fail
    # ABI 1.2 (K9b, review B1): the override state the app publishes at every snapshot (group bit 7, present once cmds 6 to 9 ran)
    ovr_mask: int | None = None  # the overrides in force (bits as in cmd 6)
    ovr_state: int | None = None  # bit 0 script loaded, 1 playing, 2 finished, 3 recording, bits 4-5 the recording's done state, 6 a closed lid with sleep
    ovr_script_frames: int | None = None
    ovr_script_played: int | None = None
    ovr_rec_want: int | None = None
    ovr_rec_n: int | None = None
    # ABI 1.4 (mcp-336): the sound tap's counters (group bit 9). ``None`` when the group bit is clear or the minor is under 4.
    snd_state: int | None = None  # bit 0 compiled, 1 sound seen, 2 capture running
    snd_chunks_written: int | None = None
    snd_chunks_dropped: int | None = None
    snd_ring_overruns: int | None = None
    snd_stops: int | None = None
    snd_seq_next: int | None = None
    snd_frames: int | None = None


V2_IDLE, V2_MEMORY, V2_SOUND, V2_GPU, V2_CLOCK, V2_STEPS, V2_SELFTEST = (1 << i for i in range(7))
V2_OVERRIDE = 1 << 7  # ABI 1.2
V2_SNDTAP = 1 << 9  # ABI 1.4 (bit 8 is not ours here)
_V2_OFF = 0x440

# group -> (field names, struct format at an offset); one table drives decode and encode
_V2_FIELDS = (
    (V2_IDLE, (("idle_ticks", 0x448, "<4Q", True), ("idle_since_ticks", 0x468, "<Q", False),
                ("idle_until_ticks", 0x4F0, "<Q", False))),
    (V2_MEMORY, (("mem_free", 0x470, "<3I", True), ("linear_free", 0x47C, "<I", False),
                 ("heap_high_water", 0x480, "<I", False), ("vram_free", 0x49C, "<I", False))),
    (V2_SOUND, (("ndsp_queued", 0x484, "<I", False), ("ndsp_late", 0x488, "<I", False),
                ("ndsp_dry", 0x48C, "<I", False), ("ndsp_peak_last", 0x490, "<H", False),
                ("ndsp_peak_max", 0x492, "<H", False))),
    (V2_GPU, (("gpu_us_last", 0x494, "<I", False), ("gpu_us_max", 0x498, "<I", False),
              ("gpu_hang_count", 0x4A0, "<I", False), ("gpu_hang_frame", 0x4A4, "<I", False))),
    (V2_CLOCK, (("clock_mode", 0x4A8, "<B", False), ("l2_on", 0x4A9, "<B", False),
                ("core2_claimed", 0x4AA, "<B", False))),
    (V2_STEPS, (("step_seq", 0x4AC, "<I", False),)),
    (V2_SELFTEST, (("selftest", 0x4D0, "<32B", True),)),
    (V2_OVERRIDE, (("ovr_mask", 0x4F8, "<I", False), ("ovr_state", 0x4FC, "<I", False), ("ovr_script_frames", 0x500, "<I", False),
                   ("ovr_script_played", 0x504, "<I", False), ("ovr_rec_want", 0x508, "<I", False), ("ovr_rec_n", 0x50C, "<I", False))),
    (V2_SNDTAP, (("snd_state", 0x548, "<I", False), ("snd_chunks_written", 0x54C, "<I", False), ("snd_chunks_dropped", 0x550, "<I", False),
                 ("snd_ring_overruns", 0x554, "<I", False), ("snd_stops", 0x558, "<I", False), ("snd_seq_next", 0x55C, "<I", False),
                 ("snd_frames", 0x560, "<Q", False))),
)  # fmt: skip


_MINOR4_FIELDS = frozenset({"snd_state", "snd_chunks_written", "snd_chunks_dropped", "snd_ring_overruns", "snd_stops", "snd_seq_next", "snd_frames"})
_MINOR2_FIELDS = frozenset({"idle_until_ticks", "ovr_mask", "ovr_state", "ovr_script_frames", "ovr_script_played", "ovr_rec_want", "ovr_rec_n"})
MAX_COUNTERS = 32
MAX_SPANS = 8
_CTR_OFF = 0x40
_SPAN_OFF = 0x340


def parse_counters(data: bytes, minor: int = 0) -> Counters:
    """Decode the counters section. ``minor`` is the header's ABI minor: the v2 block (0x440) is read only from 1 up."""
    data = bytes(data)
    if len(data) < COUNTERS_BYTES:
        raise _bad(f"counters section too short ({len(data)} bytes)")
    n_counters, n_spans = struct.unpack_from("<II", data, 0)
    if n_counters > MAX_COUNTERS or n_spans > MAX_SPANS:
        raise _bad(f"counter or span count out of range ({n_counters}, {n_spans})")
    (frames,) = struct.unpack_from("<Q", data, 0x08)
    last, mx, epoch = struct.unpack_from("<III", data, 0x10)
    hist = struct.unpack_from("<7I", data, 0x1C)
    counters = []
    for i in range(n_counters):
        o = _CTR_OFF + 24 * i
        counters.append((_cstr(data[o : o + 16]), struct.unpack_from("<Q", data, o + 16)[0]))
    spans = []
    for i in range(n_spans):
        o = _SPAN_OFF + 32 * i
        busy, count, max_us = struct.unpack_from("<QII", data, o + 16)
        spans.append(Span(_cstr(data[o : o + 16]), busy, count, max_us))
    v2: dict[str, object] = {}
    if minor >= 1:
        (present,) = struct.unpack_from("<I", data, _V2_OFF)
        v2["v2_present"] = present
        for bit, fields in _V2_FIELDS:
            if not present & bit:
                continue
            for name, off, fmt, many in fields:
                if name in _MINOR2_FIELDS and minor < 2:
                    continue  # the bytes are reserved zero in a minor-1 mailbox: absent, not "0 = still counting"
                if name in _MINOR4_FIELDS and minor < 4:
                    continue  # a minor-3 mailbox: those bytes are reserved
                vals = struct.unpack_from(fmt, data, off)
                v2[name] = tuple(vals) if many else vals[0]
        if present & V2_STEPS:
            v2["step_name"] = _cstr(data[0x4B0:0x4D0])
    return Counters(n_counters, n_spans, frames, last, mx, epoch, hist, tuple(counters), tuple(spans), **v2)


def encode_counters(c: Counters) -> bytes:
    if len(c.counters) != c.n_counters or len(c.spans) != c.n_spans:
        raise ValueError("n_counters / n_spans disagree with the tuples")
    if c.n_counters > MAX_COUNTERS or c.n_spans > MAX_SPANS or len(c.hist) != 7:
        raise ValueError("too many counters, spans or histogram bins")
    buf = bytearray(COUNTERS_BYTES)
    struct.pack_into("<II", buf, 0, c.n_counters, c.n_spans)
    struct.pack_into("<Q", buf, 0x08, c.frames)
    struct.pack_into("<III", buf, 0x10, c.frame_us_last, c.frame_us_max, c.max_epoch)
    struct.pack_into("<7I", buf, 0x1C, *c.hist)
    for i, (name, value) in enumerate(c.counters):
        o = _CTR_OFF + 24 * i
        _put_cstr(buf, o, 16, name)
        struct.pack_into("<Q", buf, o + 16, value)
    for i, s in enumerate(c.spans):
        o = _SPAN_OFF + 32 * i
        _put_cstr(buf, o, 16, s.name)
        struct.pack_into("<QII", buf, o + 16, s.busy_ticks, s.count, s.max_us)
    if c.v2_present is not None:
        struct.pack_into("<I", buf, _V2_OFF, c.v2_present)
        for _bit, fields in _V2_FIELDS:
            for name, off, fmt, many in fields:
                v = getattr(c, name)
                if v is not None:
                    struct.pack_into(fmt, buf, off, *(v if many else (v,)))
        if c.step_name is not None:
            _put_cstr(buf, 0x4B0, 32, c.step_name)
    return bytes(buf)


# --------------------------------------------------------------------------- pub snapshot (4.4)


@dataclass(frozen=True)
class Pub:
    pub_done: int
    pub_uptime_ms: int
    pub_begin: int
    header: Header
    counters: Counters


def parse_pub(
    data: bytes, *, expected_total: int | None = None, nonce: int | None = None, files: bool = False
) -> Pub:
    """Decode a pub snapshot and check its bracket: ``pub_done == pub_begin`` or FAILED ``PROBE_TORN``.

    The caller (the memory source) retries once on TORN. The inner header's own ``header_bytes`` and
    ``counters_bytes`` place the trailing ``pub_begin`` word (0x910 at minor 0). A ``pub_done`` of 0 (the
    first copy has not finished) is TORN too, before the inner header is looked at. ``nonce`` (when given) must
    equal the copy's own ``boot_nonce``. ``files=True`` is for a pub inside an answer file, where a retry would
    re-read the same bytes: there every TORN is a BAD_ANSWER (and ``pub_done == 0`` is not judged).
    """
    data = bytes(data)
    if len(data) < PUB_HEADER_OFF + HEADER_BYTES:
        raise _bad(f"pub snapshot too short ({len(data)} bytes)")
    pub_done, uptime = struct.unpack_from("<II", data, 0)
    if pub_done == 0 and not files:
        raise _torn("pub not published yet (pub_done 0)")
    header = parse_header(data[PUB_HEADER_OFF:], expected_total=expected_total)
    if nonce is not None and header.boot_nonce != nonce:
        raise _bad(f"pub copy carries boot nonce {header.boot_nonce:#x}, its answer {nonce:#x}")
    ctr_off = PUB_HEADER_OFF + header.header_bytes
    begin_off = ctr_off + header.counters_bytes
    if len(data) < begin_off + 4 or len(data) < header.pub_bytes:
        raise _bad(f"pub snapshot too short ({len(data)} bytes)")
    (pub_begin,) = struct.unpack_from("<I", data, begin_off)
    if pub_done != pub_begin:
        raise _torn(f"pub bracket open (done {pub_done}, begin {pub_begin})", files=files)
    counters = parse_counters(data[ctr_off:begin_off], header.abi_minor)
    return Pub(pub_done, uptime, pub_begin, header, counters)


def encode_pub(
    header: bytes, counters: bytes, *, pub_done: int, pub_begin: int | None = None, pub_uptime_ms: int = 0
) -> bytes:
    """Build a pub snapshot from already-encoded header and counters (``pub_begin`` defaults to ``pub_done``)."""
    if len(header) != HEADER_BYTES or len(counters) != COUNTERS_BYTES:
        raise ValueError("header must be 0x100 bytes and counters 0x800")
    buf = bytearray(PUB_BYTES)
    struct.pack_into("<II", buf, 0, pub_done, pub_uptime_ms)
    buf[PUB_HEADER_OFF : PUB_HEADER_OFF + HEADER_BYTES] = header
    buf[0x110:0x910] = counters
    struct.pack_into("<I", buf, 0x910, pub_done if pub_begin is None else pub_begin)
    return bytes(buf)


# --------------------------------------------------------------------------- log ring (4.5, 3.5)

RING_MIN_BYTES = 4096  # 4.5: size is a power of two, 4-64 KiB
RING_MAX_BYTES = 65536


@dataclass(frozen=True)
class RingHeader:
    head: int
    size: int
    lines: int
    dropped: int


def _check_ring_size(size: int) -> None:
    if size & (size - 1) or not RING_MIN_BYTES <= size <= RING_MAX_BYTES:
        raise _bad(f"ring size {size} is not a power of two between {RING_MIN_BYTES} and {RING_MAX_BYTES}")


def parse_ring_header(data: bytes, *, log_bytes: int | None = None) -> RingHeader:
    """The 16-byte ring header at the start of the log section."""
    data = bytes(data)
    if len(data) < RING_HEADER_BYTES:
        raise _bad("ring header too short")
    head, size, lines, dropped = struct.unpack_from("<IIII", data, 0)
    _check_ring_size(size)
    if log_bytes is not None and RING_HEADER_BYTES + size > log_bytes:
        raise _bad(f"ring size {size} does not fit the {log_bytes}-byte log section")
    return RingHeader(head, size, lines, dropped)


def encode_ring_header(r: RingHeader) -> bytes:
    return struct.pack("<IIII", r.head, r.size, r.lines, r.dropped)


@dataclass(frozen=True)
class LogWindow:
    lines: tuple[str, ...]
    next_cursor: int  # logical position (mod 2**32) to pass as ``since`` next time
    # BYTES (not lines; do not add it to ``dropped``) between the cursor and the first kept byte: overwritten, in the
    # guard band, or a dropped partial line. 0 when the read had no cursor (``since=None``).
    lost_bytes: int
    dropped: int  # the ring's own counter of lines the writer dropped (TryLock failed), as of the second header
    total_lines: int  # the ring's own count of lines ever committed


_PRINTABLE = bytes((b if b == 0x0A or 0x20 <= b < 0x7F else 0x3F) for b in range(256))


def _finish(chunk: bytes, end: int, lost: int, dropped: int, total: int) -> LogWindow:
    """Sanitise ``chunk`` (the kept bytes, ending at logical position ``end``), split whole lines, hold a partial tail back."""
    chunk = chunk.translate(_PRINTABLE)
    last_nl = chunk.rfind(b"\n")
    tail = len(chunk) - (last_nl + 1) if chunk else 0
    body = chunk[: last_nl + 1]
    lines = tuple(body.decode("ascii").split("\n")[:-1]) if body else ()
    return LogWindow(lines, (end - tail) & MASK32, lost, dropped, total)


def _check_cursor(since: int | None) -> None:
    if since is not None and not 0 <= since <= MASK32:
        raise ValueError("since is a u32 logical position (or None)")


def ring_window(first: RingHeader, second: RingHeader, data: bytes, since: int | None = None) -> LogWindow:
    """Apply the ring rule (3.5): ``first`` = ring header read before the data, ``second`` = read after.

    Keeps only logical bytes ``[second.head - size + MAX_LINE, first.head)`` (a writer holding the lock may
    be writing up to one line past ``second.head``), starting no earlier than the cursor ``since``. If the
    window starts anywhere but the cursor, the partial first line is dropped. A trailing partial line (never
    expected: the writer commits whole lines) is left for the next read by holding ``next_cursor`` back.
    ``data`` is the whole ring data array (``size`` bytes), read between the two headers.

    ``since=None`` means "no cursor yet: the oldest safe byte" (the first read of a log); ``lost_bytes`` is then
    0 and, unless the ring is young enough never to have wrapped, the partial first line is dropped. A real cursor more than 2**31 bytes behind the head cannot be told from one ahead of it and raises TORN:
    the caller must drop its cursor on that TORN and read again with ``None``.
    """
    _check_cursor(since)
    size = first.size
    _check_ring_size(size)
    if second.size != size:
        raise _torn("ring size changed between reads")
    data = bytes(data)
    if len(data) != size:
        raise _bad(f"ring data is {len(data)} bytes, expected {size}")
    h1, h2 = first.head, second.head
    advance = _s32(h2 - h1)
    if advance < 0:
        raise _torn("ring head moved backwards")
    if since is None:
        # An unwrapped ring starts at logical 0, a line start. A head below ``size`` is only that if the ring
        # really is young: every line is at least one byte, so more lines than bytes means the u32 head wrapped.
        back = h1 if h1 < size and first.lines <= h1 else size
    else:
        back = _s32(h1 - since)
        if back < 0:
            raise _torn("log cursor is ahead of the ring head")
    safe = size - MAX_LINE
    n_safe = safe - advance  # bytes of [h2 - safe, h1)
    want = max(0, min(back, n_safe))
    lost = back - want
    start = (h1 - want) & MASK32
    mask = size - 1
    idx = start & mask
    chunk = data[idx : idx + want] if idx + want <= size else data[idx:] + data[: idx + want - size]
    if want and want != back:  # not starting at the cursor: the first line may be cut
        nl = chunk.find(b"\n")
        cut = want if nl < 0 else nl + 1
        chunk = chunk[cut:]
        lost += cut
    return _finish(chunk, h1, 0 if since is None else lost, second.dropped, second.lines)


@dataclass(frozen=True)
class StatePayload:
    """The ``state`` answer's payload (4.8): a pub, ``{from, to, lines, dropped}``, then the window's log bytes."""

    pub: Pub
    from_pos: int
    to_pos: int
    lines: int
    dropped: int
    log: bytes


def parse_hello_payload(rsp: _Answer, *, expected_total: int | None = None) -> Pub:
    """The ``hello`` answer's payload: exactly one pub, whose ``boot_nonce`` is the answer's own."""
    payload = bytes(rsp.payload)
    pub = parse_pub(payload, expected_total=expected_total, nonce=rsp.nonce, files=True)
    if len(payload) != pub.header.pub_bytes:
        raise _bad(f"hello payload is {len(payload)} bytes, its pub is {pub.header.pub_bytes}")
    return pub


def parse_state_payload(rsp: _Answer, *, expected_total: int | None = None) -> StatePayload:
    """The ``state`` answer's payload. ``(to - from) mod 2**32`` must equal the log byte count; the pub's
    ``boot_nonce`` must equal the answer's. Feed the result to :func:`state_window` for the cursor rule."""
    payload = bytes(rsp.payload)
    pub = parse_pub(payload, expected_total=expected_total, nonce=rsp.nonce, files=True)
    off = pub.header.pub_bytes
    if len(payload) < off + 16:
        raise _bad("state payload has no log window header")
    from_pos, to_pos, lines, dropped = struct.unpack_from("<IIII", payload, off)
    log = payload[off + 16 :]
    if (to_pos - from_pos) & MASK32 != len(log):
        raise _bad(f"state window {from_pos:#x}..{to_pos:#x} does not match its {len(log)} log bytes")
    return StatePayload(pub, from_pos, to_pos, lines, dropped, log)


def state_window(sp: StatePayload, since: int | None = None) -> LogWindow:
    """The cursor rule for the files source, with the same fields and semantics as :func:`ring_window`.

    The probe applied the ring rule to its own ring and sent ``[from, to)`` (it cannot know the server's cursor). Its
    ``from`` is 0 or the START of a line (ABI.md: the probe already dropped a partial first line), so this function never
    cuts the first line again. A cursor inside the window starts there (nothing lost); a cursor behind ``from`` counts
    ``from - since`` bytes as lost (the whole line the probe cut at the window start is among them); ``since=None`` starts at
    ``from`` with ``lost_bytes`` 0; a cursor ahead of ``to`` raises TORN as ``ring_window`` does. Position arithmetic is
    mod 2**32; a partial tail holds ``next_cursor`` back.
    """
    _check_cursor(since)
    n = len(sp.log)
    if (sp.to_pos - sp.from_pos) & MASK32 != n:
        raise _bad("state window disagrees with its log bytes")
    skip, lost = 0, 0
    if since is not None:
        d = _s32(since - sp.from_pos)
        if d >= 0:
            if d > n:
                raise _torn("log cursor is ahead of the ring head")
            skip = d
        else:
            lost = -d
    return _finish(sp.log[skip:], sp.to_pos, 0 if since is None else lost, sp.dropped, sp.lines)


def log_lines(log: bytes) -> tuple[str, ...]:
    """Complete lines of a ``state`` payload's log bytes (non-printable bytes become ``?``; a partial last line is dropped)."""
    text = bytes(log).translate(_PRINTABLE)
    end = text.rfind(b"\n") + 1
    return tuple(text[:end].decode("ascii").split("\n")[:-1]) if end else ()
