"""Lane K fixes after the pre-review (docs/phase1/reviews/K-PREREVIEW.md, "Fixes"): P1-P9 and the notes."""

import json
import os

import anyio
import pytest

from tests.server_helpers import build, console_specs
from tests.test_guard_binding import A, grant_and_bind, hello
from tests.test_guard_engine import Rig, leased, type_keys
from tests.test_guard_server import LiveGuard, raw_request
from threeds_mcp import guardclient
from threeds_mcp.cli import _build_parser
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guard import (
    PHASE0_ENFORCED_LINE,
    PHASE0_LINE,
    GuardEngine,
    KeyHandler,
    NonBlockingOut,
    format_screen,
)
from threeds_mcp.script import Step
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server import latchfiles

PLAY = {"op": "play", "script": [{"buttons": ["A"], "ms": 100}]}
CONFIRM = {"op": "confirm", "question": "q?", "tool": "t", "timeout_s": 0.2}


# --- P3: the per-hello token ----------------------------------------------------------------


def test_hello_reply_carries_a_fresh_random_token_per_hello(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        first, second = hello(live.server.path), hello(live.server.path)
        tokens = {first.reply["token"], second.reply["token"]}
        assert len(tokens) == 2 and all(isinstance(t, str) and len(t) == 32 for t in tokens)
        first.close()
        second.close()


@pytest.mark.parametrize("wrong", [None, "", "0" * 32, 12345, ["x"]])
def test_play_and_confirm_with_a_missing_or_wrong_token_are_refused_even_from_the_bound_pid(udp_receiver, wrong):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        payloads = [dict(PLAY), dict(CONFIRM)]
        for payload in payloads:  # this test process IS the bound pid; only the token is wrong
            if wrong is not None:
                payload["token"] = wrong
            reply = raw_request(live.server.path, json.dumps(payload).encode() + b"\n")
            assert reply["ok"] is False and "not the bound client" in reply["error"]
        assert live.engine.pending_confirms() == 0
        assert A not in udp_receiver.drain(0.2)
        good = guardclient.play([Step(("A",), 100)], live.server.path, conn.reply["token"])
        assert good.ok, good.error
        conn.close()


def test_the_token_never_appears_in_the_window_the_log_or_the_status(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        token = conn.reply["token"]
        handler = grant_and_bind(live)
        bad = dict(PLAY, token="not-" + token)
        raw_request(live.server.path, json.dumps(bad).encode() + b"\n")  # a refusal gets logged too
        assert guardclient.play([Step(("A",), 100)], live.server.path, token).ok
        everything = format_screen(live.engine, handler) + "\n".join(live.engine.actions)
        everything += json.dumps(live.engine.status()) + repr(live.engine.bound_client()) + repr(live.engine.latest_hello())
        assert token not in everything and token[:8] not in everything
        conn.close()


def test_a_phase0_client_without_a_token_plays_only_before_the_first_hello(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path(), phase0=True) as live:
        live.engine.grant(1)
        assert guardclient.play([Step(("A",), 100)], live.server.path).ok  # no hello yet
        conn = hello(live.server.path)
        again = guardclient.play([Step(("A",), 100)], live.server.path)
        assert not again.ok and "not the bound client" in again.error  # the first hello switched binding on
        conn.close()


# --- P2: --phase0 ---------------------------------------------------------------------------


def test_the_guard_flag_phase0_exists_and_defaults_off():
    assert _build_parser().parse_args(["guard", "--phase0"]).phase0 is True
    assert _build_parser().parse_args(["guard"]).phase0 is False


def test_phase0_mode_shows_its_warning_line_and_strict_mode_does_not():
    strict, loose = Rig(), Rig()
    loose.engine.phase0 = True
    handler = KeyHandler(strict.engine)
    assert PHASE0_LINE not in format_screen(strict.engine, handler)
    assert "PHASE 0 MODE: any local process may play" in format_screen(loose.engine, KeyHandler(loose.engine))
    loose.engine.register_hello(5, "srv", "AAAA")
    assert PHASE0_ENFORCED_LINE in format_screen(loose.engine, KeyHandler(loose.engine))


def test_strict_default_refuses_play_and_confirm_for_a_process_with_no_binding():
    rig = leased(Rig())
    assert rig.engine.check_play_caller(31337, None) != "" and rig.engine.check_confirm_caller(31337, None) != ""
    rig.engine.phase0 = True
    assert rig.engine.check_play_caller(31337, None) == ""


# --- P3: a dead bound pid ---------------------------------------------------------------------


def test_a_dead_bound_pid_is_unbound_its_lease_ends_and_its_script_is_aborted():
    alive = {"yes": True}
    engine = GuardEngine(lambda p: None, pid_alive=lambda pid: alive["yes"])
    client = engine.register_hello(4711, "srv", "AAAA")
    assert engine.grant_and_bind(5, client)
    play, _ = engine.play_for(4711, client.secret, [Step(("A",), 2000)])
    assert play is not None
    alive["yes"] = False
    assert engine.check_play_caller(4711, client.secret) != ""
    assert engine.bound_client() is None and engine.lease_remaining() is None
    assert play.status == "aborted"
    assert engine.play_for(4711, client.secret, [Step(("A",), 100)])[0] is None


# --- P1 / P5 ----------------------------------------------------------------------------------


def test_status_and_confirm_notice_a_pending_record_that_appears_while_running():
    rig = Rig()
    assert rig.engine.status()["latched"] is False
    latchfiles.write_pending("guard lost mid-script")
    assert rig.engine.status()["latched"] is True
    assert (state_dir() / "latch.json").exists()  # copied, no longer depends on the pending file


def test_a_play_sees_a_latch_record_even_when_a_stat_error_is_not_enoent():
    rig = leased(Rig())
    client = rig.engine.register_hello(4711, "srv", "A")
    rig.engine.bind(client)
    rig.engine.grant(5)
    rig.engine.state = state_dir() / "a-file"
    (state_dir() / "a-file").write_text("x")  # latch.json beneath a file: ENOTDIR, not ENOENT
    play, error = rig.engine.play_for(4711, client.secret, [Step(("A",), 100)])
    assert play is None and "latched" in error


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_the_server_side_read_latch_treats_an_unreadable_state_dir_as_latched():
    directory = state_dir() / "locked"
    directory.mkdir()
    (directory / "latch.json").write_text('{"reason": "x"}')
    directory.chmod(0)
    try:
        assert latchfiles.read_latch(directory) is not None
    finally:
        directory.chmod(0o700)
    assert latchfiles.read_latch(state_dir() / "nope") is None  # a missing directory is simply no record


def test_c_then_y_clears_a_pending_record_found_while_running():
    rig = Rig()
    latchfiles.write_pending("late record")
    handler = KeyHandler(rig.engine)
    handler.handle("c")
    assert "late record" in handler.prompt_line()
    handler.mark_drawn()
    rig.clock.advance(0.4)  # drawn, and the 300 ms are over
    handler.handle("y")
    assert rig.engine.latch_state()[0] is False
    assert not (state_dir() / "latch.json").exists() and not (state_dir() / "latch-pending.json").exists()


# --- P6 / P7 ----------------------------------------------------------------------------------


def test_rebinding_to_another_client_drops_the_lease_and_aborts_its_script():
    rig = Rig()
    first = rig.engine.register_hello(1, "one", "AAAA")
    assert rig.engine.grant_and_bind(5, first)
    play, _ = rig.engine.start_play([Step(("A",), 2000)])
    second = rig.engine.register_hello(2, "two", "BBBB")
    assert rig.engine.bind(second)
    assert rig.engine.lease_remaining() is None and play is not None and play.status == "aborted"


def test_the_grant_prompt_shows_how_many_clients_said_hello():
    rig = Rig()
    rig.engine.register_hello(1, "one", "AAAA")
    rig.engine.register_hello(2, "two", "BBBB")
    handler = KeyHandler(rig.engine)
    handler.handle("g")
    assert "2 hello'd clients connected" in handler.prompt_line()


def test_the_bind_prompt_grants_nothing_if_the_client_left_while_the_prompt_was_open():
    rig = Rig()
    client = rig.engine.register_hello(1, "one", "AAAA")
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    handler.mark_drawn()
    rig.clock.advance(0.4)  # drawn, and the 300 ms are over
    rig.engine.drop_client(client)
    handler.handle("y")
    assert rig.engine.bound_client() is None and "gone" in handler.message


def test_a_grant_message_says_so_when_the_client_vanished():
    rig = Rig()
    client = rig.engine.register_hello(1, "one", "AAAA")
    handler = KeyHandler(rig.engine)
    for key in "g5":
        handler.handle(key)
    rig.engine.drop_client(client)
    type_keys(handler, "\r")
    assert "NOT granted" in handler.message and rig.engine.lease_remaining() is None


# --- P9 / notes ---------------------------------------------------------------------------------


def test_request_confirm_after_shutdown_queues_nothing():
    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.bind(client)
    rig.engine.shutdown_neutral()
    assert rig.engine.request_confirm(4711, "go?", "t", 60.0, client.secret) is None
    assert rig.engine.pending_confirms() == 0


def test_a_dropped_frame_does_not_start_the_300ms_for_a_confirm(monkeypatch):
    from threeds_mcp import guard as guard_module

    rig = Rig()
    client = rig.engine.register_hello(4711, "srv", "AAAA")
    rig.engine.bind(client)
    request = rig.engine.request_confirm(4711, "q?", "t", 60.0)
    handler = KeyHandler(rig.engine)
    assert request is not None

    class Full(NonBlockingOut):
        def __init__(self) -> None:
            self.dropped = 0
            self._fd = -1

    def refuse(fd, data):
        raise BlockingIOError

    monkeypatch.setattr(guard_module.os, "write", refuse)
    out = Full()
    asked = handler.active_confirm()
    if out.write(format_screen(rig.engine, handler, mark=False)):
        handler.mark_drawn(asked)
    assert request.drawn_at is None and out.dropped == 1


# --- P8: through the gate -------------------------------------------------------------------------

@pytest.mark.anyio
async def test_P8_a_latch_the_guard_could_not_persist_makes_the_gate_write_latch_pending(isolated_env):
    """AsyncGuard.latch is False for ok + persisted:false; the gate's existing path then writes latch-pending."""
    h = build(specs=console_specs(tight=ToolBudget(0.1, 0.5)))
    guard = h.rig.guard
    guard.hang = anyio.Event()

    async def not_persisted(console_id: str, reason: str, **_: object) -> bool:
        guard.latch_calls.append(reason)
        return False

    guard.latch = not_persisted
    text = await h.text("n3ds_t_press")
    assert "UNKNOWN deadline" in text
    assert len(guard.latch_calls) == 1 and len(guard.pending) == 1
    assert "exceeded its deadline" in guard.pending[0]


@pytest.mark.anyio
async def test_P8_asyncguard_latch_is_true_only_for_ok_and_persisted(udp_receiver, isolated_env):
    from threeds_mcp.server.asyncguard import AsyncGuard

    with LiveGuard(udp_receiver, guard_socket_path()):
        assert await AsyncGuard().latch("n1", "durable") is True
