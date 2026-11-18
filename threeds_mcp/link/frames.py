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
T_REBOOT = 0x19
T_SHOT = 0x20
T_FRAME = 0x2B
T_SELF_REMOVE = 0x51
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

# Pixel formats (PROTOCOL.md section 9)
FORMAT_BYTES = {0: 4, 1: 3, 2: 2, 3: 2, 4: 2}
STATUS_LEN = 72
STATUS_EXT_LEN = 82  # STATUS_LEN plus the proposed battery / charger / SD-free tail
# The 82-byte tail is only a Mac-side proposal: no contract (PROTOCOL.md 8, cmd.h) holds its offsets yet (review M9 S1). It
# stays off by default, so no merged build reads those bytes as a battery; only tests turn it on. Lane v33 owns the real table.
ACCEPT_PROPOSED_TAIL = False
CHARGER_UNREAD = 0xFF  # PROTOCOL.md 8: 0xFF when the service is not readable; 0 and 1 are the readings
SD_FREE_UNREAD = 0xFFFFFFFFFFFFFFFF  # all ones: the card's free space was not read


def status_lengths() -> tuple[int, ...]:
    """The STATUS payload lengths this build accepts: 72, and 82 only while ``ACCEPT_PROPOSED_TAIL`` is on."""
    return (STATUS_LEN, STATUS_EXT_LEN) if ACCEPT_PROPOSED_TAIL else (STATUS_LEN,)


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


def decode_header(raw: bytes) -> Header:
    """Parse 16 header bytes: magic, version, reserved and the length cap are checked, as ``proto_header_decode`` does."""
    if len(raw) != HEADER_LEN:
        raise FrameError("a header is 16 bytes")
    if raw[:2] != MAGIC:
        raise FrameError("bad magic")
    version, frame_type, seq, length, flags, reserved = struct.unpack("<BBIIHH", raw[2:])
    if version != VERSION:
        raise FrameError(f"protocol version {version}, expected {VERSION}")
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
SELFTEST_FAKE_HASH = 0x10
SELFTEST_FAKE_STALL = 0x11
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


@dataclass(frozen=True)
class Status:
    """The STATUS reply (72 bytes; the layout table is in ``cmd.h``)."""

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
    # Proposed M9 tail (bytes 72..81; NOT yet in PROTOCOL.md section 8 or cmd.h): None when the console sends 72 bytes.
    battery_pct: int | None = None  # 0xFF on the wire = the service is not readable
    charger: bool | None = None
    sd_free: int | None = None  # bytes
    has_tail: bool = False  # the payload carried the proposed tail (so a None above means 'not readable', not 'not reported')


def decode_status(payload: bytes) -> Status:
    """Parse a STATUS payload: 72 bytes (``cmd.h``). With ``ACCEPT_PROPOSED_TAIL`` on (tests only), 82 bytes are accepted too:
    battery percent ``u8`` (0xFF unreadable), charger ``u8`` (0xFF unreadable, 0 or 1; any other value is a protocol
    violation), SD free bytes ``u64`` (all ones unreadable). Raises ``FrameError`` for another length."""
    if len(payload) not in status_lengths():
        raise FrameError(f"STATUS is {STATUS_LEN} bytes, got {len(payload)}")
    build, major, minor = struct.unpack_from("<HBB", payload, 0)
    uptime, clock, ticks, flags, boot, line, fsys, fbase, fapp, floor = struct.unpack_from("<IIQHIIIIII", payload, 8)
    job, done, total, call = struct.unpack_from("<BQQH", payload, 50)
    source, last_error = struct.unpack_from("<BH", payload, 69)
    tail: dict[str, object] = {}
    if len(payload) == STATUS_EXT_LEN:
        battery, charger, sd_free = struct.unpack_from("<BBQ", payload, STATUS_LEN)
        if charger not in (0, 1, CHARGER_UNREAD):
            raise FrameError(f"STATUS charger byte is {charger:#x}: 0, 1 or 0xFF only")
        tail = {"battery_pct": None if battery == 0xFF else battery,
                "charger": None if charger == CHARGER_UNREAD else charger == 1,
                "sd_free": None if sd_free == SD_FREE_UNREAD else sd_free, "has_tail": True}  # fmt: skip
    return Status(build, major, minor, uptime, clock, ticks, flags, boot, line, fsys, fbase, fapp, floor, job, done,
                  total, call, source, last_error, **tail)  # fmt: skip
