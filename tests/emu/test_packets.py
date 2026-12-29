"""T1.3 of EMU-PLAN (item 362): the packets the MCP's own input code sends become the right emulator inputs."""

import pytest

from threeds_mcp.ir import neutral_packet
from threeds_mcp.script import Step
from tools.emu.bridge import InputQueue
from tools.emu.packets import Inputs, decode

FULL = 32767
ZL, ZR, X = 1 << 14, 1 << 15, 1 << 10


def test_buttons_touch_and_sticks():
    assert decode(neutral_packet()) == Inputs()
    assert decode(Step(("X",)).packet()) == Inputs(buttons=X)
    every = ("A", "B", "SELECT", "START", "RIGHT", "LEFT", "UP", "DOWN", "R", "L", "X", "Y")  # libctru bits 0-11
    for bit, name in enumerate(every):
        assert decode(Step((name,)).packet()).buttons == 1 << bit, name
    assert decode(Step(("TOUCH",), touch=(37, 201)).packet()) == Inputs(touch=(37, 201))
    assert decode(Step(("TOUCH",), touch=(320, 240)).packet()).touch == (319, 239)

    pad = decode(Step((), cpad=(0.5, -0.5)).packet())  # one diagonal: right and down
    assert pad.circle == pytest.approx((FULL / 2, -FULL / 2), abs=40) and pad.cstick == (0, 0) and pad.buttons == 0

    both = decode(Step(("ZR",), cstick=(0.6, 0.2)).packet())  # off the diagonal, so swapped axes show
    assert both.buttons == ZR and both.circle == (0, 0)
    assert both.cstick == pytest.approx((0.6 * FULL, 0.2 * FULL), abs=500)
    assert decode(Step(("ZL",)).packet()) == Inputs(buttons=ZL)


def test_home_is_counted_and_not_passed_on():
    queue = InputQueue()
    for packet in (Step(("HOME",)).packet(), Step(("HOME",)).packet(), neutral_packet()):
        queue.take(packet)
    assert (queue.packets, queue.home_presses) == (3, 1)
    assert queue.next_frame() is None  # nothing for the emulator
    with pytest.raises(ValueError):
        decode(neutral_packet()[:12])
