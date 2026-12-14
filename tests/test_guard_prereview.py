"""Adversarial pre-review of lane K (docs/phase1/reviews/K-PREREVIEW.md).

Every test named ``test_FINDING_*`` FAILS on the lane-K code today and states the safe
behaviour. Tests named ``test_held_*`` pass: attacks that were tried and did not work.
"""

import json
import os
import signal
import subprocess
import sys
import time

import pytest

from tests.test_guard_binding import A, grant_and_bind, hello
from tests.test_guard_engine import Rig, leased, type_keys
from tests.test_guard_server import LiveGuard, wait_until
from threeds_mcp import guard as guard_module
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guard import GuardEngine, KeyHandler, format_screen
from threeds_mcp.script import Step
from threeds_mcp.server import latchfiles
from threeds_mcp.server.asyncguard import AsyncGuard

PRESS = [Step(("A",), 100)]


def bound_rig(pid: int = 4711) -> Rig:
    """A rig with a lease and one hello'd, bound client."""
    rig = leased(Rig())
    client = rig.engine.register_hello(pid, "3ds-mcp serve", "KQZT")
    assert rig.engine.bind(client)
    return rig


# --- P1: a pending record written while the guard runs ----------------------------------


def test_FINDING_P1_pending_record_written_while_running_blocks_the_next_play():
    """The server writes latch-pending when the guard seems gone; a guard that is in fact alive
    only loads it at start, so the next play goes through."""
    rig = bound_rig()
    latchfiles.write_pending("guard lost mid-script")
    play, error = rig.engine.start_play([Step(("A",), 100)])
    assert play is None and "latched" in error


def test_FINDING_P1_c_can_clear_a_pending_record_that_appeared_while_running():
    """Same record: the server refuses on it, the guard says 'no latch to clear' (until restart)."""
    rig = Rig()
    latchfiles.write_pending("guard lost mid-script")
    handler = KeyHandler(rig.engine)
    handler.handle("c")
    assert handler.prompting and handler.mode == "clear"
    handler.mark_drawn()
    rig.clock.advance(0.4)  # drawn, and the 300 ms are over
    handler.handle("y")
    assert latchfiles.read_latch() is None


# --- P2: decision 1, Phase 0 mode by default ----------------------------------------------


def test_FINDING_P2_a_fresh_guard_refuses_a_play_from_a_process_that_never_said_hello():
    """Strict binding as the default (``guard --phase0`` would opt out)."""
    rig = leased(Rig())
    assert rig.engine.check_play_caller(31337) != ""


# --- P3: the binding keys on a pid, the pid outlives the process ---------------------------

INHERIT = (
    "import json,os,socket,sys,time\n"
    "s=socket.socket(socket.AF_UNIX);s.connect(sys.argv[1])\n"
    "s.sendall(json.dumps({'op':'hello','pid':os.getpid(),'name':'srv','code':'ZZZZ'}).encode()+b'\\n')\n"
    "reply=json.loads(s.recv(65536))\n"
    "child=os.fork()\n"
    "if child==0:\n"
    "    time.sleep(20); os._exit(0)\n"
    "print(os.getpid(), child, reply['token'], flush=True)\n"
    "sys.stdin.readline()  # stay alive until the test has bound us\n"
    "os._exit(0)\n"
)


def test_FINDING_P3_binding_does_not_outlive_the_bound_process(udp_receiver):
    """The bound process exits but a forked child keeps the hello socket open: the guard still
    called the dead pid 'bound', so whoever the OS hands that pid to next could play.

    Changed from the pre-review version only in sequence (decision P3): the user binds while the
    process is alive (a dead pid cannot be bound any more), then the process exits."""
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        proc = subprocess.Popen(
            [sys.executable, "-I", "-c", INHERIT, str(live.server.path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )  # fmt: skip
        child = 0
        try:
            parent, child, token = proc.stdout.readline().split()
            parent, child = int(parent), int(child)
            assert wait_until(lambda: live.engine.latest_hello() is not None)
            handler = KeyHandler(live.engine)
            type_keys(handler, "g5\r")
            assert live.engine.is_bound_pid(parent)
            assert live.engine.check_play_caller(parent, token) == ""
            proc.stdin.write("\n")
            proc.stdin.flush()
            proc.wait(timeout=5)  # reaped: the bound process is dead, its child holds the socket
            with pytest.raises(ProcessLookupError):
                os.kill(parent, 0)
            assert live.engine.check_play_caller(parent, token) != "", "a dead pid is still authorised to play"
            assert not live.engine.is_bound_pid(parent)
            assert live.engine.bound_client() is None and live.engine.lease_remaining() is None
        finally:
            if child:
                os.kill(child, signal.SIGKILL)


# --- P4: check and start of a play are two critical sections ------------------------------


def test_FINDING_P4_unbinding_between_the_caller_check_and_the_play_start_does_not_play(
    udp_receiver, monkeypatch
):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        conn = hello(live.server.path)
        assert conn.reply["ok"]
        grant_and_bind(live)
        client = live.engine.bound_client()
        assert client is not None
        real = guard_module.script_from_json

        def racing(raw):  # runs after check_play_caller passed, before start_play
            live.engine.drop_client(client)  # the hello connection closes in the gap
            return real(raw)

        monkeypatch.setattr(guard_module, "script_from_json", racing)
        udp_receiver.drain(0.1)
        before = len(udp_receiver.packets)
        reply = json.loads(_raw(live, {"op": "play", "script": [{"buttons": ["A"], "ms": 100}]}))
        assert reply["ok"] is False
        assert A not in udp_receiver.drain(0.3)[before:]
        conn.close()


def _raw(live, payload: dict) -> str:
    import socket

    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(str(live.server.path))
        sock.sendall(json.dumps(payload).encode() + b"\n")
        return sock.recv(65536).decode()


# --- P5: an unreadable state dir ----------------------------------------------------------


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores file modes")
def test_FINDING_P5_an_unreadable_state_dir_starts_the_guard_latched():
    """PLAN 3.3: an unreadable record starts the guard latched. With mode 000 on the directory,
    Path.exists()/is_symlink() swallow the permission error, so the latch.json inside is invisible
    and the guard starts clear (fail-open)."""
    directory = state_dir() / "locked"
    directory.mkdir()
    (directory / "latch.json").write_text('{"reason": "menu possibly open"}')
    directory.chmod(0)
    try:
        engine = GuardEngine(lambda p: None, state=directory)
        assert engine.latch_state()[0] is True
    finally:
        directory.chmod(0o700)


# --- P6: the lease outlives the binding -----------------------------------------------------


def test_FINDING_P6_a_lease_granted_for_one_client_does_not_pass_to_the_next_bind():
    """Server restarts: the old client's remaining lease would arm the next client that 'b' binds."""
    rig = bound_rig()
    client = rig.engine.bound_client()
    assert client is not None
    rig.engine.drop_client(client)
    assert rig.engine.lease_remaining() is None


# --- P7: grant for a stale hello ------------------------------------------------------------


def test_FINDING_P7_a_grant_naming_a_client_that_vanished_while_typing_is_not_granted():
    rig = Rig()
    old = rig.engine.register_hello(1, "old", "AAAA")
    rig.engine.bind(old)
    new = rig.engine.register_hello(2, "new", "BBBB")
    handler = KeyHandler(rig.engine)
    handler.handle("g")  # names `new`
    handler.handle("5")
    rig.engine.drop_client(new)  # it exits while Guy types
    type_keys(handler, "\r")
    assert rig.engine.lease_remaining() is None, "the lease went to the still-bound OLD client"


# --- P8: the server ignores persisted=false ---------------------------------------------------


@pytest.mark.anyio
async def test_FINDING_P8_asyncguard_latch_reports_failure_when_the_guard_could_not_persist(udp_receiver):
    """The guard answers ok + persisted:false when latch.json could not be written. AsyncGuard.latch
    returns True, so the gate believes the latch is durable and writes no latch-pending."""
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        live.engine.state = state_dir() / "blocked"
        (state_dir() / "blocked").write_text("a file where the state dir should be")
        assert await AsyncGuard().latch("n1", "menu possibly open") is False


# --- P9: confirm after shutdown -------------------------------------------------------------


def test_FINDING_P9_no_confirm_is_queued_once_the_guard_is_shutting_down():
    rig = bound_rig()
    rig.engine.shutdown_neutral()
    assert rig.engine.request_confirm(4711, "go?", "tool", 60.0) is None


# --- held: attacks that did not work ---------------------------------------------------------


EVIL = "\x1b[2J\x1b]0;x\x07\x9b31m\u202e\u2028\r\n\x00evil"


def test_held_terminal_escapes_in_name_question_tool_and_reasons_never_reach_the_window():
    rig = bound_rig()
    latchfiles.write_pending(EVIL)
    rig.engine.register_hello(9, EVIL, EVIL)
    rig.engine.set_latch(EVIL)
    request = rig.engine.request_confirm(4711, EVIL, EVIL, 60.0)
    assert request is not None
    screen = format_screen(rig.engine, KeyHandler(rig.engine))
    # exactly the frame's own sequences: one home, one erase-line per row, one erase-below
    assert screen.count("\x1b") == 2 + len(screen.split("\r\n"))
    assert "?[2J" in screen  # the injected escape was turned into a plain "?"
    assert "\x9b" not in screen and "\x07" not in screen and "\u202e" not in screen


def test_held_latch_op_cannot_clear_and_a_second_reason_does_not_replace_the_first(udp_receiver):
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        for payload in ({"op": "latch", "id": "n1", "reason": "first"}, {"op": "latch", "id": "n1", "reason": "second"},
                        {"op": "latch", "clear": True}, {"op": "clear"}, {"op": "unlatch"}):  # fmt: skip
            _raw(live, payload)
        assert live.engine.latch_state() == (True, "first")
        assert json.loads((state_dir() / "latch.json").read_text())["reason"] == "first"


def test_held_stray_keys_never_answer_a_confirm_that_was_not_drawn_yet():
    rig = bound_rig()
    request = rig.engine.request_confirm(4711, "go?", "t", 60.0)
    assert request is not None
    handler = KeyHandler(rig.engine)
    handler.handle("y")
    assert not request.done
    _ = time
