"""HF-JOIN-FIX, guard window: a dropped key never wipes a key prompt's question (J-1); the chooser findings (J-3, J-4, J-5)."""

from __future__ import annotations

import pytest

from tests.test_guard_display import make_out
from tests.test_guard_engine import Rig
from tests.test_mc2_guard import Pair
from threeds_mcp.guard import BELL_REFLEX_S, PROMPT_GRACE_S, KeyHandler, ScreenPainter, _client_text, _wrap, compose_frame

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


# -- J-3, J-4, J-5: the chooser -----------------------------------------------------------------------------------------------


def clients(rig, count):
    """Say hello as ``count`` clients, 1 s apart; return them oldest first."""
    made = []
    for i in range(count):
        made.append(rig.engine.register_hello(4000 + i, f"client-{i}", f"C{i:03d}"))
        rig.clock.advance(1.0)
    return made


def test_j4_a_digit_before_the_chooser_was_drawn_picks_nobody_and_says_wait():
    rig = Rig()
    clients(rig, 2)
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    handler.handle("1")  # nothing drawn yet
    assert handler.mode == "choose" and handler.discarded == 1 and "wait: the question is not on screen yet" in handler.prompt_line()
    assert rig.engine.bound_client() is None


def test_j4_g120_typed_at_once_picks_nobody_and_grants_nothing():
    rig = Rig()
    clients(rig, 2)
    handler = KeyHandler(rig.engine)
    for key in "g120":
        handler.handle(key)
    assert handler.mode == "choose" and rig.engine.lease_remaining() is None and rig.engine.bound_client() is None


def test_j4_a_digit_after_the_chooser_was_drawn_for_300_ms_picks():
    rig = Rig()
    clients(rig, 2)
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    handler.mark_drawn()
    rig.clock.advance(PROMPT_GRACE_S + 0.1)
    handler.handle("1")
    assert handler.mode == "bind" and handler._target.name == "client-1"  # the newest is number 1


def test_j4_a_digit_outside_the_list_is_ignored_even_when_drawn():
    rig = Rig()
    clients(rig, 2)
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    handler.mark_drawn()
    rig.clock.advance(1.0)
    handler.handle("7")
    assert handler.mode == "choose" and handler.discarded == 0


def test_j5_ten_clients_number_the_nine_newest_and_say_one_older_is_not_listed():
    rig = Rig()
    clients(rig, 10)
    handler = KeyHandler(rig.engine)
    handler.handle("g")
    line = handler.prompt_line()
    assert "(+1 older not listed)" in line and "9) client-1" in line and "client-0" not in line and "10)" not in line


def test_j5_nine_clients_or_fewer_say_nothing_about_older_ones():
    rig = Rig()
    clients(rig, 9)
    handler = KeyHandler(rig.engine)
    handler.handle("g")
    assert "older not listed" not in handler.prompt_line()


def test_j3_the_status_row_carries_no_numbers_and_the_chooser_does():
    rig = Rig()
    clients(rig, 3)
    row = _client_text(rig.engine)
    assert "1)" not in row and "2)" not in row and "client-0" in row and "client-2" in row and "(b chooses)" in row
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    assert "1) client-2" in handler.prompt_line()


@pytest.mark.parametrize("key", ["e", "n", "q"])
@pytest.mark.parametrize("action", ["g", "b"])
def test_the_stop_keys_still_abort_in_choose_mode(key, action):
    rig = Rig()
    clients(rig, 2)
    handler = KeyHandler(rig.engine)
    handler.handle(action)
    assert handler.mode == "choose"
    handler.handle(key)
    assert not handler.prompting and handler.mode == "" and handler.quit is (key == "q")


# -- R-5, R-6: a confirm that ended without an answer ----------------------------------------------------------------------


def two_confirms():
    """A bound client, a handler and confirms A and B queued; A is drawn."""
    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.bind(client)
    handler = KeyHandler(rig.engine)
    first = rig.engine.request_confirm(4711, "A?", "n3ds_put", 60.0)
    second = rig.engine.request_confirm(4711, "B?", "n3ds_put", 60.0)
    assert first is not None and second is not None
    handler.mark_drawn()
    return rig, handler, first, second


def test_r5_after_a_confirm_timed_out_the_next_one_takes_a_key_only_a_second_after_it_is_drawn():
    rig, handler, first, second = two_confirms()
    rig.clock.advance(0.35)
    rig.engine.answer_confirm(first, False, "timeout")
    handler.mark_drawn()  # B is drawn now
    rig.clock.advance(PROMPT_GRACE_S + 0.05)
    handler.handle("y")  # past the usual 300 ms, inside the second
    assert not second.done and handler.discarded == 1 and handler.active_confirm() is second
    rig.clock.advance(BELL_REFLEX_S)
    handler.handle("y")
    assert second.done and second.answer is True


def test_r5_a_client_that_left_holds_the_next_confirm_the_same_way():
    rig, handler, first, second = two_confirms()
    rig.engine.answer_confirm(first, False, "client gone")
    handler.mark_drawn()
    rig.clock.advance(PROMPT_GRACE_S + 0.05)
    handler.handle("y")
    assert not second.done


def test_r5_a_confirm_answered_by_a_key_does_not_hold_the_next_one():
    rig, handler, first, second = two_confirms()
    rig.clock.advance(PROMPT_GRACE_S + 0.05)
    handler.handle("n")
    assert first.done and second.drawn_at is None
    handler.mark_drawn()
    rig.clock.advance(PROMPT_GRACE_S + 0.05)
    handler.handle("y")
    assert second.done and second.answer is True


def test_r6_a_confirm_that_timed_out_inside_the_fit_check_does_not_read_confirmed():
    rig, handler, first, _second = two_confirms()
    rig.clock.advance(PROMPT_GRACE_S + 0.05)

    def fit() -> bool:
        rig.engine.answer_confirm(first, False, "timeout")  # the server thread's timeout lands inside the check
        return True

    handler.fit_check = fit
    handler.handle("y")
    assert first.answer is False and "confirmed" not in handler.message and handler.message.startswith("timed out: A?")
