"""The keeper and the guard window: the step aside, the takeover, one message per park (brief UN-U1a-2b; UNATTENDED-PLAN 6.1
K7, K10).

Real sockets, real ticks and loopback receivers; the policy, the router, the consoles, the sleep clock and the command that
sends a message are fakes. Each test names the change that must turn it red.
"""

import json
import os
import sys
import threading
import time
from functools import partial
from types import SimpleNamespace

import pytest

from threeds_mcp import guard, guardclient
from threeds_mcp.config import guard_socket_path
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.unattended import windowlock
from threeds_mcp.unattended.notify import OSASCRIPT, notify_once
from threeds_mcp.unattended.park import read_park, write_park
from tests.conftest import UdpReceiver
from tests.test_guard_binding import hello
from tests.test_guard_server import LiveGuard, raw_request, wait_until
from tests.test_unattended_keeper import A_PACKET, HOSTS, Harness

LOCK_LINE = "a guard window holds the console"


class Window(Harness):
    """The keeper's harness with a fake ``run`` under the real ``notify_once``: ``told`` holds each message."""

    def __init__(self, tmp_path, capsys):
        super().__init__(tmp_path, capsys)
        self.told: list[str] = []

        def run(argv, **kwargs):
            if argv[0] == OSASCRIPT:  # one banner per notice
                self.told.append(argv[-1])
            return SimpleNamespace(returncode=0)

        self.parts.notify = partial(notify_once, run=run)

    @property
    def lock(self):
        return windowlock.lock_path(guard_socket_path())

    def start_waiting(self):
        """A keeper that does not serve yet, so there is no "serving" to wait for."""
        self.thread = threading.Thread(target=lambda: self.code.append(self.run()), daemon=True)
        self.thread.start()

    def open_window(self):
        fd = windowlock.take(self.lock)
        assert wait_until(lambda: not guard_socket_path().exists())
        return fd

    def close_window(self, fd):
        windowlock.release(fd)
        assert wait_until(lambda: guardclient.status().get("reachable") is True)  # the file is there before it listens

    def latch(self, ident, reason="made up"):
        """As a server writes it when it cannot ask the guard."""
        folder = self.world.folder(ident)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "latch.json").write_text(json.dumps({"reason": reason}), encoding="utf-8")

    def look(self):
        """Let the keeper's next look at the latches happen."""
        self.world.clock.advance(2)
        time.sleep(0.4)

    def park(self, ident):
        return read_park(self.world.folder(ident))


@pytest.fixture
def window(isolated_env, tmp_path, capsys):
    made = Window(tmp_path, capsys)
    yield made
    made.close()
    text = made.log()
    assert not any(host in text for host in HOSTS.values()), text
    assert "/" not in text and str(os.getpid()) not in text, text


# ---- the step aside (K7) ---------------------------------------------------------


def test_k7_the_window_takes_over(window):
    """Red when ``held`` is not read."""
    window.start()
    client = hello(guard_socket_path())
    window.clear()

    replies = []

    def long_play():
        try:
            replies.append(window.play(client, "o3", ms=2000))
            while "stall" in replies[-1].get("error", ""):  # a loaded machine: the tick was late, so ask again
                replies.append(window.play(client, "o3", ms=2000))
        except (OSError, ValueError):
            pass  # the connection may be shut before the reply

    playing = threading.Thread(target=long_play)
    playing.start()
    assert wait_until(lambda: A_PACKET in window.rx["o3"].drain(0.05)), replies
    fd = window.open_window()
    playing.join(5)
    for receiver in window.rx.values():
        assert receiver.drain(0.3)[-1] == NEUTRAL_PACKET
    window.clear()
    assert all(receiver.drain(0.2) == [] for receiver in window.rx.values())  # nothing while the window holds
    assert window.thread.is_alive() and not guard_socket_path().exists()
    window.close_window(fd)
    again = hello(guard_socket_path())
    assert window.play(again, "o3")["status"] == "done"
    assert window.end() == 0
    client.close()
    again.close()


def test_k7b_a_latch_cleared_in_the_window_is_gone_after_it(window):
    """Red when the old engine's latch is kept, or the park is not judged."""
    window.start()
    window.latch("n1")
    window.look()
    assert window.park("n1").reason == "latched_wait"
    fd = window.open_window()
    cleared = guard.GuardEngine(lambda packet: None, state=window.world.folder("n1"))
    assert cleared.clear_latch()  # what ``c`` does
    window.close_window(fd)
    assert wait_until(lambda: window.park("n1") is None)
    client = hello(guard_socket_path())
    assert window.play(client, "n1")["status"] == "done"
    window.latch("n1")  # it latches again: a new park and a new message
    window.look()
    assert window.park("n1").reason == "latched_wait" and len(window.told) == 2
    assert window.end() == 0
    client.close()


def test_k7c_a_latch_not_cleared_stays_and_is_not_told_again(window):
    """Red when the park or its mark is reset by the step aside."""
    window.start()
    window.latch("n1")
    window.look()
    since = window.park("n1").since
    fd = window.open_window()
    window.close_window(fd)
    window.look()
    window.look()
    client = hello(guard_socket_path())
    assert window.play(client, "n1")["ok"] is False
    record = window.park("n1")
    assert (record.reason, record.since, record.notified) == ("latched_wait", since, True)
    assert len(window.told) == 1
    assert window.end() == 0
    client.close()


def test_k7d_run_guard_takes_over_from_a_keeper(window, monkeypatch):
    """Red when ``run_guard`` exits 3 for every listener, or the keeper does not come back."""
    rx = UdpReceiver()
    master, slave = os.openpty()
    seen = []
    window.start()

    def press_q():
        def window_serves():
            reply = guardclient.status()
            return reply.get("reachable") is True and "mode" not in reply

        seen.append(wait_until(window_serves, 6))
        seen.append(windowlock.held(window.lock))
        deadline = time.monotonic() + 6
        while not done.wait(0.1) and time.monotonic() < deadline:
            os.write(master, b"q")
            try:
                os.read(master, 65536)  # the terminal's echo
            except OSError:
                pass

    done = threading.Event()
    os.set_blocking(master, False)
    presser = threading.Thread(target=press_q)
    try:
        with open(os.devnull, "w") as quiet:
            monkeypatch.setattr(sys, "stdout", quiet)
            presser.start()
            code = guard.run_guard("127.0.0.1", rx.port, guard_socket_path(), os.fdopen(slave, "r", closefd=False))
            done.set()
            presser.join(8)
    finally:
        done.set()
        os.close(master)
        os.close(slave)
    assert code == 0 and seen == [True, True]
    assert rx.drain(0.3)[0] == NEUTRAL_PACKET
    assert wait_until(lambda: guardclient.status().get("mode") == "unattended")
    assert not windowlock.held(window.lock) and window.log().count(LOCK_LINE) == 1
    assert window.end() == 0
    rx.sock.close()


def test_k7e_a_window_does_not_lock_out_a_window(window, monkeypatch):
    """Red when ``run_guard`` takes the lock before it knows that the listener is a keeper."""
    taken = []
    monkeypatch.setattr(windowlock, "take", lambda path: taken.append(path))
    first_rx, second_rx = UdpReceiver(), UdpReceiver()
    master, slave = os.openpty()
    try:
        with LiveGuard(first_rx, guard_socket_path()):
            stream = os.fdopen(slave, "r", closefd=False)
            assert guard.run_guard("127.0.0.1", second_rx.port, guard_socket_path(), stream) == 3
    finally:
        os.close(master)
        os.close(slave)
    assert taken == [] and second_rx.drain(0.2) == []
    window.capsys.readouterr()  # the window's own refusal names the socket path: not a keeper log line
    first_rx.sock.close()
    second_rx.sock.close()


def test_a_window_at_the_start_is_waited_for(window):
    """Red when a socket owned by a window ends the keeper."""
    first_rx = UdpReceiver()
    with LiveGuard(first_rx, guard_socket_path()):
        window.start_waiting()
        assert wait_until(lambda: "a guard window owns the socket" in window.log())
        time.sleep(1.3)  # one more try, which fails as well
        assert window.thread.is_alive()
        assert all(receiver.drain(0.1) == [] for receiver in window.rx.values())
    assert wait_until(lambda: "serving" in window.log())
    assert guardclient.status()["mode"] == "unattended"
    assert window.end() == 0
    first_rx.sock.close()


def test_a_lock_that_cannot_be_read_counts_as_held(window):
    """Red when ``held`` answers False on an error."""
    window.start()
    window.lock.mkdir()
    assert wait_until(lambda: not guard_socket_path().exists())
    time.sleep(0.3)
    assert window.thread.is_alive() and not guard_socket_path().exists()
    assert window.end() == 0 and LOCK_LINE in window.log()


# ---- the message (K10) -----------------------------------------------------------


def test_k10_a_latch_is_told_once(window):
    """Red when the mark is not read."""
    window.start()
    window.latch("o3")
    time.sleep(0.3)
    assert window.park("o3") is None and window.told == []  # not before the 2 s look
    window.look()
    window.look()
    assert window.park("o3").reason == "latched_wait" and window.park("n1") is None
    assert len(window.told) == 1 and "o3" in window.told[0]
    assert window.end() == 0


def test_a_park_written_by_a_server_is_told_once(window):
    """Red when only latches are looked at."""
    write_park(window.world.folder("n1"), "console_silent")
    window.start()
    window.look()
    window.look()
    assert window.park("n1").reason == "console_silent"
    assert len(window.told) == 1 and "console_silent" in window.told[0]
    assert window.end() == 0


# ---- the log ---------------------------------------------------------------------


def test_a_refusal_is_logged_once_by_its_code(window):
    """Red when the engine's actions are not logged, or a repeated refusal is logged again."""
    window.start()
    for _ in range(3):
        client = hello(guard_socket_path(), name="another program")
        client.reply["token"] = "0" * 32
        assert window.play(client, "n1")["ok"] is False
        client.close()
    assert wait_until(lambda: "refused play: unattended" in window.log())
    assert window.end() == 0
    text = window.log()
    assert text.count("refused hello: wrong_name") == 1 and text.count("refused play: unattended") == 1
