"""The guard window's drawing: partial writes, no scrollback flood, fitting a small window (mcp-338)."""

from __future__ import annotations

import re

import pytest

from threeds_mcp import guard as guard_module
from threeds_mcp.guard import (
    PROMPT_GRACE_S,
    TOO_SMALL_LINE,
    KeyHandler,
    NonBlockingOut,
    ScreenPainter,
    format_screen,
    terminal_size,
)
from tests.test_guard_fixes import Rig

SIZES = [(40, 10), (80, 24), (200, 50)]
ESC = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
LONG_Q = "Please confirm that the quick brown fox should really jump over the lazy dog right now, twice?"


def rows_of(frame: str) -> list[str]:
    """Return the visible rows of a frame (escape sequences removed)."""
    return ESC.sub("", frame).split("\r\n")


def confirm_rig(question: str = LONG_Q):
    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.bind(client)
    request = rig.engine.request_confirm(4711, question, "tool", 60.0)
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
    assert fake.data.count(b"\x1b[H") == 1  # the cut frame is finished, not repeated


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


# --- GDISP-FIX1: B1 too-small window, M1 cells, M2 repaint, minors, the shared drawn check -----------

HUGE_Q = " ".join(f"word{i}" for i in range(200))[:1000]
WIDE_Q = "ファイルを削除してもよろしいですか？" * 6


def painter_rig(monkeypatch, question: str, size_box: list):
    rig, request = confirm_rig(question)
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=10**6, budget=10**9)
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: size_box[0], clock=rig.clock)
    return rig, request, handler, paint, fake


def test_B1_a_question_that_does_not_fit_is_never_marked_and_y_does_not_count(monkeypatch):
    size = [(40, 10)]
    rig, request, handler, paint, fake = painter_rig(monkeypatch, HUGE_Q, size)
    paint()
    assert request.drawn_at is None
    assert TOO_SMALL_LINE.encode() in fake.data
    rig.clock.advance(PROMPT_GRACE_S + 1)
    paint()
    handler.handle("y")
    assert not request.done and handler.discarded == 1


def test_B1_shrinking_after_a_mark_resets_it_and_enlarging_marks_again(monkeypatch):
    size = [(200, 50)]
    rig, request, handler, paint, fake = painter_rig(monkeypatch, HUGE_Q, size)
    paint()
    assert request.drawn_at is not None
    rig.clock.advance(1)
    size[0] = (40, 10)
    paint()
    assert request.drawn_at is None
    handler.handle("y")
    assert not request.done and handler.discarded == 1
    size[0] = (200, 50)
    paint()
    assert request.drawn_at is not None
    handler.handle("y")  # marked just now: the 300 ms are not over
    assert not request.done
    rig.clock.advance(PROMPT_GRACE_S + 0.01)
    handler.handle("y")
    assert request.done and request.answer is True


@pytest.mark.parametrize("size", [(40, 10), (80, 12), (200, 50), (25, 6)])
def test_a_long_question_fits_by_rows_or_shows_the_too_small_line(size):
    rig, _ = confirm_rig(HUGE_Q)
    handler = KeyHandler(rig.engine)
    rows = rows_of(format_screen(rig.engine, handler, mark=False, size=size))
    assert len(rows) <= size[1]
    assert all(guard_module._width(r) <= size[0] - 1 for r in rows)
    if size[1] < 29 and size[0] < 100:
        assert rows[0] == TOO_SMALL_LINE[: size[0] - 1]


@pytest.mark.parametrize("size", [(40, 10), (80, 24)])
def test_M1_wide_characters_are_counted_in_cells(size):
    rig, _ = confirm_rig(WIDE_Q)
    handler = KeyHandler(rig.engine)
    frame = format_screen(rig.engine, handler, mark=False, size=size)
    rows = rows_of(frame)
    assert len(rows) <= size[1]
    assert all(guard_module._width(r) <= size[0] - 1 for r in rows)
    assert "ファイル" in "".join(rows)
    assert guard_module._width("ab\u0301日") == 6  # every non-ASCII code point counts two (NM2: over-count is safe)


def test_M2_an_unchanged_frame_is_rewritten_every_2_s_without_restarting_the_300_ms(monkeypatch):
    size = [(80, 24)]
    rig, request, handler, paint, fake = painter_rig(monkeypatch, LONG_Q, size)
    paint()
    first_mark, first_len = request.drawn_at, len(fake.data)
    rig.clock.advance(1.5)
    paint()
    assert len(fake.data) == first_len
    rig.clock.advance(0.6)
    paint()
    assert len(fake.data) > first_len and request.drawn_at == first_mark
    assert b"\x1b[2J" not in fake.data


def test_M2_a_size_change_with_the_same_frame_text_repaints(monkeypatch):
    size = [(300, 60)]
    rig = Rig()
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=10**6, budget=10**9)
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: size[0], clock=rig.clock)
    paint()
    size[0] = (301, 60)  # nothing new fits in the bigger window: the text stays the same
    paint()
    assert fake.data.count(b"\x1b[H") == 2


def test_terminal_size_reads_the_fd_not_the_environment(monkeypatch):
    monkeypatch.setenv("COLUMNS", "999")
    monkeypatch.setenv("LINES", "999")
    monkeypatch.setattr(guard_module.os, "get_terminal_size", lambda fd: guard_module.os.terminal_size((70, 20)))
    assert terminal_size(1) == (70, 20)

    def no_terminal(fd):
        raise OSError

    monkeypatch.setattr(guard_module.os, "get_terminal_size", no_terminal)
    monkeypatch.delenv("COLUMNS")
    monkeypatch.delenv("LINES")
    assert terminal_size(1) == (80, 24)


@pytest.mark.parametrize("kind", ["confirm", "bind", "clear"])
def test_every_confirm_kind_refuses_y_before_it_is_drawn_and_accepts_it_after(kind):
    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    handler = KeyHandler(rig.engine)
    if kind == "confirm":
        rig.engine.bind(client)
        request = rig.engine.request_confirm(4711, "go?", "tool", 60.0)
    elif kind == "bind":
        handler.handle("b")
    else:
        rig.engine.set_latch("why")
        handler.handle("c")
        assert rig.engine.latch_state()[0]
    handler.handle("y")
    assert handler.discarded == 1
    assert (not request.done) if kind == "confirm" else handler.prompting
    format_screen(rig.engine, handler)  # drawn now
    handler.handle("y")
    assert handler.discarded == 2  # the 300 ms are not over
    rig.clock.advance(PROMPT_GRACE_S + 0.01)
    handler.handle("y")
    if kind == "confirm":
        assert request.done and request.answer is True
    elif kind == "bind":
        assert rig.engine.bound_client() == client
    else:
        assert rig.engine.latch_state()[0] is False


# --- GDISP-FIX2: NB1 drained frame, NM1 unearned mark, NM2 width, m2 m3 m4 ----------------------------


def test_NB1_a_frame_drained_over_several_passes_is_marked_and_y_counts(monkeypatch):
    rig, request = confirm_rig(HUGE_Q)
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=10**6, budget=1024)  # a pty with no reader takes 1024 bytes
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: (200, 50), clock=rig.clock)
    paint()
    assert out.pending and request.drawn_at is None  # 1024 bytes out, the tail waits
    assert len(guard_module.compose_frame(rig.engine, handler, (200, 50))[0]) > 1500
    fake.budget = 1024  # the reader took the rest: one more pass of 1024 bytes
    paint()
    assert not out.pending and request.drawn_at is not None  # promoted once the tail was out
    assert fake.data.count(b"\x1b[H") == 1  # the same frame was finished, not written again
    handler.handle("y")
    assert not request.done and handler.discarded == 1  # inside the 300 ms
    rig.clock.advance(PROMPT_GRACE_S + 0.01)
    handler.handle("y")
    assert request.done


def test_NB1_a_size_change_while_the_tail_drains_does_not_mark(monkeypatch):
    rig, request = confirm_rig()
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=10**6, budget=100)
    size = [(80, 24)]
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: size[0], clock=rig.clock)
    paint()
    size[0] = (120, 40)
    fake.budget = 10**6
    paint()  # the old tail leaves, but it was drawn for another size: not marked by it
    assert fake.data.count(b"\x1b[H") >= 2
    assert request.drawn_at is not None  # marked only by the whole frame written for the new size


def test_NM1_a_confirm_queued_during_the_write_is_not_marked(monkeypatch):
    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.bind(client)
    handler = KeyHandler(rig.engine)
    queued: list = []

    def write_then_queue(fd, data):
        if not queued:  # a socket thread queues a confirm after the frame was composed, before it is marked
            queued.append(rig.engine.request_confirm(4711, "late question", "tool", 60.0))
        return len(data)

    monkeypatch.setattr(guard_module.os, "write", write_then_queue)
    out = NonBlockingOut.__new__(NonBlockingOut)
    out._fd, out.dropped, out._pending = -1, 0, b""
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: (80, 24), clock=rig.clock)
    paint()
    assert queued[0] is not None and queued[0].drawn_at is None  # the written frame did not show it


def test_NM2_vs16_pairs_and_ambiguous_letters_are_over_counted():
    heart = "❤️" * 408
    assert guard_module._width(heart) >= 408 * 2
    for question, size in ((heart, (40, 20)), ("α" * 940, (80, 24))):
        rig, _ = confirm_rig(question)
        handler = KeyHandler(rig.engine)
        frame, fits = guard_module.compose_frame(rig.engine, handler, size)
        if fits:  # a frame that claims to fit must hold the prompt in rows counted at 2 cells per glyph
            assert all(guard_module._width(r) <= size[0] - 1 for r in rows_of(frame))
            assert len(rows_of(frame)) <= size[1]
        else:
            assert TOO_SMALL_LINE in frame


def test_m2_a_long_message_with_no_question_is_clipped_not_too_small():
    rig = Rig()
    handler = KeyHandler(rig.engine)
    handler.message = "confirmed: " + "long " * 200
    frame, fits = guard_module.compose_frame(rig.engine, handler, (40, 10))
    assert fits and TOO_SMALL_LINE not in frame
    assert any(r.startswith("lease") for r in rows_of(frame))


def test_m3_a_terminal_with_no_size_says_so_whole():
    rig, request = confirm_rig()
    handler = KeyHandler(rig.engine)
    frame, fits = guard_module.compose_frame(rig.engine, handler, (0, 0))
    assert not fits and guard_module.NO_SIZE_LINE in frame


def test_m4_y_after_a_shrink_is_refused_before_the_next_draw(monkeypatch):
    size = [(200, 50)]
    rig, request, handler, paint, fake = painter_rig(monkeypatch, HUGE_Q, size)
    paint()
    assert request.drawn_at is not None
    rig.clock.advance(PROMPT_GRACE_S + 1)
    size[0] = (40, 10)  # shrunk; the painter has not drawn again yet
    handler.handle("y")
    assert not request.done and handler.discarded == 1 and request.drawn_at is None


@pytest.mark.parametrize("size", [(80, 24), (40, 10)])
def test_R1_the_grant_prompt_is_whole_or_too_small_never_clipped(size):
    rig = Rig()
    rig.engine.register_hello(4711, "claude-code-server", "AAAA")
    handler = KeyHandler(rig.engine)
    handler.handle("g")
    for key in "15":
        handler.handle(key)
    frame, fits = guard_module.compose_frame(rig.engine, handler, size)
    text = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", frame).replace("\r\n", "\n")
    squeezed = "".join(text.split())
    if fits:
        for part in ("15", "1 hello'd client", "4711", "AAAA"):
            assert "".join(part.split()) in squeezed
    else:
        assert guard_module.TOO_SMALL_LINE.split()[0] in text


def test_R2_a_frame_drained_across_a_resize_away_and_back_is_never_marked(monkeypatch):
    rig, request = confirm_rig(HUGE_Q)
    handler = KeyHandler(rig.engine)
    out, fake = make_out(monkeypatch, chunk=10**6, budget=1024)
    size = [(120, 40)]
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: size[0], clock=rig.clock)
    paint()  # written at 120x40, the tail waits
    assert out.pending and request.drawn_at is None
    size[0] = (40, 10)
    rig.clock.advance(0.25)
    paint()  # still blocked at the other size
    size[0] = (120, 40)
    rig.clock.advance(0.25)
    fake.budget = len(out._pending)  # exactly the old tail: it drains, nothing is left for a new frame
    paint()
    assert request.drawn_at is None  # the old frame is never marked
    fake.budget = 10**6
    rig.clock.advance(0.25)
    paint()  # the next whole frame marks
    assert request.drawn_at is not None


def grant_rig(monkeypatch, size=(120, 40)):
    rig = Rig()
    rig.engine.register_hello(4711, "srv", "AAAA")
    handler = KeyHandler(rig.engine)
    out, _ = make_out(monkeypatch, chunk=10**6, budget=10**9)
    paint = ScreenPainter(out, rig.engine, handler, size=lambda: size, clock=rig.clock)
    return rig, handler, paint


def test_m1_grant_enter_is_refused_until_drawn_and_300_ms_then_grants(monkeypatch):
    rig, handler, paint = grant_rig(monkeypatch)
    handler.handle("g")
    handler.handle("5")
    handler.handle("\r")  # nothing drawn yet
    assert rig.engine.lease_remaining() is None and handler.discarded == 1 and handler.prompting
    paint()
    handler.handle("\r")  # drawn, but inside the 300 ms
    assert rig.engine.lease_remaining() is None and handler.discarded == 2
    rig.clock.advance(PROMPT_GRACE_S + 0.01)
    handler.handle("\r")
    assert rig.engine.lease_remaining() is not None and not handler.prompting


def test_m1_a_digit_typed_after_the_mark_needs_a_new_mark(monkeypatch):
    rig, handler, paint = grant_rig(monkeypatch)
    handler.handle("g")
    handler.handle("5")
    paint()
    rig.clock.advance(PROMPT_GRACE_S + 0.01)
    handler.handle("0")  # "50" is not on screen yet
    handler.handle("\r")
    assert rig.engine.lease_remaining() is None and handler.prompting
    paint()
    rig.clock.advance(PROMPT_GRACE_S + 0.01)
    handler.handle("\x7f")  # Backspace renews it too
    handler.handle("\r")
    assert rig.engine.lease_remaining() is None
    paint()
    rig.clock.advance(PROMPT_GRACE_S + 0.01)
    handler.handle("\r")
    assert abs(rig.engine.lease_remaining() - 300) < 1
