"""The guard window's drawing: partial writes, no scrollback flood, fitting a small window (mcp-338)."""

from __future__ import annotations

import re

import pytest

from threeds_mcp import guard as guard_module
from threeds_mcp.guard import KeyHandler, NonBlockingOut, ScreenPainter, format_screen
from tests.test_guard_fixes import Rig

SIZES = [(40, 10), (80, 24), (200, 50)]
ESC = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LONG_Q = "Please confirm that the quick brown fox should really jump over the lazy dog right now, twice?"


def rows_of(frame: str) -> list[str]:
    """Return the visible rows of a frame (escape sequences removed)."""
    return ESC.sub("", frame).split("\r\n")


def confirm_rig():
    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.bind(client)
    request = rig.engine.request_confirm(4711, LONG_Q, "tool", 60.0)
    assert request is not None
    for i in range(30):
        rig.engine.actions.append(f"action number {i}")
    return rig, request


class FakeFd:
    """A descriptor taking at most ``chunk`` bytes per write and ``budget`` bytes until released."""

    def __init__(self, chunk: int, budget: int) -> None:
        self.chunk, self.budget, self.data = chunk, budget, b""

    def write(self, fd, data):
        if self.budget <= 0:
            raise BlockingIOError
        n = min(self.chunk, self.budget, len(data))
        self.budget -= n
        self.data += data[:n]
        return n


def make_out(monkeypatch, chunk: int, budget: int) -> tuple[NonBlockingOut, FakeFd]:
    fake = FakeFd(chunk, budget)
    monkeypatch.setattr(guard_module.os, "write", fake.write)
    out = NonBlockingOut.__new__(NonBlockingOut)
    out._fd, out.dropped, out._pending = -1, 0, b""
    return out, fake


@pytest.mark.parametrize("size", SIZES)
def test_prompt_keys_and_status_always_visible_and_never_cut(size):
    rig, _ = confirm_rig()
    handler = KeyHandler(rig.engine)
    frame = format_screen(rig.engine, handler, mark=False, size=size)
    rows = rows_of(frame)
    width = size[0]
    assert len(rows) <= size[1]
    assert any(r.startswith("keys:") for r in rows)
    wrapped = "".join(rows[len(rows) - (-(-len(handler.prompt_line()) // max(10, width - 1))) :])
    assert wrapped == handler.prompt_line()  # the whole question, in order
    assert any(r.startswith("lease") for r in rows)  # the most useful status line survives any size
    if size[1] >= 24:
        assert any(r.startswith("latch") for r in rows) and any(r.startswith("client") for r in rows)
    assert all(len(r) <= width for r in rows)


def test_oldest_actions_go_first_then_the_banner():
    rig, _ = confirm_rig()
    handler = KeyHandler(rig.engine)
    big = "\n".join(rows_of(format_screen(rig.engine, handler, mark=False, size=(200, 50))))
    assert "caffeinate" in big and "action number 29" in big
    mid = "\n".join(rows_of(format_screen(rig.engine, handler, mark=False, size=(80, 24))))
    assert "action number 29" in mid and "action number 0\n" not in mid + "\n"
    small = "\n".join(rows_of(format_screen(rig.engine, handler, mark=False, size=(40, 10))))
    assert "caffeinate" not in small


def test_no_clear_screen_in_a_frame_and_it_homes_and_erases():
    rig, _ = confirm_rig()
    for size in (None, *SIZES):
        frame = format_screen(rig.engine, KeyHandler(rig.engine), mark=False, size=size)
        assert "\x1b[2J" not in frame
        assert frame.startswith("\x1b[H") and frame.endswith("\x1b[J")
        assert frame.count("\x1b[K") == len(rows_of(frame))


def test_a_frame_split_over_three_short_writes_ends_whole(monkeypatch):
    out, fake = make_out(monkeypatch, chunk=10, budget=10)
    text = "x" * 25
    assert out.write(text) is False and out.pending
    fake.budget = 10
    assert out.flush() is False and out.pending
    fake.budget = 100
    assert out.flush() is True
    assert fake.data == text.encode()


def test_a_new_frame_waits_for_the_old_tail(monkeypatch):
    out, fake = make_out(monkeypatch, chunk=10, budget=10)
    assert out.write("A" * 25) is False
    assert out.write("B" * 5) is False  # still blocked: nothing new goes out before the tail
    fake.budget = 100
    assert out.write("B" * 5) is True
    assert fake.data == b"A" * 25 + b"B" * 5


def test_mark_drawn_not_called_before_the_tail_is_out(monkeypatch):
    rig, request = confirm_rig()
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=50, budget=50)
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: (80, 24))
    paint()
    assert request.drawn_at is None and out.pending
    fake.budget = 10**6
    paint()  # the tail first, then a whole frame
    assert request.drawn_at is not None
    assert fake.data.count(b"\x1b[H") >= 2  # the cut frame, then a whole one


def test_an_unchanged_frame_is_not_rewritten(monkeypatch):
    rig = Rig()
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=10**6, budget=10**9)
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: (80, 24))
    paint()
    first = len(fake.data)
    paint()
    paint()
    assert len(fake.data) == first
    rig.engine.actions.append("something happened")
    paint()
    assert len(fake.data) > first


def test_the_size_is_read_again_each_frame(monkeypatch):
    rig = Rig()
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=10**6, budget=10**9)
    sizes = [(80, 24), (40, 10)]
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: sizes[0])
    paint()
    sizes[0] = sizes[1]
    paint()
    assert fake.data.count(b"\x1b[H") == 2
