"""Turn one 20-byte InputRedirection datagram, as threeds_mcp/ir.py builds it, into the inputs libazahar-py takes.

The bridge runs in libazahar-py's environment and imports nothing of ``threeds_mcp``, so the layout is read here a
second time; tests/emu/test_packets.py feeds it the product's own packets.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass

PACKET_SIZE = 20

_PAD_MASK = 0x0FFF  # libctru KEY_* bits 0-11, active low; libazahar's Buttons use the same bits
_IR_ZR = 1 << 9
_IR_ZL = 1 << 10
_KEY_ZL = 1 << 14
_KEY_ZR = 1 << 15
_TOUCHING = 1 << 24
_SPECIAL_HOME = 1 << 0  # the POWER bits (1 and 2) are never read

_CPAD_REST = 0x007FF7FF
_CPAD_CENTRE = 0x800
_CPAD_BOUND = 0x5D0
_CSTICK_CENTRE = 0x80
_CSTICK_BOUND = 0x7F
_AXIS_MAX = 32767  # libazahar's Circle and CStick range


@dataclass(frozen=True)
class Inputs:
    """What one packet holds: ``buttons`` a libctru KEY_* mask (never HOME), ``touch`` a bottom-screen pixel or None,
    ``circle`` and ``cstick`` ``(x, y)`` in -32767..32767 with +y up, ``home`` whether HOME is held."""

    buttons: int = 0
    touch: tuple[int, int] | None = None
    circle: tuple[int, int] = (0, 0)
    cstick: tuple[int, int] = (0, 0)
    home: bool = False


def _axis(value: float) -> int:
    return round(max(-1.0, min(1.0, value)) * _AXIS_MAX)


def _pixel(raw: int, size: int) -> int:
    # The sender rounds down (0xFFF * pixel // size), so rounding up gives the pixel back; ``size`` itself is off screen.
    return min(size - 1, -(-raw * size // 0xFFF))


def _circle(word: int) -> tuple[int, int]:
    if word == _CPAD_REST:
        return (0, 0)
    x, y = word & 0xFFF, (word >> 12) & 0xFFF
    return (_axis((x - _CPAD_CENTRE) / _CPAD_BOUND), _axis((y - _CPAD_CENTRE) / _CPAD_BOUND))


def _cstick(word: int) -> tuple[int, int]:
    # The two bytes carry the stick turned by 45 degrees; turn it back.
    a = (((word >> 16) & 0xFF) - _CSTICK_CENTRE) / _CSTICK_BOUND
    b = (((word >> 24) & 0xFF) - _CSTICK_CENTRE) / _CSTICK_BOUND
    return (_axis(math.sqrt(0.5) * (a - b)), _axis(math.sqrt(0.5) * (a + b)))


def decode(packet: bytes) -> Inputs:
    """Return the inputs of one packet; raise ValueError when it is not PACKET_SIZE bytes long."""
    if len(packet) != PACKET_SIZE:
        raise ValueError(f"an input packet is {PACKET_SIZE} bytes, not {len(packet)}")
    pad, touch, cpad, ir, special = struct.unpack("<5I", packet)
    buttons = ~pad & _PAD_MASK
    buttons |= (_KEY_ZL if ir & _IR_ZL else 0) | (_KEY_ZR if ir & _IR_ZR else 0)
    point = None
    if touch & _TOUCHING:
        point = (_pixel(touch & 0xFFF, 320), _pixel((touch >> 12) & 0xFFF, 240))
    return Inputs(buttons, point, _circle(cpad), _cstick(ir), bool(special & _SPECIAL_HOME))
