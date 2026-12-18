"""HF-GV: the guard window says what it waits for (a hidden confirm, the bell, the texts, a y with nothing asked)."""

from __future__ import annotations

import errno
import re

from tests.test_guard_display import make_out, rows_of
from tests.test_guard_engine import FakeClock, Rig, type_keys
from threeds_mcp.guard import (
    BELL,
    BELL_REFLEX_S,
    PROMPT_GRACE_S,
    GuardEngine,
    KeyHandler,
    ScreenPainter,
    format_screen,
)

SIZE = (200, 30)


def bound_rig():
    """A rig with one hello'd, bound client (pid 4711) and a handler."""
    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.bind(client)
    return rig, client, KeyHandler(rig.engine)


def painter_rig(monkeypatch):
    """A rig, its handler and a painter over a fake descriptor; ``bells()`` counts the BELs written."""
    rig, client, handler = bound_rig()
    out, fake = make_out(monkeypatch, chunk=1 << 20, budget=1 << 30)
    painter = ScreenPainter(out, rig.engine, handler, size=lambda: SIZE, clock=rig.clock)
    return rig, handler, painter, lambda: fake.data.count(BELL.encode())


def queue_confirm(rig, text="move the file?"):
    request = rig.engine.request_confirm(4711, text, "n3ds_put", 60.0)
    assert request is not None
    return request


def latched_rig(monkeypatch):
    """A painter rig with a latched engine, the clear prompt open and aged, and a confirm about to arrive."""
    rig, handler, painter, bells = painter_rig(monkeypatch)
    rig.engine.set_latch("test latch")
    handler.handle("c")
    assert handler.mode == "clear"
    painter()
    rig.clock.advance(10.0)
    painter()
    assert handler._key_ask.drawn_at is not None and rig.clock.now - handler._key_ask.drawn_at > 5
    return rig, handler, painter, bells


# -- V-1 the waiting row --------------------------------------------------------------------------------------------------


def test_v1_a_confirm_behind_a_key_prompt_gets_a_status_row_and_the_prompt_ends_with_a_hint():
    rig, client, handler = bound_rig()
    handler.handle("g")
    assert handler.prompting
    queue_confirm(rig)
    rows = rows_of(format_screen(rig.engine, handler, mark=False, size=SIZE))
    assert any(r.startswith("confirm : 1 waiting from pid 4711, ~60 s left: Esc to see it") for r in rows)
    assert rows[-1].endswith("[a CONFIRM waits: Esc]")


def test_v1_with_one_status_row_of_room_the_confirm_row_beats_the_lease_row():
    rig, client, handler = bound_rig()
    handler.handle("g")
    queue_confirm(rig)
    prompt_rows = len(rows_of(format_screen(rig.engine, handler, mark=False, size=(300, 40)))[-1:])
    keys_rows = 1
    rows = rows_of(format_screen(rig.engine, handler, mark=False, size=(300, prompt_rows + keys_rows + 1)))
    assert any(r.startswith("confirm :") for r in rows)
    assert not any(r.startswith("lease   :") for r in rows)


def test_v1_with_no_room_for_status_the_prompt_and_keys_stand_alone():
    rig, client, handler = bound_rig()
    handler.handle("g")
    queue_confirm(rig)
    rows = rows_of(format_screen(rig.engine, handler, mark=False, size=(300, 2)))
    assert len(rows) == 2 and rows[0].startswith("keys:") and "CONFIRM waits" in rows[1]


def test_no_row_and_no_hint_without_a_queued_confirm_or_without_a_prompt():
    rig, client, handler = bound_rig()
    handler.handle("g")
    rows = rows_of(format_screen(rig.engine, handler, mark=False, size=SIZE))
    assert not any(r.startswith("confirm :") for r in rows) and "CONFIRM waits" not in rows[-1]
    handler.handle("\x1b")
    queue_confirm(rig)
    rows = rows_of(format_screen(rig.engine, handler, mark=False, size=SIZE))
    assert not any(r.startswith("confirm :") for r in rows)  # asked on screen already, not hidden


# -- V-2 hidden never answered --------------------------------------------------------------------------------------------


def test_v2_y_in_a_bind_grant_or_choose_prompt_never_answers_the_queued_confirm():
    for keys in ("b", "g"):
        rig, client, handler = bound_rig()
        rig.engine.register_hello(4712, "other", "BBBB")
        type_keys(handler, keys)  # g or b with a bound client and another hello: a chooser or a prompt is open
        assert handler.prompting
        request = queue_confirm(rig)
        handler._key_ask.drawn_at = rig.clock.now - 5.0
        type_keys(handler, "yY\r")
        assert not request.done
        assert rig.engine.active_confirm() is request


# -- V-3 one bell ---------------------------------------------------------------------------------------------------------


def test_v3_one_bell_across_ten_repaints(monkeypatch):
    rig, handler, painter, bells = painter_rig(monkeypatch)
    queue_confirm(rig)
    for _ in range(10):
        painter()
        rig.clock.advance(2.5)  # past REPAINT_S, so the frame is written again each pass
    assert bells() == 1


def test_v3_two_confirms_a_second_apart_ring_once_and_the_gap_is_five_seconds(monkeypatch):
    rig, handler, painter, bells = painter_rig(monkeypatch)
    queue_confirm(rig, "first?")
    painter()
    rig.clock.advance(1.0)
    queue_confirm(rig, "second?")
    painter()
    assert bells() == 1
    rig.clock.advance(5.0)
    queue_confirm(rig, "third?")
    painter()
    assert bells() == 2


def test_v3_the_bell_is_outside_the_frame(monkeypatch):
    rig, handler, painter, bells = painter_rig(monkeypatch)
    queue_confirm(rig)
    frame = format_screen(rig.engine, handler, mark=False, size=SIZE)
    assert BELL not in frame


def test_v3_a_bell_that_could_not_be_written_rings_on_a_later_pass(monkeypatch):
    rig, client, handler = bound_rig()
    out, fake = make_out(monkeypatch, chunk=5, budget=5)
    painter = ScreenPainter(out, rig.engine, handler, size=lambda: SIZE, clock=rig.clock)
    painter()  # an idle frame fills the budget and leaves a tail
    queue_confirm(rig)
    painter()
    assert fake.data.count(BELL.encode()) == 0
    fake.budget = 1 << 30
    for _ in range(4):
        painter()
        rig.clock.advance(0.1)
    assert fake.data.count(BELL.encode()) == 1


# -- V-4 texts ------------------------------------------------------------------------------------------------------------


def test_v4_the_refusal_names_b_keeps_the_prefix_and_carries_no_code():
    rig = Rig()
    rig.engine.register_hello(4711, "srv", "SECRETCODE")
    reply = rig.engine.check_confirm_caller(4711, "no-secret")
    assert reply.startswith("not the bound client: ")
    assert "press b in the guard window" in reply
    assert "SECRETCODE" not in reply and "answer the bind prompt" not in reply


def test_v4_the_server_text_names_b_and_the_list():
    import inspect

    from threeds_mcp.server import gate

    source = inspect.getsource(gate)
    assert "press b in the guard window (code {ident.code}); with two or more waiting it lists them" in source
    assert "answer the bind prompt" not in source


# -- V-5 y with nothing asked ---------------------------------------------------------------------------------------------


def test_v5_y_with_nothing_asked_binds_nothing_and_says_b():
    rig = Rig()
    rig.engine.register_hello(4711, "srv", "AAAA")
    handler = KeyHandler(rig.engine)
    for key in ("y", "Y", "\r"):
        handler.message = ""
        handler.handle(key)
        assert rig.engine.bound_client() is None and rig.engine.lease_remaining() is None
        assert "nothing is asked now: b binds a waiting client, g grants a lease" in handler.message
        assert "refused" not in handler.message


def test_v5_the_message_names_the_pid_and_age_of_the_last_refusal():
    rig = Rig()
    rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.check_confirm_caller(4999, None)
    rig.clock.advance(12.7)
    handler = KeyHandler(rig.engine)
    handler.handle("y")
    assert "pid 4999 was refused 12 s ago" in handler.message


def test_a_y_inside_the_300_ms_rule_says_the_question_is_not_on_screen_yet():
    rig, client, handler = bound_rig()
    queue_confirm(rig)
    handler.handle("y")
    assert handler.message == "wait: the question is not on screen yet" and rig.engine.pending_confirms() == 1


# -- V-6 reflex guard -----------------------------------------------------------------------------------------------------


def test_v6_a_confirm_arriving_behind_an_aged_prompt_renews_its_draw_mark(monkeypatch):
    rig, handler, painter, bells = latched_rig(monkeypatch)
    old_mark = handler._key_ask.drawn_at
    queue_confirm(rig)
    painter()
    assert handler._key_ask.drawn_at is not None and handler._key_ask.drawn_at > old_mark
    assert handler._key_ask.drawn_at == rig.clock.now  # drawn again now: 300 ms starts here


def test_v6_y_at_0_2_s_and_0_8_s_after_the_confirm_keeps_the_latch_and_the_confirm(monkeypatch):
    for delay in (0.2, 0.8):
        rig, handler, painter, bells = latched_rig(monkeypatch)
        request = queue_confirm(rig)
        painter()
        assert bells() == 1
        rig.clock.advance(delay)
        painter()
        handler.handle("y")
        assert rig.engine.latch_state()[0] is True, delay
        assert not request.done, delay
        assert handler.prompting and handler.discarded >= 1


def test_v6_after_the_reflex_window_a_deliberate_y_counts(monkeypatch):
    rig, handler, painter, bells = latched_rig(monkeypatch)
    queue_confirm(rig)
    painter()
    rig.clock.advance(BELL_REFLEX_S + 0.1)
    painter()
    handler.handle("y")
    assert rig.engine.latch_state()[0] is False


def test_v6_without_a_bell_inside_the_cap_the_renewal_alone_still_protects_300_ms(monkeypatch):
    rig, handler, painter, bells = painter_rig(monkeypatch)
    queue_confirm(rig, "first?")
    painter()
    rig.clock.advance(1.0)
    rig.engine.set_latch("test latch")
    handler.handle("c")
    painter()
    rig.clock.advance(1.0)
    painter()
    queue_confirm(rig, "second?")  # inside the 5 s cap: no bell, but the prompt is renewed
    painter()
    rig.clock.advance(PROMPT_GRACE_S / 2)
    handler.handle("y")
    assert rig.engine.latch_state()[0] is True


# -- V-7 hint -------------------------------------------------------------------------------------------------------------


def _engine_failing_with(code: int) -> GuardEngine:
    def send(_packet: bytes) -> None:
        raise OSError(code, "send failed")

    return GuardEngine(send, FakeClock(), lambda: 5000.0, host="127.0.0.1", pid_alive=lambda pid: True)


def test_v7_host_unreachable_shows_the_local_network_hint_and_connection_refused_does_not():
    unreachable = _engine_failing_with(errno.EHOSTUNREACH)
    unreachable._send(b"x")
    assert "Local Network privacy for the app running the guard" in unreachable.actions[-1]
    refused = _engine_failing_with(errno.ECONNREFUSED)
    refused._send(b"x")
    assert "Local Network" not in refused.actions[-1] and "SEND ERROR" in refused.actions[-1]


# -- V-8 countdown --------------------------------------------------------------------------------------------------------


def test_v8_the_countdown_follows_the_engine_clock_in_steps_of_five():
    rig, client, handler = bound_rig()
    handler.handle("g")
    queue_confirm(rig)
    shown = []
    for step in (0.0, 12.0, 19.0):
        rig.clock.advance(step)
        rows = rows_of(format_screen(rig.engine, handler, mark=False, size=SIZE))
        shown.append(int(re.search(r"~(\d+) s left", "\n".join(rows)).group(1)))
    assert shown == [60, 50, 30]  # 60 / 48 -> 50 / 29 -> 30 at engine times 0 / 12 / 31


def test_v8_the_wall_clock_does_not_move_the_countdown(monkeypatch):
    import time

    rig, client, handler = bound_rig()
    handler.handle("g")
    queue_confirm(rig)
    monkeypatch.setattr(time, "time", lambda: 9e9)
    monkeypatch.setattr(time, "monotonic", lambda: 9e9)
    rows = rows_of(format_screen(rig.engine, handler, mark=False, size=SIZE))
    assert "~60 s left" in "\n".join(rows)
