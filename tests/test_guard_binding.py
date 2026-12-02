"""Lane K: explicit binding, the durable latch, confirm and the prompt rules (PLAN 3.3).

Engine-level tests run on a fake clock; socket-level tests run the real server. A second
process (a different pid, as the kernel reports it) is a real subprocess.
"""

import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time

import pytest

from tests.test_guard_engine import Rig, leased
from tests.test_guard_server import LiveGuard, raw_request, wait_until
from threeds_mcp import guardclient
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guard import (
    FEATURES,
    LATCH_FILE,
    PENDING_FILE,
    PROMPT_GRACE_S,
    PROTOCOL,
    GuardEngine,
    KeyHandler,
    format_screen,
)
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import Step
from threeds_mcp.server import latchfiles

A = build_packet(["A"])
OTHER_PID_SCRIPT = (
    "import json,socket,sys\n"
    "s=socket.socket(socket.AF_UNIX);s.settimeout(5);s.connect(sys.argv[1])\n"
    "s.sendall(sys.argv[2].encode()+b'\\n');b=b''\n"
    "while b'\\n' not in b:\n"
    "    c=s.recv(65536)\n"
    "    if not c: break\n"
    "    b+=c\n"
    "print(b.decode().strip())\n"
)


def other_pid_request(path, payload: dict) -> dict:
    """Send one request from a different process (a different peer pid)."""
    out = subprocess.run(
        [sys.executable, "-I", "-c", OTHER_PID_SCRIPT, str(path), json.dumps(payload)],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=15, check=True,
    )  # fmt: skip
    return json.loads(out.stdout)


class Hello:
    """A connection that said hello and is kept open; ``reply`` is the guard's answer."""

    def __init__(self, sock: socket.socket, reply: dict) -> None:
        self.sock, self.reply = sock, reply

    def sendall(self, data: bytes) -> None:
        self.sock.sendall(data)

    def recv(self, size: int) -> bytes:
        return self.sock.recv(size)

    def close(self) -> None:
        self.sock.close()


def hello(path, code="KQZT", name="3ds-mcp serve", pid=...) -> Hello:
    """Say hello from this process and keep the connection open."""
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(3)
    sock.connect(str(path))
    sock.sendall(json.dumps({"op": "hello", "pid": os.getpid() if pid is ... else pid,
                             "name": name, "code": code}).encode() + b"\n")  # fmt: skip
    return Hello(sock, json.loads(sock.recv(65536)))


def grant_and_bind(live) -> KeyHandler:
    """The user presses g, 5, Enter in the guard window: grants and binds the hello'd client."""
    handler = KeyHandler(live.engine)
    for key in "g5\r":
        handler.handle(key)
    return handler


def other_pid_play(path) -> dict:
    return other_pid_request(path, {"op": "play", "script": [{"buttons": ["A"], "ms": 100}]})


# --- status ------------------------------------------------------------------------


def test_status_says_protocol_2_with_features(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        reply = raw_request(live.server.path, b'{"op":"status"}\n')
    assert reply["protocol"] == PROTOCOL == 2 and set(FEATURES) >= {"hello", "confirm", "latch"}
    assert reply["features"] == list(FEATURES)
    assert reply["bound"] is False and reply["latched"] is False and reply["latch_reason"] == ""


# --- explicit binding --------------------------------------------------------------


def test_second_pid_play_after_a_grant_is_refused_and_nothing_is_sent(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        assert conn.reply["ok"] is True
        handler = grant_and_bind(live)
        assert "bound to 3ds-mcp serve" in handler.message
        assert guardclient.status(live.server.path)["bound"] is True
        udp_receiver.drain(0.1)
        before = len(udp_receiver.packets)
        reply = other_pid_play(live.server.path)
        assert reply["ok"] is False and "not the bound client" in reply["error"]
        time.sleep(0.15)
        assert A not in udp_receiver.drain(0.1)[before:] and live.engine.status()["playing"] is False
        screen = format_screen(live.engine, handler)
        assert "last refusal: play from pid" in screen and "BOUND 3ds-mcp serve" in screen
        conn.close()


def test_the_bound_clients_play_works(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        result = guardclient.play([Step(("A",), 100)], live.server.path, conn.reply["token"])
        assert result.ok, result.error
        packets = udp_receiver.drain(1.0, settle=0.6)
        assert A in packets and packets[-1] == NEUTRAL_PACKET
        conn.close()


def test_hello_connection_close_unbinds_at_once(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        assert guardclient.status(live.server.path)["bound"] is True
        conn.close()
        wait_until(lambda: live.engine.bound_client() is None)
        assert guardclient.status(live.server.path)["bound"] is False
        assert "bound" in "".join(live.engine.actions) and "disconnected" in "".join(live.engine.actions)
        result = guardclient.play([Step(("A",), 100)], live.server.path)  # binding stays on after the first hello
        assert not result.ok and "not the bound client" in result.error


def test_closing_the_bound_clients_connection_aborts_its_script(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        play, _ = live.engine.start_play([Step(("A",), 2000)])
        assert play is not None
        conn.close()
        assert play.finished.wait(3) and play.status == "aborted"


def test_claimed_pid_that_is_not_the_peer_pid_is_refused(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path, pid=os.getpid() + 1)
        assert conn.reply["ok"] is False and "peer pid" in conn.reply["error"]
        assert live.engine.latest_hello() is None
        for bad in (True, "1", None, 1.5):
            conn2 = hello(live.server.path, pid=bad)
            assert conn2.reply["ok"] is False
            conn2.close()
        conn.close()


def test_hello_validates_name_and_code_and_strips_control_characters(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        assert hello(live.server.path, name="x" * 65).reply["ok"] is False
        assert hello(live.server.path, code="").reply["ok"] is False
        conn = hello(live.server.path, name="evil\x1b[2Jname")
        assert conn.reply["ok"] is True
        assert "\x1b" not in live.engine.latest_hello().name
        conn.close()


def test_a_second_hello_on_one_connection_is_refused(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        conn.sendall(json.dumps({"op": "hello", "pid": os.getpid(), "name": "n", "code": "C"}).encode() + b"\n")
        assert json.loads(conn.recv(65536))["ok"] is False
        conn.close()


def test_status_bound_is_true_only_for_the_bound_pid(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        assert raw_request(live.server.path, b'{"op":"status"}\n')["bound"] is True
        assert other_pid_request(live.server.path, {"op": "status"})["bound"] is False
        conn.close()


def test_a_grant_with_no_hello_binds_nothing_and_phase0_clients_still_play(udp_receiver):
    """Decision 1 reversed: this is the ``--phase0`` behaviour; the default refuses (see test_guard_prereview P2)."""
    with LiveGuard(udp_receiver, guard_socket_path(), phase0=True) as live:
        handler = KeyHandler(live.engine)
        for key in "g5\r":
            handler.handle(key)
        assert live.engine.bound_client() is None and "binds no client" not in handler.message
        assert guardclient.play([Step(("A",), 100)], live.server.path).ok  # the Phase 0 probes' way
        assert other_pid_request(live.server.path, {"op": "confirm", "question": "q", "tool": "t"})["ok"] is False


def test_the_grant_prompt_names_the_client_it_binds():
    rig = Rig()
    client = rig.engine.register_hello(4711, "3ds-mcp serve", "KQZT")
    handler = KeyHandler(rig.engine)
    handler.handle("g")
    assert "3ds-mcp serve pid 4711, code KQZT" in handler.prompt_line()
    for key in "60\r":
        handler.handle(key)
    assert rig.engine.bound_client() == client
    assert rig.engine.lease_remaining() is not None


def test_grant_prompt_with_no_client_says_it_binds_none():
    handler = KeyHandler(Rig().engine)
    handler.handle("g")
    assert "binds no client" in handler.prompt_line()


def test_unbound_pid_refusal_then_bind_prompt_binds():
    rig = Rig()
    leased(rig)
    client = rig.engine.register_hello(10, "srv", "AAAA")
    assert rig.engine.check_play_caller(10) != ""  # hello'd but not bound
    assert "REFUSED play from pid 10" in " ".join(rig.engine.actions)
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    assert "bind srv pid 10, code AAAA" in handler.prompt_line()
    handler.mark_drawn()
    rig.clock.advance(0.4)  # drawn, and the 300 ms are over
    handler.handle("y")
    assert rig.engine.bound_client() == client and rig.engine.check_play_caller(10, client.secret) == ""


def test_bind_prompt_can_be_cancelled_and_with_nothing_to_bind_says_so():
    rig = Rig()
    handler = KeyHandler(rig.engine)
    handler.handle("b")
    assert "nothing to bind" in handler.message
    rig.engine.register_hello(10, "srv", "AAAA")
    handler.handle("b")
    handler.handle("\x1b")
    assert rig.engine.bound_client() is None and not handler.prompting


def test_a_flood_of_refusals_does_not_fill_the_action_log():
    rig = Rig()
    rig.engine.register_hello(10, "srv", "AAAA")
    for _ in range(50):
        rig.engine.check_play_caller(99)
    assert rig.engine.refusals == 50
    assert sum("REFUSED play" in a for a in rig.engine.actions) == 1


# --- the durable latch -------------------------------------------------------------


def test_latch_survives_a_guard_restart():
    first = GuardEngine(lambda p: None)
    assert first.set_latch("menu possibly open") is True
    second = GuardEngine(lambda p: None)  # a new engine on the same state dir
    assert second.latch_state() == (True, "menu possibly open")
    assert second.status()["latched"] is True and second.status()["latch_reason"] == "menu possibly open"


def test_latch_file_is_guard_owned_0600_and_written_atomically():
    GuardEngine(lambda p: None).set_latch("x")
    path = state_dir() / LATCH_FILE
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert json.loads(path.read_text())["reason"] == "x"
    assert not (state_dir() / (LATCH_FILE + ".tmp")).exists()
    assert (LATCH_FILE, PENDING_FILE) == (latchfiles.GUARD_LATCH_FILE, latchfiles.PENDING_LATCH_FILE)


@pytest.mark.parametrize("content", ["{not json", "[]", "", '{"reason": 5}'])
def test_a_corrupt_latch_file_starts_the_guard_latched(content):
    (state_dir() / LATCH_FILE).write_text(content)
    engine = GuardEngine(lambda p: None)
    assert engine.latch_state()[0] is True and engine.latch_state()[1]


def test_a_pending_record_latches_at_start_and_is_shown():
    latchfiles.write_pending("guard lost mid-script")
    engine = GuardEngine(lambda p: None)
    assert engine.latch_state() == (True, "guard lost mid-script")
    assert "guard lost mid-script" in format_screen(engine, KeyHandler(engine))
    assert (state_dir() / LATCH_FILE).exists()  # the latch no longer depends on the pending file


def test_only_c_then_y_clears_and_removes_both_files():
    latchfiles.write_pending("pending reason")
    rig = Rig()
    rig.engine.set_latch("own reason")
    handler = KeyHandler(rig.engine)
    handler.handle("c")
    assert "clear the latch" in handler.prompt_line() and rig.engine.latch_state()[0]
    handler.handle("x")  # other keys do nothing
    handler.handle("\x1b")  # cancel
    assert rig.engine.latch_state()[0] is True
    handler.handle("y")  # a lone y does nothing
    assert rig.engine.latch_state()[0] is True
    handler.handle("c")
    handler.mark_drawn()
    rig.clock.advance(0.4)  # drawn, and the 300 ms are over
    handler.handle("y")
    assert rig.engine.latch_state() == (False, "")
    assert not (state_dir() / LATCH_FILE).exists() and not (state_dir() / PENDING_FILE).exists()
    assert GuardEngine(lambda p: None).latch_state()[0] is False


@pytest.mark.parametrize("key", ["n", "e", "q"])
def test_stop_keys_never_clear_the_latch(key):
    rig = Rig()
    rig.engine.set_latch("r")
    handler = KeyHandler(rig.engine)
    handler.handle("c")
    handler.handle(key)
    handler.handle("y")
    assert rig.engine.latch_state()[0] is True


def test_no_socket_op_clears_the_latch(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        assert raw_request(live.server.path, b'{"op":"latch","reason":"r1"}\n') == {"ok": True, "persisted": True}
        for op in ("clear", "clear_latch", "unlatch", "hello", "latch_clear", "status", "abort"):
            raw_request(live.server.path, json.dumps({"op": op, "reason": ""}).encode() + b"\n")
        reply = raw_request(live.server.path, b'{"op":"status"}\n')
        assert reply["latched"] is True and reply["latch_reason"] == "r1"
        raw_request(live.server.path, b'{"op":"latch","reason":"second"}\n')
        assert raw_request(live.server.path, b'{"op":"status"}\n')["latch_reason"] == "r1"  # first reason stands


def test_play_is_refused_while_latched_even_with_a_lease_and_binding(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        live.engine.set_latch("menu possibly open")
        udp_receiver.drain(0.1)
        before = len(udp_receiver.packets)
        result = guardclient.play([Step(("A",), 100)], live.server.path, conn.reply["token"])
        assert not result.ok and "latched" in result.error and "menu possibly open" in result.error
        assert A not in udp_receiver.drain(0.2)[before:]
        conn.close()


def test_an_unwritable_state_dir_still_latches_in_memory():
    engine = GuardEngine(lambda p: None, state=state_dir() / "missing" / "deeper")
    (state_dir() / "missing").write_text("a file where a directory should be")
    assert engine.set_latch("r") is False and engine.latch_state()[0] is True


def test_the_window_shows_the_latch_the_client_and_the_keys_line():
    rig = Rig()
    rig.engine.set_latch("menu possibly open")
    screen = format_screen(rig.engine, KeyHandler(rig.engine))
    assert "LATCHED: menu possibly open" in screen and "c clear latch" in screen and "bound: none" in screen
    assert "e end lease + neutral" in screen  # the old keys are still listed


# --- confirm -----------------------------------------------------------------------


def confirm_rig(timeout=60.0):
    """A rig with a bound client and one asked confirm that has been drawn."""
    rig = Rig()
    client = rig.engine.register_hello(10, "srv", "AAAA")
    rig.engine.bind(client)
    handler = KeyHandler(rig.engine)
    request = rig.engine.request_confirm(10, "Is the menu closed?", "n3ds_shot", timeout)
    return rig, handler, request


def drawn(rig, handler):
    handler.mark_drawn()
    rig.clock.advance(PROMPT_GRACE_S + 0.01)


def test_confirm_shows_client_tool_and_question_and_y_answers_yes():
    rig, handler, request = confirm_rig()
    line = handler.prompt_line()
    assert "srv pid 10, code AAAA" in line and "n3ds_shot" in line and "Is the menu closed?" in line
    drawn(rig, handler)
    handler.handle("y")
    assert request.done and request.answer is True and rig.engine.pending_confirms() == 0


def test_keys_before_the_prompt_was_drawn_plus_300ms_are_discarded():
    rig, handler, request = confirm_rig()
    handler.handle("y")  # not drawn yet
    assert not request.done and handler.discarded == 1
    handler.mark_drawn()
    rig.clock.advance(PROMPT_GRACE_S - 0.05)
    handler.handle("y")  # drawn, but not yet 300 ms
    assert not request.done and handler.discarded == 2
    rig.clock.advance(0.1)
    handler.handle("y")
    assert request.done and request.answer is True


@pytest.mark.parametrize("key", ["n", "e", "q"])
def test_stop_keys_during_a_confirm_answer_no_and_still_do_their_job(key):
    rig, handler, request = confirm_rig()
    leased(rig)
    play, _ = rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(3)
    count = len(rig.sent)
    handler.handle(key)  # no waiting for the 300 ms: the stop keys are never delayed
    assert request.done and request.answer is False and request.reason == f"key {key}"
    assert rig.packets()[count:][0] == NEUTRAL_PACKET and play.status == "aborted"
    assert (rig.engine.lease_remaining() is None) == (key == "e")
    assert handler.quit == (key == "q")


def test_other_keys_do_not_answer_a_confirm():
    rig, handler, request = confirm_rig()
    drawn(rig, handler)
    for key in "gbcxY \r\x1b":
        if key == "Y":
            continue
        handler.handle(key)
    assert not request.done and not handler.prompting


def test_overlapping_prompts_queue_a_confirm_waits_for_the_open_key_prompt():
    rig = Rig()
    client = rig.engine.register_hello(10, "srv", "AAAA")
    rig.engine.bind(client)
    handler = KeyHandler(rig.engine)
    handler.handle("g")  # the grant prompt is open
    request = rig.engine.request_confirm(10, "q?", "t", 60)
    assert handler.active_confirm() is None and "lease minutes" in handler.prompt_line()
    handler.mark_drawn()
    assert request.drawn_at is None  # not on screen: it is waiting
    handler.handle("\x1b")
    assert handler.active_confirm() is request and "CONFIRM" in handler.prompt_line()
    handler.mark_drawn()
    assert request.drawn_at is not None


def test_a_key_prompt_cannot_open_while_a_confirm_is_asked_and_confirms_ask_in_order():
    rig, handler, first = confirm_rig()
    second = rig.engine.request_confirm(10, "second?", "t2", 60)
    assert "+1 waiting" in handler.prompt_line()
    drawn(rig, handler)
    handler.handle("g")
    assert not handler.prompting
    handler.handle("y")
    assert first.answer is True and not second.done
    assert handler.active_confirm() is second and second.drawn_at is None  # its own 300 ms starts when drawn
    handler.handle("y")
    assert not second.done


def test_q_answers_every_pending_confirm_no():
    rig, handler, first = confirm_rig()
    second = rig.engine.request_confirm(10, "b?", "t", 60)
    handler.handle("q")
    assert first.done and second.done and not first.answer and not second.answer


def test_confirm_from_an_unbound_pid_is_refused_over_the_socket(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        reply = other_pid_request(live.server.path, {"op": "confirm", "question": "q", "tool": "t"})
        assert reply["ok"] is False and "not the bound client" in reply["error"]
        assert live.engine.pending_confirms() == 0
        conn.close()


def test_confirm_timeout_is_no(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        start = time.monotonic()
        ask = {"op": "confirm", "question": "q?", "tool": "t", "timeout_s": 0.3, "token": conn.reply["token"]}
        reply = raw_request(live.server.path, json.dumps(ask).encode() + b"\n")
        assert reply["ok"] is True and reply["answer"] is False and reply["error"] == "timeout"
        assert 0.25 <= time.monotonic() - start < 3 and live.engine.pending_confirms() == 0
        conn.close()


def test_confirm_over_the_socket_y_and_n(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        handler = grant_and_bind(live)
        answers = []
        for key, want in (("y", True), ("n", False)):
            result = {}

            def ask():
                ask = {"op": "confirm", "question": "ok?", "tool": "n3ds_shot", "timeout_s": 20,
                       "token": conn.reply["token"]}
                result["reply"] = raw_request(live.server.path, json.dumps(ask).encode() + b"\n")

            thread = threading.Thread(target=ask)
            thread.start()
            wait_until(lambda: live.engine.active_confirm() is not None)
            format_screen(live.engine, handler)  # drawn
            time.sleep(PROMPT_GRACE_S + 0.1)
            handler.handle(key)
            thread.join(5)
            answers.append((result["reply"]["ok"], result["reply"]["answer"]))
            assert answers[-1][1] is want
        conn.close()


def test_confirm_for_a_client_that_hangs_up_is_cancelled(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        grant_and_bind(live)
        asker = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        asker.connect(str(live.server.path))
        ask = {"op": "confirm", "question": "q", "tool": "t", "timeout_s": 30, "token": conn.reply["token"]}
        asker.sendall(json.dumps(ask).encode() + b"\n")
        assert wait_until(lambda: live.engine.active_confirm() is not None)
        asker.close()
        assert wait_until(lambda: live.engine.active_confirm() is None)
        conn.close()
