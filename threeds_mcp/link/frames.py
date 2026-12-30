"""The frame of PROTOCOL.md section 2 (frame version 3), the payload layouts this slice needs and the error names.

Pure functions over bytes: no socket, no clock. The console's twin is ``rosalina-mcp/src/core/proto.c``; the tests
check this file against byte vectors written by hand from PROTOCOL.md, not against the C.

A frame is a 16-byte header, the payload and (after auth, for every type except ``DATA``) an 8-byte tag. The tag
is the first 8 bytes of HMAC-SHA256(session key, dir || header || payload) where ``dir`` is one byte that is not
sent: 0x4D for a frame the Mac made, 0x43 for one the console made.
"""

from __future__ import annotations

import hashlib
import hmac
import struct
from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum

MAGIC = b"M3"
VERSION = 3
HEADER_LEN = 16
TAG_LEN = 8
KEY_LEN = 32
MAX_LEN_BULK = 65536  # DATA and FRAME
MAX_LEN_CMD = 4096  # every other type
DIR_MAC = 0x4D
DIR_CONSOLE = 0x43

# Frame types (PROTOCOL.md section 4)
T_HELLO = 0x01
T_HELLO_R = 0x02
T_PAIR_BEGIN = 0x03
T_PAIR_R = 0x04
T_PAIR_FINISH = 0x05
T_PAIR_OK = 0x06
T_AUTH = 0x07
T_AUTH_R = 0x08
T_PING = 0x10
T_STATUS = 0x11
T_ARM = 0x12
T_DISARM = 0x13
T_QUIET = 0x14
T_KEEP_AWAKE = 0x15
T_OP_QUERY = 0x16
T_NET_RELEASE = 0x18
T_RADIO_OFF = 0x1D  # WIRELESS-OFF.md 26.2: turn the Wi-Fi radio off for a time
T_REBOOT = 0x19
T_CLOCK_SET = 0x1F  # set the console's clock (PROTOCOL.md 4, capability bit 19)
T_GRANT_ADD = 0x1A
T_GRANT_REVOKE = 0x1B
T_GRANT_LIST = 0x1C
T_SHOT = 0x20
T_FS_LIST = 0x30
T_FS_STAT = 0x31
T_FS_READ = 0x32
T_FS_WRITE_BEGIN = 0x33
T_FS_WRITE_END = 0x34
T_FS_DELETE = 0x35
T_FS_MKDIR = 0x36
T_FS_RENAME = 0x37
T_FS_HASH = 0x38
T_FS_FREE = 0x39
T_TITLE_LIST = 0x40
T_INSTALL_BEGIN = 0x41
T_INSTALL_END = 0x42
T_TITLE_DELETE = 0x43
T_APP_LAUNCH = 0x44  # PROTOCOL.md v3.8: run a title in the foreground, optionally caught before its first instruction
T_APP_CLOSE = 0x45  # v3.8, reserved since v3.9: always refused (POLICY 0x4504) by a build without MCP_APP_CLOSE, close the app from HOME
T_STREAM_START = 0x28
T_STREAM_SET = 0x29
T_STREAM_STOP = 0x2A
T_FRAME = 0x2B
T_SELF_UPDATE = 0x50
T_SELF_REMOVE = 0x51
T_UPDATE_APPLY = 0x52  # AUTO-UPDATE-PLAN 4.10: apply the staged module as a trial: u32 sha4 + 8 key bytes
T_UPDATE_COMMIT = 0x53  # keep the module on trial: u32 sha4 of the running build
T_SELFTEST = 0x60  # debug builds and the fake console only
T_DATA = 0x70
T_END = 0x71
T_ABORT = 0x72
T_PROGRESS = 0x73
T_BYE = 0x7D
T_OK = 0x7E
T_ERR = 0x7F

ROLE_CONTROL = 1
ROLE_BULK = 2
ROLE_STREAM = 3

# SHOT request (cmd_shot.h): screens bit 0 top, bit 1 bottom, bit 2 right eye; frame flag bit 0 asks for a hashed END.
SCREEN_TOP = 1
SCREEN_BOTTOM = 2
SCREEN_RIGHT_EYE = 4
SHOT_FLAG_HASH = 0x0001
END_FLAG_HASH = 0x0001
END_FLAG_LATE_TORN = 0x0002  # PROTOCOL.md addition of M1s-3: a tear seen after the headers went out (split, strip)
IMAGE_HEADER_LEN = 21
IMAGE_FLAG_TORN = 0x01
IMAGE_FLAG_3D = 0x02
IMAGE_FLAG_HALF = 0x04
IMAGE_FLAG_STRIP = 0x08
IMAGE_FLAG_SPLIT = 0x10
TICKS_PER_SECOND = 268_111_856  # the ARM11 system tick (libctru SYSCLOCK_ARM11), the unit of the headers' tick field
STREAM_F_SAME = 0x0001  # FRAME flag bit 0: the picture is unchanged (12 bytes, no JPEG)
STREAM_F_STOPPED = 0x0002  # FRAME flag bit 1: the stream ended by itself (6 bytes: u16 code, u32 detail)
STREAM_RUNG_SHIFT = 4  # FRAME flag bits 4 to 7: the ladder rung in force
STREAM_PIN_MASK = 0x007E  # STREAM_START / STREAM_SET flag bits 1 to 6: rung n is never taken
STREAM_SAME_LEN = 12
STREAM_STOPPED_LEN = 6
FORMAT_JPEG = 16
FORMAT_LOSSLESS_BASE = 32  # SHOT format 2: the image header's format is 32 + the pixel format (PROTOCOL.md section 9)

# Pixel formats (PROTOCOL.md section 9)
FORMAT_BYTES = {0: 4, 1: 3, 2: 2, 3: 2, 4: 2}
STATUS_MIN_LEN = 72  # bytes 0 to 71: what every console sends (PROTOCOL.md 8.1)
STATUS_TABLE_LEN = 136  # the whole table: PROTOCOL.md 8.1 to byte 119, 120 to 129 the filler, 130 to 135 the radio off (WIRELESS-OFF.md 26.5)
STATUS_TRIAL_LEN = 154  # the table with the trial bytes 136 to 153 (AUTO-UPDATE-PLAN 4.10); read only with capability bit 16
STATUS_BASE_LEN = 120  # the table before the radio bytes; a build without the radio_off bit may send this
RADIO_END_MAX = 9  # byte 130: 0 none, 1 timer, 2 hand, 3 page, 4 not confirmed, 5 reboot, 6 hand-off, 7 held, 8 park, 9 note
STATUS_LEN = STATUS_MIN_LEN  # the length of the base part (``cmd.h`` CMD_STATUS_LEN)
DELETE_SETTINGS = ("off", "own", "any")  # byte 109: 0, 1, 2
LOW_MEMORY_TEXT = "low memory (an applet may be open)"
MEMORY_UNREAD = 0xFFFFFFFF  # STATUS bytes 34 to 45 before the module's first reading (PROTOCOL.md 8.1); an older module sends 0
_U8, _U16, _U32, _U64 = 0xFF, 0xFFFF, 0xFFFFFFFF, 2**64 - 1


def _in(*allowed: int):
    return lambda v: v in allowed


def _upto(limit: int):
    return lambda v: v <= limit


# (name, offset, struct code, "not read" value, is-allowed test), copied from PROTOCOL.md 8.1 (bytes 72 to 118).
# ``staged_sha4`` has no "not read" value (None here): it is checked against ``staged_update`` in ``decode_status``.
STATUS_FIELDS: tuple[tuple[str, int, str, int | None, Callable[[int], bool]], ...] = (
    ("battery_pct", 72, "B", _U8, _upto(100)),
    ("charging", 73, "B", _U8, _in(0, 1)),
    ("sd_free", 74, "Q", _U64, lambda v: True),
    ("quiet_ms_left", 82, "I", _U32, _upto(3_600_000)),
    ("keep_awake_ms_left", 86, "I", _U32, _upto(1_800_000)),
    ("release_ms_left", 90, "I", _U32, _upto(3_600_000)),
    ("running_title", 94, "Q", _U64, lambda v: True),
    ("cpu_mhz", 102, "H", _U16, _in(268, 804)),
    ("module_headroom", 104, "I", _U32, lambda v: False),  # PROTOCOL 8.1: always 0xFFFFFFFF; any other value is an anomaly
    ("permissions", 108, "B", _U8, lambda v: v & 0xFC == 0),
    ("delete_setting", 109, "B", _U8, _in(0, 1, 2)),
    ("input_arm", 110, "B", _U8, _in(0, 1, 2)),
    ("debugger_arm", 111, "B", _U8, _in(0, 1, 2)),
    ("granted_folders", 112, "B", _U8, _upto(16)),
    ("staged_update", 113, "B", _U8, _in(0, 1)),
    ("staged_sha4", 114, "4s", None, lambda v: True),
    ("stream", 118, "B", _U8, _in(0, 1)),
    ("enc_core", 119, "B", _U8, _in(1, 3)),  # M8b-2 fix: the core mcp_enc runs on (3, or 1 as the fallback)
)  # fmt: skip
# Bytes 130 to 135, read only when the console's ``radio_off`` capability bit is set (WIRELESS-OFF.md 26.5).
RADIO_FIELDS: tuple[tuple[str, int, str, int | None, Callable[[int], bool]], ...] = (
    ("radio_end", 130, "B", _U8, _upto(RADIO_END_MAX)),
    ("radio_count", 131, "B", None, lambda v: True),  # 255 is a real count; it is "not read" only when byte 130 is (see decode_status)
    ("radio_ms", 132, "I", _U32, lambda v: True),
)  # fmt: skip
# Bytes 136 to 152, read only when the console's ``trial_update`` bit (16) is set and the payload is 154 bytes (byte 153 is reserved).
TRIAL_STATE_MAX = 7
TRIAL_FIELDS: tuple[tuple[str, int, str, int | None, Callable[[int], bool]], ...] = (
    ("trial_state", 136, "B", _U8, _upto(TRIAL_STATE_MAX)),
    ("trial_result", 137, "B", None, _upto(TRIAL_STATE_MAX)),
    ("trial_boots", 138, "B", None, lambda v: True),  # saturates at 255: a real count
    ("stuck_reason", 139, "B", None, _upto(7)),
    ("trial_seconds_left", 140, "H", _U16, lambda v: True),
    ("old_build", 142, "H", None, lambda v: True),
    ("old_sha4", 144, "4s", None, lambda v: True),
    ("running_sha4", 148, "4s", bytes(4), lambda v: True),  # four zeros: the console's own hash failed
    ("trial_flags", 152, "B", None, lambda v: True),
)  # fmt: skip
STATUS_FIELD_ENDS = frozenset(off + struct.calcsize("<" + code) for _, off, code, _, _ in STATUS_FIELDS)


class ErrorCode(IntEnum):
    """The error codes of PROTOCOL.md section 5."""

    BAD_FRAME = 1
    BAD_AUTH = 2
    NOT_PAIRED = 3
    BUSY = 4
    POLICY = 5
    PERM_OFF = 6
    NOT_FOUND = 7
    EXISTS = 8
    TOO_BIG = 9
    LOW_MEMORY = 10
    SYSTEM_TITLE = 11
    RUNNING_TITLE = 12
    BAD_CIA = 13
    HASH_MISMATCH = 14
    IO = 15
    AM = 16
    INERT = 17
    UNSUPPORTED = 18
    TORN = 19
    JOURNAL = 20
    BAD_OP_ID = 21
    NOT_OWNED = 22
    NO_TITLE_DB = 23
    AM_BUSY = 24
    BAD_MODULE = 25
    PROTECTED = 26
    NOT_EMPTY = 27
    NO_SPACE = 28
    BAD_FB = 29
    NO_CATCH = 30  # APP_LAUNCH with catch did not catch the title (detail 1 no launch, 2 not caught, 3 other title, 4 debugger off)
    NS = 31  # the NS launch or close failed; detail = the NS result code
    TRIAL = 32  # a module trial refused the command; detail is a TRIAL_DETAILS key


TRIAL_DETAILS = {1: "trial_open", 2: "no_trial", 3: "trial_ended", 4: "duplicate", 5: "key_mismatch"}  # ERR TRIAL detail words


class TrialState(IntEnum):
    """STATUS byte 136 (AUTO-UPDATE-PLAN 4.10)."""

    NONE = 0
    APPLIED = 1
    PENDING = 2
    ROLLBACK_OWED = 3
    ROLLED_BACK = 4
    STUCK = 5
    ESCAPED = 6
    APPLYING = 7


class TrialResult(IntEnum):
    """STATUS byte 137: how the last trial ended."""

    NONE = 0
    COMMITTED = 1
    ROLLED_BACK_TIMER = 2
    ROLLED_BACK_BOOTS = 3
    ROLLED_BACK_PAGE = 4
    NOT_APPLIED = 5
    STALE_DROPPED = 6
    KEPT_BY_PAGE = 7


def error_name(code: int) -> str:
    """The protocol name of an error code, or ``UNKNOWN_<n>`` for a code this build does not know."""
    try:
        return ErrorCode(code).name
    except ValueError:
        return f"UNKNOWN_{code}"


class FrameError(ValueError):
    """A frame that breaks the rules of PROTOCOL.md section 2. The connection must be closed: nothing resynchronises."""


def max_len(frame_type: int) -> int:
    """The payload cap for a type: 65,536 for DATA and FRAME, 4,096 for every other type."""
    return MAX_LEN_BULK if frame_type in (T_DATA, T_FRAME) else MAX_LEN_CMD


def has_tag(frame_type: int, authed: bool) -> bool:
    """True when a frame of this type carries a tag in a session that is (``authed``) authenticated."""
    return authed and frame_type != T_DATA


@dataclass(frozen=True)
class Header:
    """The 16-byte frame header."""

    type: int
    seq: int
    length: int
    flags: int


@dataclass(frozen=True)
class Frame:
    """One whole, checked frame."""

    type: int
    seq: int
    flags: int
    payload: bytes


def frame_size(header: Header, authed: bool) -> int:
    """Bytes of the whole frame: header, payload and the tag when the type has one."""
    return HEADER_LEN + header.length + (TAG_LEN if has_tag(header.type, authed) else 0)


def encode_header(header: Header) -> bytes:
    """The 16 header bytes. Raises ``FrameError`` for a payload over the cap of its type."""
    if header.length > max_len(header.type):
        raise FrameError(f"payload of {header.length} bytes is over the cap of type {header.type:#x}")
    return MAGIC + struct.pack("<BBIIHH", VERSION, header.type, header.seq, header.length, header.flags, 0)


class FrameVersionError(FrameError):
    """A header with a protocol version other than ``VERSION``: the peer is an older or newer fork (or client)."""

    def __init__(self, version: int) -> None:
        super().__init__(f"protocol version {version}, expected {VERSION}")
        self.version = version


def decode_header(raw: bytes) -> Header:
    """Parse 16 header bytes: magic, version, reserved and the length cap are checked, as ``proto_header_decode`` does."""
    if len(raw) != HEADER_LEN:
        raise FrameError("a header is 16 bytes")
    if raw[:2] != MAGIC:
        raise FrameError("bad magic")
    version, frame_type, seq, length, flags, reserved = struct.unpack("<BBIIHH", raw[2:])
    if version != VERSION:
        raise FrameVersionError(version)
    if length > max_len(frame_type):
        raise FrameError(f"payload of {length} bytes is over the cap of type {frame_type:#x}")
    if reserved != 0:
        raise FrameError("reserved bytes are not 0")
    return Header(frame_type, seq, length, flags)


def compute_tag(key: bytes, direction: int, header_bytes: bytes, payload: bytes) -> bytes:
    """The 8-byte tag over ``direction || header || payload``."""
    if len(key) != KEY_LEN:
        raise FrameError("the session key is 32 bytes")
    if direction not in (DIR_MAC, DIR_CONSOLE):
        raise FrameError("direction must be 0x4D or 0x43")
    mac = hmac.new(key, bytes([direction]) + header_bytes + payload, hashlib.sha256)
    return mac.digest()[:TAG_LEN]


def encode_frame(
    frame_type: int,
    payload: bytes = b"",
    *,
    seq: int,
    flags: int = 0,
    key: bytes | None = None,
    direction: int = DIR_MAC,
) -> bytes:
    """Build one frame. ``key`` is the session key once auth has finished (every type but DATA is then tagged), else None.

    ``direction`` is the side that makes the frame: the Mac by default. The console's side is used by tests and by a
    scripted console. Raises ``FrameError`` for a payload over the cap or a ``seq`` that does not fit 32 bits.
    """
    if not 0 <= seq <= 0xFFFFFFFF:
        raise FrameError("seq does not fit 32 bits")
    head = encode_header(Header(frame_type, seq, len(payload), flags))
    body = head + payload
    if key is not None and has_tag(frame_type, True):
        body += compute_tag(key, direction, head, payload)
    return body


def decode_frame(raw: bytes, *, key: bytes | None, sender: int) -> Frame:
    """Parse and check one whole frame (``raw`` is exactly the frame): header fields, then the tag. The sequence number
    is the caller's check. ``sender`` is the side that made the frame (the other side's byte than the receiver's)."""
    if len(raw) < HEADER_LEN:
        raise FrameError("short frame")
    header = decode_header(raw[:HEADER_LEN])
    if len(raw) != frame_size(header, key is not None):
        raise FrameError("frame length does not match its header")
    payload = raw[HEADER_LEN : HEADER_LEN + header.length]
    if key is not None and has_tag(header.type, True):
        want = compute_tag(key, sender, raw[:HEADER_LEN], payload)
        if not hmac.compare_digest(want, raw[HEADER_LEN + header.length :]):
            raise FrameError("bad tag")
    return Frame(header.type, header.seq, header.flags, payload)


# ---------------------------------------------------------------- payloads
@dataclass(frozen=True)
class HelloR:
    """HELLO_R (PROTOCOL.md section 3.1)."""

    version: int
    build: int
    luma_major: int
    luma_minor: int
    luma_commit: bytes
    state_flags: int
    caps: int
    nonce: bytes

    @property
    def paired(self) -> bool:
        """State flag bit 0: the console holds a key."""
        return bool(self.state_flags & 0x0001)

    @property
    def inert(self) -> bool:
        """State flag bit 1: the fork does not match this Luma or this console."""
        return bool(self.state_flags & 0x0002)


def encode_hello(highest_version: int = VERSION) -> bytes:
    """The HELLO payload: the highest protocol version the Mac speaks."""
    return bytes([highest_version])


def decode_hello_r(payload: bytes) -> HelloR:
    """Parse a HELLO_R payload (31 bytes). Raises ``FrameError`` for any other length."""
    if len(payload) != 31:
        raise FrameError(f"HELLO_R is 31 bytes, got {len(payload)}")
    version, build, major, minor = struct.unpack_from("<BHBB", payload, 0)
    state_flags, caps = struct.unpack_from("<HI", payload, 9)
    return HelloR(version, build, major, minor, payload[5:9], state_flags, caps, payload[15:31])


def encode_hello_r(hello: HelloR) -> bytes:
    """The HELLO_R payload (for tests and a scripted console)."""
    return (
        struct.pack("<BHBB", hello.version, hello.build, hello.luma_major, hello.luma_minor)
        + hello.luma_commit
        + struct.pack("<HI", hello.state_flags, hello.caps)
        + hello.nonce
    )


def encode_err(code: int, detail: int = 0) -> bytes:
    """An ERR payload: ``u16`` code, ``u32`` detail."""
    return struct.pack("<HI", code, detail)


def decode_err(payload: bytes) -> tuple[int, int]:
    """Parse an ERR payload into ``(code, detail)``."""
    if len(payload) != 6:
        raise FrameError(f"ERR is 6 bytes, got {len(payload)}")
    code, detail = struct.unpack("<HI", payload)
    return code, detail


def encode_shot_request(screens: int, fmt: int = 0, quality: int = 0, scale: int = 1) -> bytes:
    """The SHOT payload: screens (1 top, 2 bottom, 3 both, +4 right eye), format, quality, scale."""
    return bytes([screens, fmt, quality, scale])


def encode_stream_request(screens: int, quality: int, scale: int, max_fps: int) -> bytes:
    """The STREAM_START / STREAM_SET payload: screens (1 top, 2 bottom, 3 both, +4 right eye), quality (0 low .. 3 best),
    scale (1 full, 2 half), max fps (0 = the console's default)."""
    return bytes([screens, quality, scale, max_fps])


@dataclass(frozen=True)
class ImageHeader:
    """One image header (PROTOCOL.md section 9), 21 bytes."""

    screen: int  # 0 top left, 1 bottom, 2 top right
    fmt: int
    pixels: int  # per stored line: 240
    lines: int  # stored lines: 400, 320 or 800
    stride: int  # bytes between stored lines
    flags: int
    length: int  # stride x lines
    tick: int

    @property
    def torn(self) -> bool:
        """Flag bit 0: the screen's registers changed while it was read."""
        return bool(self.flags & IMAGE_FLAG_TORN)


def encode_image_header(header: ImageHeader) -> bytes:
    """The 21 bytes of an image header."""
    return struct.pack(
        "<BBHHHBIQ", header.screen, header.fmt, header.pixels, header.lines, header.stride, header.flags,
        header.length, header.tick,
    )  # fmt: skip


def decode_image_header(raw: bytes) -> ImageHeader:
    """Parse 21 image-header bytes. Raises ``FrameError`` for another length."""
    if len(raw) != IMAGE_HEADER_LEN:
        raise FrameError("an image header is 21 bytes")
    return ImageHeader(*struct.unpack("<BBHHHBIQ", raw))


def decode_end(payload: bytes) -> tuple[int, bytes | None]:
    """Parse an END payload: the total byte count and the SHA-256 when the payload carries one (8 or 40 bytes)."""
    if len(payload) == 8:
        return struct.unpack("<Q", payload)[0], None
    if len(payload) == 8 + 32:
        return struct.unpack_from("<Q", payload)[0], payload[8:]
    raise FrameError(f"END is 8 or 40 bytes, got {len(payload)}")


# ---------------------------------------------------------------- the M1b-2 layouts (every byte layout of the
# state-changing commands lives here; ``cmd.h`` and ``cmd_sys.c`` are the source of truth, PROTOCOL.md is the summary)
OP_ID_LEN = 16
PROGRESS_LEN = 19  # u8 job kind, u64 done, u64 total, u16 seconds of the current SD or AM call
ARM_REPLY_LEN = 10  # input then debugger: u8 state, i32 code
REBOOT_FORCE = 0x01
REBOOT_OFF = 2  # REBOOT flags byte: off instead of restart
SELFTEST_FAKE_HASH = 0x10
SELFTEST_FAKE_STALL = 0x11
# Debug builds, the 5-byte form (u8 selector + u32 argument; PROTOCOL.md section 3, PLAN 12.1 S1-1 / S1-3)
SELFTEST_TIMING = 6  # the timing record and the ring, sent as DATA
SELFTEST_LEVERS = 7  # the send-lever mask (bit 0 s1 64 KB frames, 1 s2 no poll, 2 s3 TCP_NODELAY, 3 s4 SO_SNDBUF)
SELFTEST_SENDTEST = 8  # a send test of the argument's byte count (at most SENDTEST_MAX), on the bulk connection
SELFTEST_BURST = 9  # a burst; the argument is packed by ``pack_burst_arg`` (the core's packing: screen bits 0-1, half bit 2, frames bits 8-23)
SENDTEST_MAX = 8 * 1024 * 1024
LEVER_MASK_MAX = 0x0F
ARM_INPUT = 1
ARM_DEBUGGER = 2
PROGRESS_STALL_S = 120  # PROTOCOL.md 6.4: one SD or AM call longer than this and the Mac closes and settles


class OpState(IntEnum):
    """OP_QUERY answers (PROTOCOL.md 4.1)."""

    NOT_SEEN = 0
    STARTED = 1
    DONE_OK = 2
    DONE_ERROR = 3
    CANCELLED = 4
    UNKNOWN = 5
    PENDING = 6


def make_op_id(boot_count: int, journal_line: int, random8: bytes) -> bytes:
    """``u32`` boot count, ``u32`` journal line, 8 random bytes (PROTOCOL.md 4.1)."""
    if len(random8) != 8:
        raise FrameError("the random part of an op id is 8 bytes")
    return struct.pack("<II", boot_count, journal_line) + random8


def encode_op_query(op_id: bytes) -> bytes:
    """The OP_QUERY payload: the op id."""
    if len(op_id) != OP_ID_LEN:
        raise FrameError("an op id is 16 bytes")
    return op_id


def decode_op_reply(payload: bytes) -> tuple[OpState, int]:
    """Parse an OP_QUERY reply into ``(state, code)``: one state byte, plus a ``u16`` error code for state 3 only."""
    if not payload or payload[0] > OpState.PENDING:
        raise FrameError("OP_QUERY reply has no valid state byte")
    state = OpState(payload[0])
    if state == OpState.DONE_ERROR:
        if len(payload) != 3:
            raise FrameError("OP_QUERY state 3 carries a u16 error code")
        return state, struct.unpack_from("<H", payload, 1)[0]
    if len(payload) != 1:
        raise FrameError("OP_QUERY reply is one byte except for state 3")
    return state, 0


@dataclass(frozen=True)
class Progress:
    """One PROGRESS frame (19 bytes)."""

    kind: int
    done: int
    total: int
    call_seconds: int


def decode_progress(payload: bytes) -> Progress:
    """Parse a PROGRESS payload. Raises ``FrameError`` for another length."""
    if len(payload) != PROGRESS_LEN:
        raise FrameError(f"PROGRESS is {PROGRESS_LEN} bytes, got {len(payload)}")
    return Progress(*struct.unpack("<BQQH", payload))


def encode_reboot(op_id: bytes, force: bool = False) -> bytes:
    """REBOOT: op id, flags byte (bit 0 force)."""
    return encode_op_query(op_id) + bytes([REBOOT_FORCE if force else 0])


def encode_power_off(op_id: bytes) -> bytes:
    """REBOOT with flags 2: switch the console off (capability bit 21)."""
    return encode_op_query(op_id) + bytes([REBOOT_OFF])


CLOCK_MAX_MS = 3_155_760_000_000  # 100 years after 2000
CLOCK_REPLY_LEN = 24


def encode_clock_set(op_id: bytes, local_ms: int) -> bytes:
    """CLOCK_SET: op id, ``u64`` local time in ms since 2000-01-01 (what HOME is to show)."""
    if not 0 <= local_ms < CLOCK_MAX_MS:
        raise FrameError("the time is outside 2000 to 2099")
    return encode_op_query(op_id) + struct.pack("<Q", local_ms)


def decode_clock_reply(payload: bytes) -> tuple[int, int, int]:
    """CLOCK_SET OK reply: ``(time before, time read back, raw hardware clock or 0)``, ms since 2000."""
    if len(payload) != CLOCK_REPLY_LEN:
        raise FrameError(f"CLOCK_SET reply is {CLOCK_REPLY_LEN} bytes, got {len(payload)}")
    old_ms, new_ms, rtc_ms = struct.unpack("<QQQ", payload)
    return old_ms, new_ms, rtc_ms


def encode_arm(op_id: bytes, bits: int) -> bytes:
    """ARM and DISARM: op id, ``u8`` bits (1 input, 2 debugger)."""
    if not 1 <= bits <= 3:
        raise FrameError("arm bits are 1 (input), 2 (debugger) or 3")
    return encode_op_query(op_id) + bytes([bits])


def decode_arm_reply(payload: bytes) -> tuple[tuple[int, int], tuple[int, int]]:
    """ARM / DISARM reply: ``((input state, code), (debugger state, code))``. State 0 not asked, 1 started or stopped,
    2 already on or not ours, 3 failed."""
    if len(payload) != ARM_REPLY_LEN:
        raise FrameError(f"ARM reply is {ARM_REPLY_LEN} bytes, got {len(payload)}")
    a_state, a_code, b_state, b_code = struct.unpack("<BiBi", payload)
    return (a_state, a_code), (b_state, b_code)


RADIO_OFF_MIN_S = 10
RADIO_OFF_MAX_S = 1_209_600  # 14 days
RADIO_OFF_REPLY_LEN = 8
RADIO_STOP_STREAM, RADIO_STOP_INPUT, RADIO_STOP_DEBUGGER = 1, 2, 4  # reply byte 4: what the off stopped


def encode_radio_off(op_id: bytes, seconds: int) -> bytes:
    """RADIO_OFF: op id, ``u32`` seconds (10 to 1,209,600)."""
    if not RADIO_OFF_MIN_S <= seconds <= RADIO_OFF_MAX_S:
        raise FrameError("RADIO_OFF seconds are 10 to 1,209,600")
    return encode_op_query(op_id) + struct.pack("<I", seconds)


def decode_radio_off_reply(payload: bytes) -> tuple[int, int]:
    """RADIO_OFF OK reply: ``(seconds taken, stops)``; stops bit 0 stream, bit 1 input, bit 2 debugger, bits 3 to 7 zero,
    then 3 zero bytes (WIRELESS-OFF.md 26.2)."""
    if len(payload) != RADIO_OFF_REPLY_LEN:
        raise FrameError(f"RADIO_OFF reply is {RADIO_OFF_REPLY_LEN} bytes, got {len(payload)}")
    seconds, stops, pad = struct.unpack("<IB3s", payload)
    if stops & 0xF8 or any(pad):
        raise FrameError("RADIO_OFF reply has bits set that must be zero")
    return seconds, stops


def encode_net_release(op_id: bytes, minutes: int) -> bytes:
    """NET_RELEASE: op id, ``u16`` minutes (1 to 60)."""
    if not 1 <= minutes <= 60:
        raise FrameError("NET_RELEASE minutes are 1 to 60")
    return encode_op_query(op_id) + struct.pack("<H", minutes)


QUIET_MAX_MS = 3_600_000  # PROTOCOL.md: one hour; more is TOO_BIG
KEEP_AWAKE_MAX_MIN = 30


def encode_quiet(milliseconds: int) -> bytes:
    """QUIET: ``u32`` milliseconds (0 ends it, at most one hour). No op id: the command sets a timer and is repeatable."""
    if not 0 <= milliseconds <= QUIET_MAX_MS:
        raise FrameError("QUIET milliseconds are 0 to 3,600,000")
    return struct.pack("<I", milliseconds)


def encode_keep_awake(minutes: int) -> bytes:
    """KEEP_AWAKE: ``u16`` minutes (0 ends it, at most 30 per call). No op id: a renewal just moves the timer."""
    if not 0 <= minutes <= KEEP_AWAKE_MAX_MIN:
        raise FrameError("KEEP_AWAKE minutes are 0 to 30")
    return struct.pack("<H", minutes)


def encode_selftest(op_id: bytes, selector: int, seconds: int) -> bytes:
    """SELFTEST (fake console and debug builds): op id, selector, ``u32`` seconds."""
    return encode_op_query(op_id) + struct.pack("<BI", selector, seconds)


def encode_selftest_small(selector: int, argument: int) -> bytes:
    """SELFTEST, the 5-byte form (selectors 6 to 9): ``u8`` selector and ``u32`` argument. The console tells it from the
    21-byte host form by length (PROTOCOL.md section 3)."""
    if not 6 <= selector <= 9:
        raise FrameError("the 5-byte SELFTEST form takes selectors 6 to 9")
    if not 0 <= argument <= 0xFFFFFFFF:
        raise FrameError("the SELFTEST argument is a u32")
    return struct.pack("<BI", selector, argument)


def pack_burst_arg(screen: int, half: bool, count: int) -> int:
    """The argument of ``SELFTEST 9`` as the core packs it (``cmd.h``, ``cmd_sys.c``): screen in bits 0 to 1 (0 top, 1 bottom,
    2 right eye: the numbering of the image headers), half size in bit 2, frame count in bits 8 to 23, every other bit 0."""
    if screen not in (0, 1, 2) or not 1 <= count <= 0xFFFF:
        raise FrameError("a burst is of the top (0), bottom (1) or right-eye (2) screen and 1 to 65535 frames")
    return screen | (int(half) << 2) | (count << 8)


def memory_shown(value: int) -> int | str:
    """A free-memory figure of STATUS for a reader: ``unknown`` until the module has read it."""
    return "unknown" if value == MEMORY_UNREAD else value


@dataclass(frozen=True)
class Status:
    """The STATUS reply: 72 bytes or more, PROTOCOL.md 8.1."""

    build: int
    luma_major: int
    luma_minor: int
    uptime_s: int
    clock_s: int
    ticks: int
    state_flags: int
    boot_count: int
    journal_line: int
    free_system: int
    free_base: int
    free_application: int
    floor: int
    job: int  # 0 none
    job_done: int
    job_total: int
    call_seconds: int
    random_source: int
    last_error: int
    # Bytes 72 to 118 (PROTOCOL.md 8.1): None when not carried, not read, or out of range (see ``carried``/``unread``/``anomalies``).
    battery_pct: int | None = None
    charging: bool | None = None
    sd_free: int | None = None  # bytes
    quiet_ms_left: int | None = None
    keep_awake_ms_left: int | None = None
    release_ms_left: int | None = None
    running_title: int | None = None  # never shown to the AI (privacy; nit r4)
    cpu_mhz: int | None = None
    module_headroom: int | None = None
    permissions: int | None = None  # bit 0 allow_write, bit 1 allow_install
    delete_setting: str | None = None  # "off", "own", "any"
    input_arm: int | None = None  # 0 off, 1 by hand, 2 by the link
    debugger_arm: int | None = None
    granted_folders: int | None = None
    staged_update: bool | None = None
    staged_sha4: bytes | None = None
    stream: bool | None = None
    radio_end: int | None = None  # byte 130 how the last off ended (0 none this boot); only with the radio_off bit
    radio_count: int | None = None  # byte 131 offs confirmed this boot (wraps at 255)
    radio_ms: int | None = None  # bytes 132 to 135 ms the last off lasted; None when none
    enc_core: int | None = None  # 3, or 1 (the fallback); None while the encoder thread is not running
    # Bytes 136 to 152, only with capability bit 16 and 154 bytes (a ``TrialState`` / ``TrialResult`` value, or None when not read or out of range).
    trial_state: int | None = None  # byte 136; 0xFF is not read
    trial_result: int | None = None  # byte 137
    trial_boots: int | None = None  # byte 138 boots in the trial; 255 is a real count
    stuck_reason: int | None = None  # byte 139
    trial_seconds_left: int | None = None  # bytes 140 to 141; 0xFFFF is none
    old_build: int | None = None  # bytes 142 to 143, the build of the .bak
    old_sha4: bytes | None = None  # bytes 144 to 147
    running_sha4: bytes | None = None  # bytes 148 to 151; None when the console's own hash failed (four zeros)
    trial_flags: int | None = None  # byte 152: bit 0 auto_update, 1 L+Y this boot, 2 boot marker, 3 .bad present, 4 reboot owed
    carried: frozenset[str] = frozenset()  # fields the payload holds whole
    unread: frozenset[str] = frozenset()  # carried fields that hold their "not read" value
    anomalies: tuple[str, ...] = ()  # carried fields out of range (R-S4): decoded as not read, named here

    @property
    def low_memory(self) -> str | None:
        """PLAN 2.4: the words the AI sees while free SYSTEM (byte 34) is under the floor (byte 46), else None. Information,
        not a failure: it does not change any result kind. PROTOCOL 8 has no text field; both values are already carried."""
        return LOW_MEMORY_TEXT if self.free_system < self.floor else None


def decode_status(payload: bytes, radio: bool = False, trial: bool = False) -> Status:
    """Parse a STATUS payload: 72 bytes or more, PROTOCOL.md 8.1. Under 72 bytes, or a length that ends inside a field, is a
    ``FrameError``; bytes 120 to 129 are the filler and ignored; bytes 130 to 135 are read only with ``radio`` (the console's radio_off bit) and a 136-byte table; bytes 136 to 152 only with ``trial`` (capability bit 16) and a 154-byte table (a length of 137 to 153 is a ``FrameError`` with or without the bit). Bytes 0 to 71 are strict. For each field of bytes 72 to 119 that the payload
    holds whole: the "not read" value gives None (and the name goes in ``unread``); a value outside the field's range gives
    None and a name in ``anomalies`` (R-S4: one odd glue reading must not take the link down)."""
    n = len(payload)
    if n < STATUS_MIN_LEN:
        raise FrameError(f"STATUS is at least {STATUS_MIN_LEN} bytes, got {n}")
    if n < STATUS_BASE_LEN and n != STATUS_MIN_LEN and n not in STATUS_FIELD_ENDS:
        raise FrameError(f"STATUS of {n} bytes ends inside a field")
    if STATUS_BASE_LEN < n < STATUS_TABLE_LEN:
        raise FrameError(f"STATUS of {n} bytes: the table is {STATUS_BASE_LEN} or {STATUS_TABLE_LEN} bytes")
    if STATUS_TABLE_LEN < n < STATUS_TRIAL_LEN:
        raise FrameError(f"STATUS of {n} bytes: the table is {STATUS_TABLE_LEN} or {STATUS_TRIAL_LEN} bytes")
    build, major, minor = struct.unpack_from("<HBB", payload, 0)
    uptime, clock, ticks, flags, boot, line, fsys, fbase, fapp, floor = struct.unpack_from("<IIQHIIIIII", payload, 8)
    job, done, total, call = struct.unpack_from("<BQQH", payload, 50)
    source, last_error = struct.unpack_from("<BH", payload, 69)
    values: dict[str, object] = {}
    carried: set[str] = set()
    unread: set[str] = set()
    anomalies: list[str] = []
    read_radio = RADIO_FIELDS if radio and n >= STATUS_TABLE_LEN else ()
    read_trial = TRIAL_FIELDS if trial and n >= STATUS_TRIAL_LEN else ()
    for name, off, code, not_read, allowed in STATUS_FIELDS + read_radio + read_trial:
        if off + struct.calcsize("<" + code) > n:
            break
        (raw,) = struct.unpack_from("<" + code, payload, off)
        carried.add(name)
        if name == "staged_sha4":
            if payload[113] == 1:
                values[name] = raw
            elif any(raw):
                anomalies.append("staged_sha4_out_of_range")
            continue
        if raw == not_read:
            unread.add(name)
        elif not allowed(raw):
            anomalies.append(f"{name.removesuffix('_pct')}_out_of_range")
        elif name in ("charging", "staged_update", "stream"):
            values[name] = raw == 1
        elif name == "delete_setting":
            values[name] = DELETE_SETTINGS[raw]
        else:
            values[name] = raw
    if "radio_count" in carried and "radio_end" not in values:  # byte 131 is valid whenever byte 130 is, and only then (N3)
        values.pop("radio_count", None)
        unread.add("radio_count")
    return Status(build, major, minor, uptime, clock, ticks, flags, boot, line, fsys, fbase, fapp, floor, job, done,
                  total, call, source, last_error, **values, carried=frozenset(carried), unread=frozenset(unread),
                  anomalies=tuple(anomalies))  # fmt: skip


# ---------------------------------------------------------------- the file and grant commands (PROTOCOL.md 4, v3.5)
FLAG_RESUME = 0x0001  # FS_WRITE_BEGIN flag bit 0
FLAG_REVOKE_ALL = 0x0001  # GRANT_REVOKE flag bit 0: all folders, no path
FS_PATH_MAX = 255
SHA256_LEN = 32


def encode_path(path: str) -> bytes:
    """A string of PROTOCOL.md 1: ``u16`` length and printable ASCII, 1 to 255 bytes."""
    try:
        raw = path.encode("ascii")
    except UnicodeEncodeError as exc:
        raise FrameError("a path is 1 to 255 printable ASCII characters") from exc
    if not 1 <= len(raw) <= FS_PATH_MAX or any(b < 0x20 or b > 0x7E for b in raw):
        raise FrameError("a path is 1 to 255 printable ASCII characters")
    return struct.pack("<H", len(raw)) + raw


def _decode_path(payload: bytes, pos: int) -> tuple[str, int]:
    if pos + 2 > len(payload):
        raise FrameError("a string is cut short")
    (count,) = struct.unpack_from("<H", payload, pos)
    pos += 2
    if pos + count > len(payload):
        raise FrameError("a string is cut short")
    try:
        return payload[pos : pos + count].decode("ascii"), pos + count
    except UnicodeDecodeError as exc:
        raise FrameError("a string is not ASCII") from exc


def _op_id(op_id: bytes) -> bytes:
    if len(op_id) != OP_ID_LEN:
        raise FrameError("an op id is 16 bytes")
    return op_id


def encode_fs_list(path: str, start: int = 0) -> bytes:
    return encode_path(path) + struct.pack("<I", start)


def encode_fs_read(path: str, offset: int, length: int) -> bytes:
    return encode_path(path) + struct.pack("<QI", offset, length)


def encode_fs_one(op_id: bytes, path: str) -> bytes:
    """FS_DELETE, FS_MKDIR and GRANT_ADD: the op id and one path."""
    return _op_id(op_id) + encode_path(path)


def encode_fs_rename(op_id: bytes, source: str, target: str) -> bytes:
    return _op_id(op_id) + encode_path(source) + encode_path(target)


def encode_write_begin(op_id: bytes, path: str, size: int, sha256: bytes) -> bytes:
    if len(sha256) != SHA256_LEN or size < 0:
        raise FrameError("FS_WRITE_BEGIN needs a size and a 32-byte SHA-256")
    return _op_id(op_id) + encode_path(path) + struct.pack("<Q", size) + sha256


def encode_self_update(op_id: bytes, size: int, sha256: bytes, build_number: int = 0) -> bytes:
    """SELF_UPDATE (0x50): op id, u64 size, SHA-256 of the whole module file, u32 build number (shown on the console's page only;
    0 = unknown). No path: the console stages it by name."""
    if len(sha256) != SHA256_LEN or size < 0 or not 0 <= build_number < 2**32:
        raise FrameError("SELF_UPDATE needs a size, a 32-byte SHA-256 and a u32 build number")
    return _op_id(op_id) + struct.pack("<Q", size) + sha256 + struct.pack("<I", build_number)


def encode_update_apply(sha4: bytes, key8: bytes) -> bytes:
    """UPDATE_APPLY (0x52): the 4 raw bytes of the staged file's sha4, then the 8 key bytes (no op id, no byte swap): 12 bytes.
    A key of eight zero bytes is refused here: the console's own zero key is a refusal of its own."""
    if len(sha4) != 4 or len(key8) != 8 or not any(key8):
        raise FrameError("UPDATE_APPLY needs a 4-byte sha4 and an 8-byte key that is not all zero")
    return bytes(sha4) + bytes(key8)


def encode_update_commit(sha4: bytes) -> bytes:
    """UPDATE_COMMIT (0x53): the 4 raw bytes of the running build's sha4."""
    if len(sha4) != 4:
        raise FrameError("UPDATE_COMMIT needs a 4-byte sha4")
    return bytes(sha4)


def decode_write_begin_reply(payload: bytes) -> tuple[int, bytes]:
    """``(offset N, SHA-256 of the first N bytes of the part file)``."""
    if len(payload) != 8 + SHA256_LEN:
        raise FrameError(f"FS_WRITE_BEGIN reply is 40 bytes, got {len(payload)}")
    return struct.unpack_from("<Q", payload)[0], payload[8:]


def decode_hash_reply(payload: bytes) -> tuple[bytes, int]:
    """``(SHA-256, size)`` of FS_HASH."""
    if len(payload) != SHA256_LEN + 8:
        raise FrameError(f"FS_HASH reply is 40 bytes, got {len(payload)}")
    return payload[:SHA256_LEN], struct.unpack_from("<Q", payload, SHA256_LEN)[0]


def decode_free(payload: bytes) -> tuple[int, int]:
    if len(payload) != 16:
        raise FrameError(f"FS_FREE reply is 16 bytes, got {len(payload)}")
    return struct.unpack("<QQ", payload)


def decode_read_reply(payload: bytes) -> int:
    if len(payload) != 4:
        raise FrameError(f"FS_READ reply is 4 bytes, got {len(payload)}")
    return struct.unpack("<I", payload)[0]


@dataclass(frozen=True)
class FsEntry:
    name: str
    size: int
    is_dir: bool
    mtime: int


def _decode_entry(payload: bytes, pos: int) -> tuple[FsEntry, int]:
    name, pos = _decode_path(payload, pos)
    if pos + 17 > len(payload):
        raise FrameError("a directory entry is cut short")
    size, flag, mtime = struct.unpack_from("<QBQ", payload, pos)
    if flag > 1:
        raise FrameError("a directory entry has a folder flag over 1")
    return FsEntry(name, size, bool(flag), mtime), pos + 17


def decode_entries(payload: bytes) -> tuple[list[FsEntry], bool]:
    """FS_LIST reply: entries, then ``u8 more``."""
    entries: list[FsEntry] = []
    pos = 0
    while pos < len(payload) - 1:
        entry, pos = _decode_entry(payload, pos)
        entries.append(entry)
    if pos != len(payload) - 1 or payload[pos] > 1:
        raise FrameError("FS_LIST reply does not end in a 0 or 1 byte")
    return entries, bool(payload[pos])


def decode_entry(payload: bytes) -> FsEntry:
    """FS_STAT reply: one entry and nothing else."""
    entry, pos = _decode_entry(payload, 0)
    if pos != len(payload):
        raise FrameError("FS_STAT reply has bytes after its entry")
    return entry


def decode_grant_list(payload: bytes) -> list[str]:
    """GRANT_LIST reply: ``u8`` count, then that many paths."""
    if not payload:
        raise FrameError("GRANT_LIST reply is empty")
    folders: list[str] = []
    pos = 1
    for _ in range(payload[0]):
        folder, pos = _decode_path(payload, pos)
        folders.append(folder)
    if pos != len(payload):
        raise FrameError("GRANT_LIST reply has bytes after its paths")
    return folders


# ---- titles (PROTOCOL.md 4, 6.3; rosalina-mcp/src/core/cmd_title.h) -------------------------------------------------------
TITLE_ENTRY_LEN = 35
TITLE_PAGE_MAX = 28
TITLE_HEADER_MAX = 16384  # the console wants min(size, 16384) bytes of the CIA first (phase 1 of INSTALL_BEGIN)
TITLE_SCAN_MAX = 512  # mcp_am.c AM_SCAN_MAX: a card with more SD titles is listed up to here only, with `more` = 0 (re-check 2, N-G)
SD_APP_HIGH = 0x00040000


@dataclass(frozen=True)
class TitleEntry:
    """One TITLE_LIST entry. ``owned``: installed by this link and still the version and size it installed."""

    title_id: int
    version: int
    size: int
    product: str
    owned: bool


def encode_title_list(start: int = 0) -> bytes:
    """TITLE_LIST (control role, no op id): ``u32`` start."""
    return struct.pack("<I", start)


def decode_title_list(payload: bytes) -> tuple[list[TitleEntry], bool]:
    """TITLE_LIST reply: 35-byte entries then ``u8 more``. Raises ``FrameError`` for a length that is not that."""
    if len(payload) < 1 or (len(payload) - 1) % TITLE_ENTRY_LEN:
        raise FrameError("a TITLE_LIST reply is whole entries and one `more` byte")
    entries: list[TitleEntry] = []
    for pos in range(0, len(payload) - 1, TITLE_ENTRY_LEN):
        tid, version, size = struct.unpack_from("<QHQ", payload, pos)
        product = payload[pos + 18 : pos + 34].split(b"\0", 1)[0].decode("ascii", "replace")
        entries.append(TitleEntry(tid, version, size, product, bool(payload[pos + 34] & 1)))
    if len(entries) > TITLE_PAGE_MAX:
        raise FrameError("a TITLE_LIST page holds at most 28 entries")
    return entries, payload[-1] == 1


def encode_install_begin(op_id: bytes, size: int, sha256: bytes, title_id: int, replace: bool) -> bytes:
    """INSTALL_BEGIN (bulk): op id, ``u64`` CIA size, SHA-256 of the whole CIA, ``u64`` title id, ``u8`` replace."""
    if len(sha256) != 32:
        raise FrameError("a SHA-256 is 32 bytes")
    return _op_id(op_id) + struct.pack("<Q", size) + sha256 + struct.pack("<QB", title_id, 1 if replace else 0)


def decode_install_phase(payload: bytes) -> tuple[int, int]:
    """INSTALL_BEGIN reply: phase 1 is ``u8 1, u32 header_len``; phase 2 is ``u8 2``. Returns ``(phase, header_len)``."""
    if len(payload) == 5 and payload[0] == 1:
        return 1, struct.unpack_from("<I", payload, 1)[0]
    if len(payload) == 1 and payload[0] == 2:
        return 2, 0
    raise FrameError("an INSTALL_BEGIN reply is `1, u32 header_len` or `2`")


def encode_title_delete(op_id: bytes, title_id: int, also_ticket: bool) -> bytes:
    """TITLE_DELETE (bulk): op id, ``u64`` title id, ``u8`` also-ticket."""
    return _op_id(op_id) + struct.pack("<QB", title_id, 1 if also_ticket else 0)


# ---- APP_LAUNCH / APP_CLOSE (PROTOCOL.md v3.8, section 4 rows 0x44 and 0x45) ---------------------------------------------
APP_LAUNCH_LEN = 36
APP_CLOSE_LEN = 24
APP_LAUNCH_REPLY_LEN = 15
APP_CLOSE_REPLY_LEN = 10
APP_REFUSE_HOME = 0x4504  # v3.9: the POLICY detail of every APP_CLOSE of a build without MCP_APP_CLOSE: closes are refused, close the app from HOME
APP_MEDIA_SD = 1
APP_MODE_LAUNCH = 0  # launch through NS
APP_MODE_WAIT = 1  # wait for a launch by someone else
APP_MODE_FRONT = 2  # store HOME's note for the title and restart once (capability bit 18)
APP_FLAG_CATCH = 1
APP_WAIT_MIN_MS = 1000
APP_WAIT_MAX_MS = 30000
APP_TITLE_HIGH = 0x00040000  # an application: the high word of its title id (PLAN 5, "Application test")


def is_application_title(title_id: int) -> bool:
    """True when the title id's high word is 00040000 (an SD application), the only kind APP_LAUNCH accepts."""
    return 0 <= title_id < 2**64 and title_id >> 32 == APP_TITLE_HIGH


def encode_app_launch(op_id: bytes, title_id: int, *, mode: int, catch: bool, wait_ms: int, ns_flags: int = 0, media: int = APP_MEDIA_SD) -> bytes:
    """APP_LAUNCH (control, 36 bytes): op id, ``u64`` title id, ``u8`` media (1 = SD), ``u8`` mode (0 NS launch, 1 wait for a
    launch by someone else, 2 restart into the title: no catch, no NS flags), ``u8`` flags (bit 0 catch), ``u8`` 0, ``u32`` NS launch flags (mode 0 only), ``u16`` wait_ms, ``u16`` 0.
    A value the console would refuse as ``TOO_BIG`` or ``BAD_FRAME`` is a ``FrameError`` here, so nothing is sent."""
    if not is_application_title(title_id):
        raise FrameError("APP_LAUNCH takes the id of an SD application (high word 00040000)")
    if mode not in (APP_MODE_LAUNCH, APP_MODE_WAIT, APP_MODE_FRONT):
        raise FrameError("APP_LAUNCH mode is 0 (launch), 1 (wait for a launch) or 2 (restart into the title)")
    if mode == APP_MODE_FRONT and (catch or ns_flags != 0):
        raise FrameError("APP_LAUNCH mode 2 takes no catch and no NS launch flags")
    if not APP_WAIT_MIN_MS <= wait_ms <= APP_WAIT_MAX_MS:
        raise FrameError(f"APP_LAUNCH wait_ms is {APP_WAIT_MIN_MS} to {APP_WAIT_MAX_MS}")
    if not 0 <= ns_flags <= _U32:
        raise FrameError("APP_LAUNCH NS launch flags are a u32")
    if mode == APP_MODE_WAIT and ns_flags != 0:
        raise FrameError("APP_LAUNCH NS launch flags are for mode 0 only")
    if not 0 <= media <= _U8:
        raise FrameError("APP_LAUNCH media is a u8")
    flags = APP_FLAG_CATCH if catch else 0
    return _op_id(op_id) + struct.pack("<QBBBBIHH", title_id, media, mode, flags, 0, ns_flags, wait_ms, 0)


@dataclass(frozen=True)
class AppLaunchReply:
    """The OK of APP_LAUNCH: ``caught`` (the process stopped before its first instruction, held for a client), its process id,
    the PM launch flags read back, the NS result and the ms waited."""

    caught: bool
    pid: int
    pm_flags: int
    ns_result: int
    waited_ms: int


def decode_app_launch_reply(payload: bytes) -> AppLaunchReply:
    """APP_LAUNCH OK: 15 bytes, ``u8`` caught (0 or 1), ``u32`` pid, ``u32`` PM flags, ``u32`` NS result, ``u16`` waited ms."""
    if len(payload) != APP_LAUNCH_REPLY_LEN:
        raise FrameError("an APP_LAUNCH reply is 15 bytes")
    caught, pid, pm_flags, ns_result, waited = struct.unpack("<BIIIH", payload)
    if caught > 1:
        raise FrameError("an APP_LAUNCH reply's caught byte is 0 or 1")
    return AppLaunchReply(bool(caught), pid, pm_flags, ns_result, waited)


def encode_app_close(op_id: bytes, title_id: int) -> bytes:
    """APP_CLOSE (control, 24 bytes): op id, ``u64`` title id."""
    if not is_application_title(title_id):
        raise FrameError("APP_CLOSE takes the id of an SD application (high word 00040000)")
    return _op_id(op_id) + struct.pack("<Q", title_id)


@dataclass(frozen=True)
class AppCloseReply:
    """The OK of APP_CLOSE: ``ns_result`` is the APT OrderToCloseApplication result (the name is kept from before LF-7), ``pm_result`` is
    reserved and always 0 since LF-7 (no kill), and ``gone_ms`` the ms until the title was gone."""

    ns_result: int
    pm_result: int
    gone_ms: int


def decode_app_close_reply(payload: bytes) -> AppCloseReply:
    """APP_CLOSE OK: 10 bytes, ``u32`` NS result, ``u32`` PM result, ``u16`` ms until gone."""
    if len(payload) != APP_CLOSE_REPLY_LEN:
        raise FrameError("an APP_CLOSE reply is 10 bytes")
    return AppCloseReply(*struct.unpack("<IIH", payload))
