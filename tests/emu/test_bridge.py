"""T1.4 of EMU-PLAN (item 362) and the writer's order, on the real bridge loop with a stand-in emulator."""

import mmap
import select
import socket
import struct
from types import SimpleNamespace

from threeds_mcp.ir import neutral_packet
from threeds_mcp.script import Step
from tools.emu import layout
from tools.emu.bridge import Bridge, SharedPicture

X = 1 << 10


class StandIn:
    """An emulator that notes the buttons held in each frame and draws the frame's number as every byte."""

    def __init__(self):
        self.held, self.frames = 0, []

    def run(self, frames, *, exact_inputs):
        self.frames.append(self.held)
        return SimpleNamespace(stopped_by="frames", frames=frames)

    def screens(self):
        return bytes([len(self.frames)]) * 384000, bytes([len(self.frames)]) * 307200


def hold_buttons(emu, state):
    emu.held = state.buttons


def test_a_tap_inside_one_frame_is_played_on_two(tmp_path):
    emu = StandIn()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as out:
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        for packet in (Step(("X",)).packet(), neutral_packet()):  # down and up before the first tick
            out.sendto(packet, sock.getsockname())
        assert select.select([sock], [], [], 1.0)[0]
        bridge = Bridge(emu, sock, SharedPicture(tmp_path / "shared", title=1), apply=hold_buttons)
        for _ in range(3):
            bridge.tick()
    assert emu.frames == [X, 0, 0]


def test_the_shown_picture_is_never_written(tmp_path):
    shared = SharedPicture(tmp_path / "shared", title=0x0004000000ABCD00)
    with open(tmp_path / "shared", "r+b") as handle, mmap.mmap(handle.fileno(), 0) as view:
        buffers = (layout.OFF_BUF0, layout.OFF_BUF1)
        for number in (1, 2, 3):
            shown = buffers[(number - 1) & 1]
            before = view[shown : shown + layout.BUF_BYTES]
            shared.publish(bytes([number]) * 384000, bytes([number]) * 307200, frame=number)
            assert view[shown : shown + layout.BUF_BYTES] == before
            assert struct.unpack_from("<I", view, layout.OFF_SEQ)[0] == number
            start = buffers[number & 1]
            assert view[start : start + 691200] == bytes([number]) * 691200
        assert view[:8] == b"EMU1\x01\x00\x00\x00"
        assert struct.unpack_from("<Q", view, layout.OFF_TITLE)[0] == 0x0004000000ABCD00
