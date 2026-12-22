"""HF-JOIN-FIX, guard window: a dropped key never wipes a key prompt's question (J-1); the chooser findings (J-3, J-4, J-5)."""

from __future__ import annotations

import pytest

from tests.test_guard_display import make_out
from tests.test_guard_engine import Rig
from tests.test_mc2_guard import Pair
from threeds_mcp.guard import BELL_REFLEX_S, KeyHandler, ScreenPainter, _wrap, compose_frame

SIZE = (200, 30)


def screen(engine, handler, size=SIZE) -> str:
    """The text of the frame the window would draw now."""
    return compose_frame(engine, handler, size)[0]


def flat(engine, handler, size=SIZE) -> str:
    """The drawn frame with the row breaks taken out, so a wrapped prompt reads whole."""
    return screen(engine, handler, size).replace("\x1b[K\r\n", "")


def open_prompt(mode, tmp_path, monkeypatch, size=SIZE):
    """Open the ``mode`` key prompt on a real handler with a real painter; return (engine, rig, handler, painter, shown, ending_key).

    ``shown`` is a text the drawn prompt must always hold (the client's label or the latch reasons).
    """
    out, _fake = make_out(monkeypatch, chunk=1 << 20, budget=1 << 30)
    if mode == "clear_id":
        pair = Pair(tmp_path)
        pair.n2.set_latch("reason-two")
        pair.engine.set_latch("reason-one")
        engine, clock = pair.engine, pair.clock
        rig = pair
        client = pair.engine.register_hello(4711, "srv", "AAAA")
        handler = KeyHandler(engine, clock=clock)
        handler.handle("c")
        shown, ending = "reason-two", "\r"
        handler.handle("2")
        assert handler.mode == "clear_id"
    else:
        rig = Rig()
        engine, clock = rig.engine, rig.clock
        client = engine.register_hello(4711, "srv", "AAAA")
        handler = KeyHandler(engine)
        if mode == "bind":
            handler.handle("b")
            shown, ending = client.label(), "y"
        elif mode == "clear":
            engine.set_latch("reason-one")
            handler.handle("c")
            shown, ending = "reason-one", "y"
        else:
            handler.handle("g")
            handler.handle("5")
            shown, ending = client.label(), "\r"
    assert handler.mode == mode
    painter = ScreenPainter(out, engine, handler, size=lambda: size, clock=clock)
    return engine, rig, handler, painter, shown, ending


MODES = ["bind", "clear", "grant", "clear_id"]


@pytest.mark.parametrize("mode", MODES)
def test_j1_an_early_key_leaves_the_question_on_screen_and_a_later_y_is_asked_about_it(mode, tmp_path, monkeypatch):
    engine, rig, handler, painter, shown, ending = open_prompt(mode, tmp_path, monkeypatch)
    question = handler.prompt_line().strip()
    assert shown in question
    handler.handle(ending)  # before the first draw: dropped
    assert handler.prompting and handler.discarded == 1
    assert question in flat(engine, handler) and "wait: the question is not on screen yet" in flat(engine, handler)
    painter()
    rig.clock.advance(0.35)
    painter()
    assert question in flat(engine, handler)  # what the person sees when the next key counts
    assert handler.prompt_line().startswith(question)


@pytest.mark.parametrize("mode", MODES)
def test_j1_a_key_dropped_by_the_bell_leaves_the_question_on_screen(mode, tmp_path, monkeypatch):
    engine, rig, handler, painter, shown, ending = open_prompt(mode, tmp_path, monkeypatch)
    question = handler.prompt_line().strip()
    painter()
    rig.clock.advance(10.0)
    painter()
    other = engine.register_hello(4712, "other", "BBBB")
    assert engine.bind(other)  # a bound client's confirm arrives behind the open prompt
    request = engine.request_confirm(4712, "move the file?", "n3ds_put", 60.0)
    assert request is not None
    painter()  # the bell rings, the prompt is renewed
    rig.clock.advance(BELL_REFLEX_S / 2)
    painter()
    handler.handle(ending)
    assert handler.prompting and "wait: the window just rang" in screen(engine, handler)
    assert question in flat(engine, handler) and handler.prompt_line().startswith(question)
    assert not request.done  # the key never reached the confirm


def test_j1_the_notice_is_cleared_by_the_next_key_and_by_a_new_prompt(tmp_path, monkeypatch):
    engine, rig, handler, painter, shown, ending = open_prompt("grant", tmp_path, monkeypatch)
    handler.handle("\r")
    assert handler.notice
    handler.handle("7")  # an accepted key
    assert handler.notice == "" and "wait:" not in handler.prompt_line()
    handler.handle("\r")
    assert handler.notice
    handler.handle("\x1b")  # Esc closes the prompt
    assert handler.notice == "" and not handler.prompting
    handler.handle("g")
    assert handler.notice == ""


def test_j1_message_is_never_written_while_a_prompt_is_open(tmp_path, monkeypatch):
    engine, rig, handler, painter, shown, ending = open_prompt("bind", tmp_path, monkeypatch)
    question = handler.message
    handler.handle("y")
    assert handler.message == question and handler.notice


def test_j1_when_question_and_notice_do_not_fit_the_notice_gives_way_not_the_question(tmp_path, monkeypatch):
    engine, rig, handler, painter, shown, ending = open_prompt("bind", tmp_path, monkeypatch)
    question = handler.prompt_line()
    handler.handle("y")  # dropped: the notice is set
    with_notice = handler.prompt_line()
    assert with_notice != question and with_notice.startswith(question.rstrip())
    height = 3
    for cols in range(20, 200):
        if len(_wrap(question, cols - 1)) + 1 <= height < len(_wrap(with_notice, cols - 1)) + 1:
            frame, fits = compose_frame(engine, handler, (cols, height))
            flat = frame.replace("\x1b[K\r\n", "")
            assert fits and "wait:" not in flat and question.strip() in flat
            return
    pytest.fail("no window size found where the question fits and question plus notice do not")
