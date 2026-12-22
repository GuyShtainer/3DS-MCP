"""HF-G1: with two or more clients waiting, g and b open a numbered chooser; one client needs no extra key."""

from tests.test_guard_engine import Rig, type_keys
from threeds_mcp.guard import PROMPT_GRACE_S, KeyHandler, _client_text


def two_clients(rig: Rig):
    """Say hello as two clients, the second 5 s after the first; return (older, newer)."""
    older = rig.engine.register_hello(4001, "older-client", "AAAA")
    rig.clock.advance(5.0)
    newer = rig.engine.register_hello(4002, "newer-client", "BBBB")
    return older, newer


def test_hello_age_comes_from_the_engine_clock_and_is_not_compared():
    rig = Rig()
    first = rig.engine.register_hello(4001, "x", "C")
    assert first.hello_at == rig.clock.now
    assert dataclass_equal_ignoring_hello_at(first)


def dataclass_equal_ignoring_hello_at(client) -> bool:
    from dataclasses import replace

    return replace(client, hello_at=client.hello_at + 99.0) == client


def test_b_with_two_clients_opens_a_numbered_chooser_newest_first():
    rig = Rig()
    older, newer = two_clients(rig)
    rig.clock.advance(7.0)
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    assert handler.mode == "choose" and handler.prompting
    line = handler.prompt_line()
    assert line.index("1) newer-client pid 4002, code BBBB, hello 7s ago") < line.index("2) older-client pid 4001, code AAAA, hello 12s ago")


def test_a_digit_picks_and_the_usual_bind_prompt_names_that_client():
    rig = Rig()
    older, newer = two_clients(rig)
    handler = KeyHandler(rig.engine)
    type_keys(handler, "b2")
    assert handler.mode == "bind" and handler._target == older
    assert "older-client" in handler.prompt_line()
    rig.clock.advance(PROMPT_GRACE_S + 1)
    handler.mark_drawn()
    rig.clock.advance(PROMPT_GRACE_S + 1)
    type_keys(handler, "y")
    assert rig.engine.bound_client() == older


def test_g_with_two_clients_chooses_then_asks_minutes_for_the_picked_one():
    rig = Rig()
    older, newer = two_clients(rig)
    handler = KeyHandler(rig.engine)
    type_keys(handler, "g1")
    assert handler.mode == "grant" and handler._target == newer
    type_keys(handler, "5\r")
    assert rig.engine.bound_client() == newer and rig.engine.lease_remaining() is not None


def test_a_digit_outside_the_list_is_ignored_and_the_chooser_stays_open():
    rig = Rig()
    two_clients(rig)
    handler = KeyHandler(rig.engine)
    type_keys(handler, "b3")
    assert handler.mode == "choose"
    type_keys(handler, "0x")
    assert handler.mode == "choose" and rig.engine.bound_client() is None


def test_escape_cancels_the_chooser_and_binds_nothing():
    rig = Rig()
    two_clients(rig)
    handler = KeyHandler(rig.engine)
    type_keys(handler, "g\x1b")
    assert not handler.prompting and handler.mode == "" and rig.engine.bound_client() is None
    assert rig.engine.lease_remaining() is None


def test_a_client_gone_between_the_digit_and_y_binds_nothing():
    rig = Rig()
    older, newer = two_clients(rig)
    handler = KeyHandler(rig.engine)
    type_keys(handler, "b1")
    rig.engine.drop_client(newer)
    handler.mark_drawn()
    rig.clock.advance(PROMPT_GRACE_S + 1)
    type_keys(handler, "y")
    assert rig.engine.bound_client() is None
    assert "gone" in handler.message


def test_one_client_needs_no_chooser():
    rig = Rig()
    only = rig.engine.register_hello(4001, "solo", "AAAA")
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    assert handler.mode == "bind" and handler._target == only
    handler.handle("\x1b")
    handler.handle("g")
    assert handler.mode == "grant" and handler._target == only


def test_b_counts_only_clients_that_are_not_bound():
    rig = Rig()
    older, newer = two_clients(rig)
    rig.engine.bind(newer)
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    assert handler.mode == "bind" and handler._target == older  # one loose client: no chooser


def test_the_status_block_lists_every_hello_client():
    rig = Rig()
    older, newer = two_clients(rig)
    text = _client_text(rig.engine)
    assert "older-client" in text and "newer-client" in text
