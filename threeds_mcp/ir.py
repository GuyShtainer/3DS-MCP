"""The 20-byte Luma3DS InputRedirection packet builder.

Layout (little-endian u32 words, sent as one UDP datagram to port 4950 of the console):

====== ======== ==============================================================
bytes  word     content
====== ======== ==============================================================
0-3    pad      HID buttons, libctru KEY_* bits 0-11, ACTIVE LOW, neutral 0x0FFF
4-7    touch    neutral 0x02000000; touched = (1 << 24) | (y12 << 12) | x12
8-11   cpad     circle pad, (y12 << 12) | x12, neutral 0x007FF7FF
12-15  ir       neutral 0x80800081; (sy << 24) | (sx << 16) | (btn << 8) | 0x81,
                btn bit 1 = ZR, bit 2 = ZL
16-19  special  bit 0 = HOME; bits 1 and 2 are POWER and POWER-long (never built)
====== ======== ==============================================================

Sources (checked against the tagged source, not from memory):

* Luma3DS v13.4 ``sysmodules/rosalina/source/input_redirection.c``:
  lines 51-54 (the neutral words ``0x00000FFF, 0x02000000, 0x007FF7FF`` for the
  pad/touch/cpad and ``0x80800081`` for the ir word), 93-97 (UDP port 4950),
  117 (``char buf[20]``), 136-148 (``socRecvfrom`` of up to 20 bytes; fewer than
  12 bytes are dropped; ``memcpy(hidDataPhys, buf, 12)``; with 20 bytes,
  ``irData`` = bytes 12-15 and ``specialButtons`` = bytes 16-19), and 150-159
  (special bit 0 = HOME, bit 1 = POWER, bit 2 = POWER held long).
* The reference sender, TuxSH/InputRedirectionClient-Qt ``main.cpp`` at commit
  019cb9f127df (``sendFrame``, lines ~106-202; ``CPAD_BOUND`` 0x5d0 and
  ``CPP_BOUND`` 0x7f at lines 28-29): the pad word clears bit ``i`` for a pressed
  button, the circle pad is ``(y << 12) | x`` with ``0x800 + axis * 0x5d0``, the
  C-stick is rotated 45 degrees (``M_SQRT1_2 * (rx + ry)``, ``(ry - rx)``)
  with ``* 0x7f + 0x80``, the ir buttons ride in bits 9 and 10 of the ir word, and
  touch coordinates are scaled to 12 bits over 320 x 240.

Unverified until the hardware sitting: the sign of the circle-pad and C-stick Y axis
(this module treats +y as UP) and the exact ZL/ZR bit order, which follow the client.

There is NO way to express POWER: the special word is built from a single boolean
(HOME), so bits 1 and 2 are always zero.
"""

from __future__ import annotations

import math
import socket
import struct
import time
from collections.abc import Callable, Iterable
from typing import TypeVar

from threeds_mcp.buttons import CPAD_NAMES, CSTICK_NAMES, PAD_BITS, is_button

PACKET_SIZE = 20
IR_PORT = 4950

NEUTRAL_PAD = 0x00000FFF
NEUTRAL_TOUCH = 0x02000000
NEUTRAL_CPAD = 0x007FF7FF
NEUTRAL_IR = 0x80800081
NEUTRAL_SPECIAL = 0x00000000

CPAD_BOUND = 0x5D0
CSTICK_BOUND = 0x7F
TOUCH_WIDTH = 320
TOUCH_HEIGHT = 240

_IR_ZR_BIT = 1 << 1
_IR_ZL_BIT = 1 << 2
_SPECIAL_HOME = 1 << 0

T = TypeVar("T")
Axis = tuple[float, float]
TouchPoint = tuple[int, int]


def _clamp(value: int, low: int, high: int) -> int:
    return max(low, min(high, value))


def _add_axes(names: Iterable[str], table: dict[str, Axis]) -> Axis:
    """Sum the digital directions named in ``names`` (opposites cancel)."""
    x = y = 0.0
    for name in names:
        dx, dy = table[name]
        x += dx
        y += dy
    return x, y


def _check_axis(axis: Axis | None, label: str) -> Axis:
    if axis is None:
        return (0.0, 0.0)
    try:
        x, y = axis
        ok = -1.0 <= x <= 1.0 and -1.0 <= y <= 1.0  # False for NaN
        pair = (float(x), float(y))
    except (TypeError, ValueError, OverflowError):
        ok = False
    if not ok:
        raise ValueError(f"{label} must be two numbers within [-1, 1]")
    return pair


def _cpad_word(axis: Axis) -> int:
    x, y = axis
    if x == 0.0 and y == 0.0:
        return NEUTRAL_CPAD  # the client sends 0x7ff7ff, not 0x800800, at rest
    px = _clamp(int(x * CPAD_BOUND + 0x800), 0, 0xFFF)
    py = _clamp(int(y * CPAD_BOUND + 0x800), 0, 0xFFF)
    return (py << 12) | px


def _ir_word(axis: Axis, zl: bool, zr: bool) -> int:
    x, y = axis
    if x == 0.0 and y == 0.0 and not (zl or zr):
        return NEUTRAL_IR
    buttons = (_IR_ZR_BIT if zr else 0) | (_IR_ZL_BIT if zl else 0)
    # The C-stick is rotated 45 degrees in hardware ("Thanks, Nintendo" in the client).
    sx = _clamp(int(math.sqrt(0.5) * (x + y) * CSTICK_BOUND + 0x80), 0, 0xFF)
    sy = _clamp(int(math.sqrt(0.5) * (y - x) * CSTICK_BOUND + 0x80), 0, 0xFF)
    return (sy << 24) | (sx << 16) | (buttons << 8) | 0x81


def _touch_word(point: TouchPoint | None) -> int:
    if point is None:
        return NEUTRAL_TOUCH
    if not all(isinstance(v, int) and not isinstance(v, bool) for v in point):
        raise ValueError("touch coordinates must be whole pixels")
    px = _clamp(point[0], 0, TOUCH_WIDTH)
    py = _clamp(point[1], 0, TOUCH_HEIGHT)
    x12 = 0xFFF * px // TOUCH_WIDTH
    y12 = 0xFFF * py // TOUCH_HEIGHT
    return (1 << 24) | (y12 << 12) | x12


def pack_words(pad: int, touch: int, cpad: int, ir: int, special: int) -> bytes:
    """Pack five u32 words little-endian into the 20-byte datagram.

    Raises ValueError for any special bit but bit 0 (HOME): POWER cannot be built.
    """
    if special & ~_SPECIAL_HOME:
        raise ValueError("only the HOME bit may be set in the special word")
    return struct.pack("<5I", pad, touch, cpad, ir, special)


NEUTRAL_PACKET: bytes = pack_words(
    NEUTRAL_PAD, NEUTRAL_TOUCH, NEUTRAL_CPAD, NEUTRAL_IR, NEUTRAL_SPECIAL
)


def neutral_packet() -> bytes:
    """Return the full 20-byte neutral packet (nothing pressed, sticks centred)."""
    return NEUTRAL_PACKET


NEUTRAL_REPEATS = 3  # PLAN 4.3: neutral input before input stops (the stuck D-pad key of H1a)
NEUTRAL_GAP_S = 0.02
NEUTRAL_SETTLE_S = 0.05  # at least: the console's input thread polls every 10 ms


def send_neutral_sequence(
    send: Callable[[bytes], object],
    *,
    sleep: Callable[[float], None] = time.sleep,
    repeats: int = NEUTRAL_REPEATS,
    gap_s: float = NEUTRAL_GAP_S,
    settle_s: float = NEUTRAL_SETTLE_S,
) -> int:
    """The neutral step that comes before any input stop the Mac causes (``DISARM``, a guard exit, a sitting step where
    input is turned off by hand): ``repeats`` neutral packets ``gap_s`` apart, then ``settle_s`` of waiting so the
    console's input thread has taken the last one. Returns how many packets were sent. A send error does not stop the
    step (the next packet and the wait still happen) and is raised after it."""
    sent = 0
    error: OSError | None = None
    for attempt in range(repeats):
        try:
            send(NEUTRAL_PACKET)
            sent += 1
        except OSError as exc:
            error = error or exc
        if attempt + 1 < repeats:
            sleep(gap_s)
    sleep(settle_s)
    if error is not None:
        raise error
    return sent


def stop_input_after_neutral(
    send: Callable[[bytes], object], stop: Callable[[], T], *, sleep: Callable[[float], None] = time.sleep
) -> T:
    """Run the neutral step, then ``stop`` (the ``DISARM`` call, the "now turn input off" line). ``stop`` runs even when
    the neutral step raised (the error is then raised after it), so no input stop ever happens without the attempt and
    no failed attempt keeps the stop from happening."""
    try:
        send_neutral_sequence(send, sleep=sleep)
    finally:
        result = stop()
    return result


def send_neutral_udp(host: str, port: int, *, sleep: Callable[[float], None] = time.sleep) -> int:
    """``send_neutral_sequence`` straight over UDP to ``host:port``; return how many packets were sent."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:

        def send(packet: bytes) -> None:
            sock.sendto(packet, (host, port))

        return send_neutral_sequence(send, sleep=sleep)


def build_packet(
    buttons: Iterable[str] = (),
    touch: TouchPoint | None = None,
    cpad: Axis | None = None,
    cstick: Axis | None = None,
) -> bytes:
    """Build one 20-byte packet.

    ``buttons`` are canonical names (see ``buttons.BUTTONS``). ``touch`` is a pixel
    ``(x, y)`` on the 320x240 bottom screen and is required when ``TOUCH`` is named
    (and implies it when given). ``cpad`` and ``cstick`` are ``(x, y)`` in [-1, 1],
    +y up; the ``CP_*`` / ``CS_*`` names add full-deflection digital directions to them.
    Raises ``ValueError`` for an unknown name, ``TOUCH`` without coordinates, or an
    out-of-range axis. POWER cannot be requested: it is not a name and the special
    word only ever carries HOME.
    """
    names = list(buttons)
    for name in names:
        if not is_button(name):
            raise ValueError(f"unknown button {name!r}")
    if "TOUCH" in names and touch is None:
        raise ValueError("TOUCH needs touch coordinates")

    pad = NEUTRAL_PAD
    for name in names:
        if name in PAD_BITS:
            pad &= ~(1 << PAD_BITS[name])

    cp_dx, cp_dy = _check_axis(cpad, "cpad")
    add_x, add_y = _add_axes((n for n in names if n in CPAD_NAMES), CPAD_NAMES)
    cpad_axis = (_clamp_f(cp_dx + add_x), _clamp_f(cp_dy + add_y))

    cs_dx, cs_dy = _check_axis(cstick, "cstick")
    add_x, add_y = _add_axes((n for n in names if n in CSTICK_NAMES), CSTICK_NAMES)
    cstick_axis = (_clamp_f(cs_dx + add_x), _clamp_f(cs_dy + add_y))

    special = _SPECIAL_HOME if "HOME" in names else NEUTRAL_SPECIAL
    return pack_words(
        pad,
        _touch_word(touch),
        _cpad_word(cpad_axis),
        _ir_word(cstick_axis, "ZL" in names, "ZR" in names),
        special,
    )


def _clamp_f(value: float) -> float:
    return max(-1.0, min(1.0, value))
