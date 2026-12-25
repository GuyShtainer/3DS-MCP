"""Request records, marker names and response files (Phase 3 PLAN 4.7, 4.8, 3.2).

Pure encode/decode, standard library only (``zlib`` for CRC-32/IEEE).
"""

from __future__ import annotations

import re
import struct
import zlib
from dataclasses import dataclass

from .abi import REASON_BAD_ANSWER, REASON_BAD_REQUEST, REASON_HUSH_UNREADABLE, MASK32, ProbeDecodeError

REQUEST_BYTES = 64
RESPONSE_HEADER_BYTES = 32
VERSION = 1
REQ_MAGIC = b"MCPQ"
RSP_MAGIC = b"MCPR"

CMD_HELLO, CMD_STATE, CMD_FRAME, CMD_HUSH, CMD_RESET, CMD_IDLE = range(6)  # idle: ABI 1.1 only
CMD_OVERRIDE, CMD_OVERRIDE_CLEAR, CMD_SCRIPT, CMD_RECORD = range(6, 10)  # ABI 1.2 only (K9b)
CMD_DUMP_FRAMES, CMD_DUMP_TOUCHES, CMD_HASH_SCREENS = range(10, 13)  # ABI 1.3 only (K9c)
CMD_SOUND = 13  # ABI 1.4 only (mcp-336): the sound tap
CMD_SENSE = 14  # ABI 1.5 only: lid, sleep and headset as the app sees them
CMD_FEED = 15  # ABI 1.6: a file as the app's microphone; 1.7: as its camera too
CMD_NAMES = {0: "hello", 1: "state", 2: "frame", 3: "hush", 4: "reset", 5: "idle", 6: "override", 7: "override_clear",
             8: "script", 9: "record", 10: "dump_frames", 11: "dump_touches", 12: "hash_screens", 13: "sound", 14: "sense",
             15: "feed"}
MIN_MINOR = {CMD_IDLE: 1, CMD_OVERRIDE: 2, CMD_OVERRIDE_CLEAR: 2, CMD_SCRIPT: 2, CMD_RECORD: 2,
             CMD_DUMP_FRAMES: 3, CMD_DUMP_TOUCHES: 3, CMD_HASH_SCREENS: 3, CMD_SOUND: 4, CMD_SENSE: 5,
             CMD_FEED: 6}  # the ABI minor a command needs (a camera feed needs CAM_MIN_MINOR)
FIELD_OFF, FIELD_BYTES = 0x18, 28  # cmd 6's field block: bytes 0x18-0x33 (0x34-0x3B stay zero)
RING_MAX_LAST = 4096  # the wire's bound on ``arg`` of cmd 10 and 11
SCRIPT_MAX_FRAMES, RECORD_MAX_FRAMES = 36000, 36000  # the wire's bound on ``arg`` of cmd 8 and 9

RESULT_OK, RESULT_NO_FRAME, RESULT_NO_EYE, RESULT_TOO_BIG, RESULT_BAD_SCREEN, RESULT_HUSH_SET = range(6)
RESULT_NAMES = {0: "OK", 1: "NO_FRAME", 2: "NO_EYE", 3: "TOO_BIG", 4: "BAD_SCREEN", 5: "HUSH_SET"}

HUSH_MIN_S, HUSH_MAX_S = 1, 600
SOUND_MAX_S = 600
SOUND_MODES = {"mono": 0, "stereo": 1, "full": 2}


def pack_sound_arg(seconds: int, mode: str | int = "mono") -> int:
    """The ``arg`` of cmd 13 (plan 3.4): bits 0-15 the seconds (0 stops, else 1..600), bits 16-17 the mode."""
    code = SOUND_MODES.get(mode) if isinstance(mode, str) else mode
    if isinstance(code, bool) or code not in (0, 1, 2):
        raise ValueError("sound mode is mono, stereo or full")
    if isinstance(seconds, bool) or not isinstance(seconds, int) or not 0 <= seconds <= SOUND_MAX_S:
        raise ValueError("sound seconds is 0 (stop) or 1..600")
    return (code << 16) | seconds

# cmd 14's argument word, the same bits as core/mcpprobe_sense.h
SENSE_LID = {"closed": 1, "sleep": 2, "open": 3}  # bits 0-1 (0: leave)
SENSE_HEADSET = {"out": 1, "in": 2}  # bits 2-3 (0: leave)
SENSE_MAX_S, SENSE_DEFAULT_S = 120, 10  # bits 8-15: the seconds a closed lid lasts
SENSE_KEYS = ("lid", "lid_seconds", "headset")


def sense_arg_ok(arg: int) -> bool:
    """The app's accept rule for cmd 14: something to change, seconds only with a closed lid, no unknown bit."""
    lid, headset, seconds = arg & 3, (arg >> 2) & 3, (arg >> 8) & 0xFF
    if arg & ~0xFF0F or headset > 2 or not (lid or headset):
        return False
    return 1 <= seconds <= SENSE_MAX_S if lid in (1, 2) else seconds == 0


def pack_sense_arg(values: dict[str, object]) -> int:
    """The ``arg`` of cmd 14 from the keys of :data:`SENSE_KEYS`. Raises ``ValueError``."""
    lid, headset = 0, 0
    for name, table in (("lid", SENSE_LID), ("headset", SENSE_HEADSET)):
        if name in values:
            word = values[name]
            if not isinstance(word, str) or word not in table:
                raise ValueError(f"{name} is one of {', '.join(table)}")
            if name == "lid":
                lid = table[word]
            else:
                headset = table[word]
    closed = lid in (SENSE_LID["closed"], SENSE_LID["sleep"])
    if "lid_seconds" in values and not closed:
        raise ValueError('lid_seconds goes with lid "closed" or "sleep"')
    seconds = _int_in("lid_seconds", values.get("lid_seconds", SENSE_DEFAULT_S), 1, SENSE_MAX_S) if closed else 0
    if not (lid or headset):
        raise ValueError("name a lid or a headset state")
    return lid | (headset << 2) | (seconds << 8)


# The result codes a good answer may carry, per command (4.8). Anything else is a bad answer.
ALLOWED_RESULTS = {
    CMD_HELLO: frozenset({RESULT_OK}),
    CMD_STATE: frozenset({RESULT_OK}),
    CMD_FRAME: frozenset({RESULT_OK, RESULT_NO_FRAME, RESULT_NO_EYE, RESULT_TOO_BIG, RESULT_BAD_SCREEN}),
    CMD_HUSH: frozenset({RESULT_HUSH_SET}),
    CMD_RESET: frozenset({RESULT_OK}),
    CMD_IDLE: frozenset({RESULT_OK}),
    CMD_OVERRIDE: frozenset({RESULT_OK}),
    CMD_OVERRIDE_CLEAR: frozenset({RESULT_OK}),
    CMD_SCRIPT: frozenset({RESULT_OK}),
    CMD_RECORD: frozenset({RESULT_OK}),
    CMD_DUMP_FRAMES: frozenset({RESULT_OK}),
    CMD_DUMP_TOUCHES: frozenset({RESULT_OK}),
    CMD_HASH_SCREENS: frozenset({RESULT_OK}),
    CMD_SOUND: frozenset({RESULT_OK}),
    CMD_SENSE: frozenset({RESULT_OK}),
    CMD_FEED: frozenset({RESULT_OK}),
}


def crc32(data: bytes) -> int:
    return zlib.crc32(data) & MASK32


# --------------------------------------------------------------------------- request (4.7)


@dataclass(frozen=True)
class Request:
    cmd: int
    nonce: int
    session: int
    seq: int
    arg: int = 0
    screen: int = 0
    eye: int = 0
    fields: bytes = b""  # cmd 6 only: the 28-byte block at 0x18 (mask u32, then the values)


def validate_request(r: Request) -> None:
    """Raise ``ValueError`` for a request the protocol forbids (4.7). Used by :func:`encode_request`; a fake
    app may call it too. The decoder stays as loose as the app's accept list (``decode_request``)."""
    if r.cmd not in CMD_NAMES:
        raise ValueError(f"unknown cmd {r.cmd}")
    for name in ("nonce", "session", "seq", "arg"):
        if not 0 <= getattr(r, name) <= MASK32:
            raise ValueError(f"{name} out of u32 range")
    if r.session == 0 or r.seq == 0:
        raise ValueError("session and seq start at 1 (nonzero)")
    if (r.nonce == 0) != (r.cmd == CMD_HELLO):
        raise ValueError("nonce is 0 for hello and nonzero for every other command")
    if r.cmd == CMD_HUSH:
        if not HUSH_MIN_S <= r.arg <= HUSH_MAX_S:
            raise ValueError("hush seconds must be 1..600")
    elif r.cmd == CMD_IDLE:
        if r.arg not in (0, 1):
            raise ValueError("idle arg is 0 (stop) or 1 (start)")
    elif r.cmd in (CMD_SCRIPT, CMD_RECORD):
        if not 1 <= r.arg <= SCRIPT_MAX_FRAMES:
            raise ValueError(f"{CMD_NAMES[r.cmd]} frames must be 1..{SCRIPT_MAX_FRAMES}")
    elif r.cmd in (CMD_DUMP_FRAMES, CMD_DUMP_TOUCHES):
        if not 0 <= r.arg <= RING_MAX_LAST:
            raise ValueError(f"{CMD_NAMES[r.cmd]} count must be 0..{RING_MAX_LAST}")
    elif r.cmd == CMD_HASH_SCREENS:
        if r.arg not in (0, 1):
            raise ValueError("hash_screens arg is 0 (off) or 1 (on)")
    elif r.cmd == CMD_SOUND:
        if r.arg & 0xFFFC0000 or (r.arg >> 16) == 3 or (r.arg & 0xFFFF) > SOUND_MAX_S:
            raise ValueError("sound arg is seconds 0..600 in bits 0-15 and a mode 0..2 in bits 16-17")
    elif r.cmd == CMD_SENSE:
        if not sense_arg_ok(r.arg):
            raise ValueError("sense arg is a lid in bits 0-1, a headset in bits 2-3 and, for a closed lid, seconds 1..120 in bits 8-15")
    elif r.cmd == CMD_FEED:
        if r.arg >> FEED_KIND_SHIFT not in (FEED_MIC, FEED_CAM):
            raise ValueError("feed arg is a kind (1 microphone, 2 camera) in bits 30-31 and the file's bytes below")
    elif r.arg:
        raise ValueError("arg is 0 except for hush, idle, script, record, dump, hash_screens, sound, sense and feed")
    if r.cmd == CMD_OVERRIDE:
        if len(r.fields) != FIELD_BYTES:
            raise ValueError(f"override carries {FIELD_BYTES} field bytes")
    elif r.fields:
        raise ValueError("field bytes are for override only")
    if r.cmd != CMD_FRAME and (r.screen or r.eye):
        raise ValueError("screen and eye are for frame only")
    if not (0 <= r.screen <= 255 and 0 <= r.eye <= 255):
        raise ValueError("screen/eye out of u8 range")


def _pack_request(r: Request) -> bytes:
    buf = bytearray(REQUEST_BYTES)
    buf[0:4] = REQ_MAGIC
    struct.pack_into("<BBBB", buf, 4, VERSION, r.cmd, r.screen, r.eye)
    struct.pack_into("<IIII", buf, 8, r.nonce, r.session, r.seq, r.arg)
    buf[FIELD_OFF : FIELD_OFF + len(r.fields)] = r.fields
    struct.pack_into("<I", buf, 0x3C, crc32(bytes(buf[:0x3C])))
    return bytes(buf)


def encode_request(
    cmd: int, *, nonce: int, session: int, seq: int, arg: int = 0, screen: int = 0, eye: int = 0, fields: bytes = b""
) -> bytes:
    """The 64-byte request record. Raises ``ValueError`` for arguments the protocol forbids."""
    r = Request(cmd, nonce, session, seq, arg, screen, eye, bytes(fields))
    validate_request(r)
    return _pack_request(r)


def _bad_request(text: str) -> ProbeDecodeError:
    return ProbeDecodeError(REASON_BAD_REQUEST, text)


def decode_request(data: bytes) -> Request:
    """Strict decode, as the app checks (magic, version, cmd, zero padding, CRC, exactly 64 bytes)."""
    data = bytes(data)
    if len(data) != REQUEST_BYTES:
        raise _bad_request(f"request is {len(data)} bytes, expected {REQUEST_BYTES}")
    if data[0:4] != REQ_MAGIC:
        raise _bad_request("bad request magic")
    version, cmd, screen, eye = struct.unpack_from("<BBBB", data, 4)
    if version != VERSION:
        raise _bad_request(f"unknown request version {version}")
    if cmd not in CMD_NAMES:
        raise _bad_request(f"unknown cmd {cmd}")
    fields = b""
    if cmd == CMD_OVERRIDE:
        fields = data[FIELD_OFF : FIELD_OFF + FIELD_BYTES]
        if any(data[FIELD_OFF + FIELD_BYTES : 0x3C]):
            raise _bad_request("nonzero padding")
    elif any(data[0x18:0x3C]):
        raise _bad_request("nonzero padding")
    (crc,) = struct.unpack_from("<I", data, 0x3C)
    if crc != crc32(data[:0x3C]):
        raise _bad_request("request CRC mismatch")
    nonce, session, seq, arg = struct.unpack_from("<IIII", data, 8)
    return Request(cmd, nonce, session, seq, arg, screen, eye, fields)


def request_crc(data: bytes) -> int:
    """The CRC field (bytes 0x3C-0x3F) of a request record, as the marker name carries it."""
    if len(data) != REQUEST_BYTES:
        raise ValueError("a request record is 64 bytes")
    return struct.unpack_from("<I", data, 0x3C)[0]


# --------------------------------------------------------------------------- marker name (3.2, 4.7)

_MARKER_RE = re.compile(r"go-([0-9a-f]{8})-([0-9a-f]{8})-([0-9a-f]{8})-([0-9a-f]{8})")


@dataclass(frozen=True)
class Marker:
    session: int
    seq: int
    exp: int
    crc: int


def marker_name(request: bytes, exp: int) -> str:
    """``go-<session>-<seq>-<exp>-<crc>``, 8 lower-case hex each, no extension. ``exp`` is 0 for hello."""
    if not 0 <= exp <= MASK32:
        raise ValueError("exp out of u32 range")
    req = decode_request(request)
    if (req.cmd == CMD_HELLO) != (exp == 0):
        raise ValueError("exp is 0 for hello and nonzero for every other command")
    return f"go-{req.session:08x}-{req.seq:08x}-{exp:08x}-{request_crc(request):08x}"


def parse_marker_name(name: str) -> Marker:
    m = _MARKER_RE.fullmatch(name)
    if not m:
        raise _bad_request(f"not a marker name: {name!r}")
    return Marker(*(int(g, 16) for g in m.groups()))


def _check_u32_pair(session: int, seq: int) -> None:
    if not (0 <= session <= MASK32 and 0 <= seq <= MASK32):
        raise ValueError("session and seq are u32")


def request_name(session: int, seq: int) -> str:
    """``req-<s>-<q>.bin``."""
    _check_u32_pair(session, seq)
    return f"req-{session:08x}-{seq:08x}.bin"


def response_name(session: int, seq: int) -> str:
    """``rsp-<s>-<q>.bin``."""
    _check_u32_pair(session, seq)
    return f"rsp-{session:08x}-{seq:08x}.bin"


# --------------------------------------------------------------------------- response (4.8)


@dataclass(frozen=True)
class Response:
    cmd: int
    result: int
    nonce: int
    session: int
    seq: int
    app_ms: int
    payload: bytes

    @property
    def result_name(self) -> str:
        return RESULT_NAMES.get(self.result, f"RESULT_{self.result}")


def _bad_answer(text: str) -> ProbeDecodeError:
    return ProbeDecodeError(REASON_BAD_ANSWER, text)


def _hush_unreadable(text: str) -> ProbeDecodeError:
    """A hush answer exists but cannot be trusted: a hush may be set with an unknown end (5). UNKNOWN + latch."""
    return ProbeDecodeError(REASON_HUSH_UNREADABLE, text, result_class="UNKNOWN")


def encode_response(
    cmd: int, result: int, *, nonce: int, session: int, seq: int, payload: bytes = b"", app_ms: int = 0
) -> bytes:
    buf = bytearray(RESPONSE_HEADER_BYTES)
    buf[0:4] = RSP_MAGIC
    struct.pack_into("<BBH", buf, 4, VERSION, cmd, result)
    struct.pack_into("<IIIIII", buf, 8, nonce, session, seq, len(payload), crc32(payload), app_ms)
    return bytes(buf) + bytes(payload)


def decode_response(
    data: bytes, *, cmd: int, session: int, seq: int, nonce: int | None = None
) -> Response:
    """Check an answer file against the request it answers; any mismatch is FAILED ``PROBE_BAD_ANSWER``
    (for ``hush``: UNKNOWN ``PROBE_HUSH_UNREADABLE``, whatever the defect).

    Order: size, magic, version (an unknown response version is BAD_ANSWER, 4.1), echo of cmd / session /
    seq, the boot nonce (nonzero always; equal to ``nonce`` when given: pass ``None`` for ``hello``, which
    learns it), ``payload_bytes`` against the file size, the payload CRC, then the ``result`` code, which must
    be one this command may answer with (:data:`ALLOWED_RESULTS`).
    """
    if cmd not in ALLOWED_RESULTS:
        raise ValueError(f"unknown cmd {cmd}")
    fail = _hush_unreadable if cmd == CMD_HUSH else _bad_answer
    data = bytes(data)
    if len(data) < RESPONSE_HEADER_BYTES:
        raise fail(f"answer is {len(data)} bytes, shorter than its header")
    if data[0:4] != RSP_MAGIC:
        raise fail("bad answer magic")
    version, r_cmd, result = struct.unpack_from("<BBH", data, 4)
    if version != VERSION:
        raise fail(f"unknown answer version {version}")
    r_nonce, r_session, r_seq, size, crc, app_ms = struct.unpack_from("<IIIIII", data, 8)
    if r_cmd != cmd:
        raise fail(f"answer echoes cmd {r_cmd}, expected {cmd}")
    if r_session != session or r_seq != seq:
        raise fail("answer echoes another session or seq")
    if r_nonce == 0:
        raise fail("answer carries boot nonce 0")
    if nonce is not None and r_nonce != nonce:
        raise fail("answer carries another boot nonce")
    if size != len(data) - RESPONSE_HEADER_BYTES:
        raise fail(f"payload_bytes {size} disagrees with the file size")
    payload = data[RESPONSE_HEADER_BYTES:]
    if crc32(payload) != crc:
        if cmd in (CMD_DUMP_FRAMES, CMD_DUMP_TOUCHES):
            raise ProbeDecodeError("RING_HASH_MISMATCH", "the ring dump's CRC-32 does not match its bytes")
        raise fail("payload CRC mismatch")
    if result not in ALLOWED_RESULTS[cmd]:
        raise fail(f"result {RESULT_NAMES.get(result, result)} is not a {CMD_NAMES[cmd]} result")
    return Response(r_cmd, result, r_nonce, r_session, r_seq, app_ms, payload)


def check_response(data: bytes, request: bytes) -> Response:
    """:func:`decode_response` against an encoded request (the nonce is checked unless the request is a hello)."""
    req = decode_request(request)
    return decode_response(
        data,
        cmd=req.cmd,
        session=req.session,
        seq=req.seq,
        nonce=None if req.cmd == CMD_HELLO else req.nonce,
    )


# --------------------------------------------------------------------------- small payloads (4.8)


@dataclass(frozen=True)
class HushPayload:
    hush_until_ms: int
    clock_epoch: int


def parse_hush_payload(payload: bytes) -> HushPayload:
    if len(payload) != 8:
        raise _hush_unreadable(f"hush payload is {len(payload)} bytes, expected 8")
    return HushPayload(*struct.unpack("<II", payload))


def parse_reset_payload(payload: bytes) -> int:
    """``max_epoch`` after the reset."""
    if len(payload) != 4:
        raise _bad_answer(f"reset payload is {len(payload)} bytes, expected 4")
    return struct.unpack("<I", payload)[0]


@dataclass(frozen=True)
class IdlePayload:
    arg: int  # 1 started, 0 stopped (the request's own arg, echoed)
    idle_threads: int  # the idle threads the app has (0: "started, nothing to count")


def parse_idle_payload(payload: bytes) -> IdlePayload:
    """The 8-byte answer of cmd 5: ``{u32 arg; u32 idle_threads}``."""
    if len(payload) != 8:
        raise _bad_answer(f"idle payload is {len(payload)} bytes, expected 8")
    return IdlePayload(*struct.unpack("<II", payload))


# --------------------------------------------------------------------------- the override fields and answers (ABI 1.2)

OVERRIDE_KEYS = ("accel", "gyro", "slider", "volume", "language", "region", "time_offset_ms")
_MASK_BITS = {"accel": 1, "gyro": 2, "slider": 4, "volume": 8, "language": 0x10, "region": 0x20, "time_offset_ms": 0x40}
TIME_MAX_MS = 315_360_000_000  # +- 10 years
STATUS_NAMES = {0: "OK", 1: "UNSUPPORTED", 2: "RANGE", 3: "SIZE", 4: "MAGIC", 5: "CRC", 6: "READ", 7: "BUSY"}


def _int_in(name: str, value: object, lo: int, hi: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer")
    if not lo <= value <= hi:
        raise ValueError(f"{name} {value} is outside {lo}..{hi}")
    return value


def _triple(name: str, value: object) -> tuple[int, int, int]:
    if not isinstance(value, (list, tuple)) or len(value) != 3:
        raise ValueError(f"{name} must be three integers [x, y, z]")
    x, y, z = (_int_in(f"{name}[{i}]", v, -32768, 32767) for i, v in enumerate(value))
    return x, y, z


def encode_override_fields(values: dict[str, object]) -> bytes:
    """The 28-byte field block of cmd 6 from ``values`` (keys of :data:`OVERRIDE_KEYS`; at least one). Raises ``ValueError``
    for an unknown key, a value out of range or an empty dict: the tool turns that into REFUSED ``bad_argument``."""
    if not isinstance(values, dict) or not values:
        raise ValueError("values must be a non-empty object")
    unknown = sorted(set(values) - set(OVERRIDE_KEYS))
    if unknown:
        raise ValueError(f"unknown override {', '.join(map(str, unknown))}; the keys are {', '.join(OVERRIDE_KEYS)}")
    buf = bytearray(FIELD_BYTES)
    mask = 0
    for key, value in values.items():
        mask |= _MASK_BITS[key]
        if key == "accel":
            struct.pack_into("<3h", buf, 4, *_triple(key, value))
        elif key == "gyro":
            struct.pack_into("<3h", buf, 10, *_triple(key, value))
        elif key == "slider":
            buf[16] = _int_in(key, value, 0, 100)
        elif key == "volume":
            buf[17] = _int_in(key, value, 0, 63)
        elif key == "language":
            buf[18] = _int_in(key, value, 0, 11)
        elif key == "region":
            buf[19] = _int_in(key, value, 0, 6)
        else:
            struct.pack_into("<q", buf, 20, _int_in(key, value, -TIME_MAX_MS, TIME_MAX_MS))
    struct.pack_into("<I", buf, 0, mask)
    return bytes(buf)


def encode_override_values(values: dict[str, object]) -> tuple[bytes | None, int | None]:
    """``n3ds_probe_override``'s ``values`` as what goes on the wire: the field block of cmd 6 (:data:`OVERRIDE_KEYS`, None when
    none is named) and the argument of cmd 14 (:data:`SENSE_KEYS`, None likewise). Raises ``ValueError``."""
    if not isinstance(values, dict) or not values:
        raise ValueError("values must be a non-empty object")
    unknown = sorted(set(values) - set(OVERRIDE_KEYS) - set(SENSE_KEYS))
    if unknown:
        raise ValueError(f"unknown override {', '.join(map(str, unknown))}; the keys are {', '.join(OVERRIDE_KEYS + SENSE_KEYS)}")
    old = {k: v for k, v in values.items() if k in OVERRIDE_KEYS}
    new = {k: v for k, v in values.items() if k in SENSE_KEYS}
    return (encode_override_fields(old) if old else None), (pack_sense_arg(new) if new else None)


@dataclass(frozen=True)
class OverridePayload:
    status: int
    value: int  # cmd 6: the new mask; 7: the mask that was active; 14: the mask; 8: the frames; 9: the frames (the buffer's size when refused)

    @property
    def status_name(self) -> str:
        return STATUS_NAMES.get(self.status, f"STATUS_{self.status}")


def parse_override_payload(payload: bytes) -> OverridePayload:
    """The 8-byte answer of cmds 6 to 9 and 14: ``{u32 status; u32 value}``."""
    if len(payload) != 8:
        raise _bad_answer(f"override payload is {len(payload)} bytes, expected 8")
    return OverridePayload(*struct.unpack("<II", payload))


# --------------------------------------------------------------------------- the microphone feed's file (ABI 1.6)

FEED_KIND_SHIFT, FEED_MIC, FEED_CAM = 30, 1, 2  # cmd 15's argument
FEED_M_MIC = 0x400  # the bit a fed microphone adds to the override mask
FEED_MAGIC, FEED_VERSION, FEED_HEADER_BYTES = b"MCPF", 1, 32
MIC_RATE, MIC_MAX_S = 16364, 4
MIC_SAMPLES_MAX = MIC_RATE * MIC_MAX_S
MIC_FILE_MAX_BYTES = FEED_HEADER_BYTES + 2 * MIC_SAMPLES_MAX  # 130944
FEED_M_CAM = 0x800  # the bit a fed camera adds to the override mask
CAM_W, CAM_H = 400, 240  # the one frame a fed camera answers: the top screen's size, RGB565
CAM_BYTES = 2 * CAM_W * CAM_H
CAM_FILE_BYTES = FEED_HEADER_BYTES + CAM_BYTES  # 192032
CAM_MIN_MINOR = 7  # the ABI minor a camera feed needs


def build_cam_file(pixels: bytes) -> bytes:
    """The ``cam-`` file: the 32-byte header (the width and height where a ``mic-`` file has its rate) and 400x240 RGB565 pixels."""
    if len(pixels) != CAM_BYTES:
        raise ValueError(f"a camera frame is {CAM_BYTES} bytes, got {len(pixels)}")
    return struct.pack("<4sIIIII8x", FEED_MAGIC, FEED_VERSION, FEED_CAM, CAM_W | CAM_H << 16, len(pixels), crc32(pixels)) + pixels


def build_mic_file(rate: int, pcm: bytes) -> bytes:
    """The ``mic-`` file: the 32-byte header and signed 16-bit little-endian mono samples."""
    return struct.pack("<4sIIIII8x", FEED_MAGIC, FEED_VERSION, FEED_MIC, rate, len(pcm), crc32(pcm)) + pcm


# --------------------------------------------------------------------------- the script and record files (ABI 1.2)

SCRIPT_MAGIC, RECORD_MAGIC = b"MCPS", b"MCPT"
SCRIPT_HEADER_BYTES, SCRIPT_FRAME_BYTES = 16, 16
SCRIPT_MAX_BYTES = SCRIPT_HEADER_BYTES + SCRIPT_FRAME_BYTES * SCRIPT_MAX_FRAMES  # 576016
_FRAME = struct.Struct("<IHHhhI")  # held, touch x, touch y, circle x, circle y, reserved


SCRIPT_HEADER_V2_BYTES = 32  # ABI 1.3: + start_tick u64 at 16, flags u32 at 24 (bit 0 freezes the ring), reserved u32 at 28
SCRIPT_FLAG_FREEZE = 1


def encode_script(
    frames: list[tuple[int, int, int, int, int]], *, magic: bytes = SCRIPT_MAGIC, start_tick: int | None = None, freeze: bool = False,
) -> bytes:
    """A script file from ``(held, touch_x, touch_y, circle_x, circle_y)`` per frame (the format of ABI.md). With ``start_tick``
    or ``freeze`` it is a version-2 file (ABI 1.3: the tick the script starts on, and whether the ring freezes at its end)."""
    if not 1 <= len(frames) <= SCRIPT_MAX_FRAMES:
        raise ValueError(f"a script has 1..{SCRIPT_MAX_FRAMES} frames")
    body = b"".join(_FRAME.pack(h, tx, ty, cx, cy, 0) for h, tx, ty, cx, cy in frames)
    if start_tick is None and not freeze:
        return magic + struct.pack("<III", 1, len(frames), crc32(body)) + body
    if not 0 <= (start_tick or 0) < 1 << 64:
        raise ValueError("start_tick out of u64 range")
    return magic + struct.pack("<IIIQII", 2, len(frames), crc32(body), start_tick or 0, SCRIPT_FLAG_FREEZE if freeze else 0, 0) + body


def check_script(data: bytes, *, magic: bytes = SCRIPT_MAGIC) -> int:
    """The frame count of a good script file (version 1, or version 2 from ABI 1.3); ``ValueError`` (the words say why) for a
    short, long, wrong-magic, wrong-version, bad-flags or bad-CRC file. The same rules the app applies
    (``mcpprobe_ovr_script_check``), so a bad file never goes to the card. ``magic`` is ``MCPT`` for a recording
    (:func:`check_record`)."""
    data = bytes(data)
    if len(data) < SCRIPT_HEADER_BYTES:
        raise ValueError(f"the script file is {len(data)} bytes, shorter than its 16-byte header")
    if data[0:4] != magic:
        raise ValueError(f"the script file does not start with {magic.decode('ascii')}")
    version, frames, crc = struct.unpack_from("<III", data, 4)
    if version not in (1, 2):
        raise ValueError(f"script version {version}, expected 1 or 2")
    head = SCRIPT_HEADER_BYTES if version == 1 else SCRIPT_HEADER_V2_BYTES
    if not 1 <= frames <= SCRIPT_MAX_FRAMES:
        raise ValueError(f"the script has {frames} frames, the limit is 1..{SCRIPT_MAX_FRAMES}")
    if len(data) != head + SCRIPT_FRAME_BYTES * frames:
        raise ValueError(f"the script file is {len(data)} bytes, {head + SCRIPT_FRAME_BYTES * frames} for {frames} frames")
    if version == 2:
        flags, reserved = struct.unpack_from("<II", data, 24)
        if flags & ~SCRIPT_FLAG_FREEZE or reserved:
            raise ValueError("the script header has unknown flags or a nonzero reserved word")
    if crc32(data[head:]) != crc:
        raise ValueError("the script's CRC-32 does not match its frames")
    return frames


def check_record(data: bytes) -> int:
    """The frame count of a good recording (``rec-`` file: magic ``MCPT``, then the script format's version 1 header, frame count
    and CRC-32 of the frames); ``ValueError`` for anything else. A recording is never a version 2 file."""
    frames = check_script(data, magic=RECORD_MAGIC)
    if struct.unpack_from("<I", data, 4)[0] != 1:
        raise ValueError("a recording is a version 1 file")
    return frames


def script_name(session: int, seq: int) -> str:
    """``scr-<s>-<q>.bin``."""
    _check_u32_pair(session, seq)
    return f"scr-{session:08x}-{seq:08x}.bin"


def mic_name(session: int, seq: int) -> str:
    """The file a ``feed`` request names."""
    _check_u32_pair(session, seq)
    return f"mic-{session:08x}-{seq:08x}.bin"


def cam_name(session: int, seq: int) -> str:
    """``cam-<s>-<q>.bin``: the picture a camera ``feed`` request names."""
    _check_u32_pair(session, seq)
    return f"cam-{session:08x}-{seq:08x}.bin"


def record_name(session: int, seq: int) -> str:
    """``rec-<s>-<q>.bin``."""
    _check_u32_pair(session, seq)
    return f"rec-{session:08x}-{seq:08x}.bin"
