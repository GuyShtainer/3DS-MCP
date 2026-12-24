"""A latch that missed the disk, and a press that did not leave the Mac (brief UN-FA1; review UN-REVIEW-A B1, F1, F5, F7, F8).

The keeper runs over a real socket with loopback receivers. A latch write is made to fail by a folder in the place of its
temporary file, so the real write path fails. Every id, path and address is made up.
"""

import errno
import fcntl
import json
import os
import socket
import threading
import time

import pytest

from threeds_mcp import guardclient
from threeds_mcp.config import guard_socket_path
from threeds_mcp.guard import NOT_SENT_REASON, TAIL_DURATION_S, TICK_S, GuardEngine
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.script import Step
from threeds_mcp.unattended import windowlock
from threeds_mcp.unattended.keeper import RETRY_SEND_S, SLEPT_REASON, Keeper
from threeds_mcp.unattended.rules import GATEWAY_MAX_AGE_S
from tests.test_guard_binding import hello
from tests.test_guard_engine import FakeClock
from tests.test_guard_server import raw_request, wait_until
from tests.test_unattended_changes import Sleeper
from tests.test_unattended_keeper import A_PACKET
from tests.test_unattended_rules import HOSTS
from tests.test_unattended_window import Window


class Saved(Window):
    """The window harness, with latch writes that can be made to fail."""

    def block(self, ident):
        (self.world.folder(ident) / "latch.json.tmp").mkdir(parents=True)

    def unblock(self, ident):
        (self.world.folder(ident) / "latch.json.tmp").rmdir()

    def ask_latch(self, ident="n1", reason="made up"):
        request = {"op": "latch", "id": ident, "reason": reason}
        return raw_request(guard_socket_path(), json.dumps(request).encode() + b"\n")

    def record(self, ident):
        path = self.world.folder(ident) / "latch.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None

    def rebuilt(self, count):
        assert wait_until(lambda: self.log().count("keeper: serving") >= count), self.log()

    def refused_as_latched(self, ident):
        client = hello(guard_socket_path())
        reply = self.play(client, ident)
        client.close()
        assert reply["ok"] is False and reply["error"].startswith(("latched: ", "parked: latched_wait: ")), reply
        assert guardclient.status()["ids"][ident]["latched"] is True


@pytest.fixture
def saved(isolated_env, tmp_path, capsys):
    made = Saved(tmp_path, capsys)
    yield made
    made.close()
    text = made.log()
    assert not any(host in text for host in HOSTS.values()), text
    assert "/" not in text, text


# ---- B1: written again, and carried over ---------------------------------------------


def test_a_latch_that_missed_the_disk_is_written_at_the_next_look(saved):
    """Red without ``save_latches`` in ``_run``, or when the retry is a new event."""
    saved.start()
    saved.block("n1")
    assert saved.ask_latch() == {"ok": True, "persisted": False}
    assert saved.record("n1") is None
    first = saved.world.folder("n1") / "latch-history.jsonl"
    event = json.loads(first.read_text(encoding="utf-8").splitlines()[0])
    saved.unblock("n1")
    saved.look()
    record = saved.record("n1")
    assert record is not None and record["reason"] == "made up"
    assert (record["serial"], record["class"]) == (event["serial"], event["class"]) and event["serial"]
    assert saved.end() == 0


def test_a_latch_only_in_memory_outlives_the_window(saved):
    """Red when ``close`` does not take it or ``build`` does not set it again: the park goes and the press is played."""
    saved.start()
    saved.block("n1")
    saved.ask_latch()
    saved.look()
    saved.close_window(saved.open_window())
    saved.rebuilt(2)
    saved.refused_as_latched("n1")
    assert saved.end() == 0


def test_a_latch_only_in_memory_does_not_hold_back_a_new_console(saved):
    """Red when the engines made new forget the latch, or the rebuild still waits for the disk."""
    saved.world.consoles = {"n1": HOSTS["n1"]}
    saved.start()
    saved.block("n1")
    saved.ask_latch()
    saved.world.consoles = dict(HOSTS)
    saved.look()
    saved.rebuilt(2)
    saved.refused_as_latched("n1")
    client = hello(guard_socket_path())
    assert saved.play(client, "o3")["status"] == "done"
    client.close()
    assert saved.end() == 0


def test_a_console_that_leaves_and_comes_back_is_still_latched(saved):
    """Red when the reasons of an id that is not served are dropped at a build."""
    saved.start()
    saved.block("n1")
    saved.ask_latch()
    saved.world.consoles = {"o3": HOSTS["o3"]}
    saved.look()
    saved.rebuilt(2)
    saved.world.consoles = dict(HOSTS)
    saved.look()
    saved.rebuilt(3)
    saved.refused_as_latched("n1")
    assert saved.end() == 0


def test_a_later_close_does_not_write_back_a_latch_a_person_cleared(saved):
    """Red when ``close`` takes the same engines twice: the stop while a window is open would undo the person's clear."""
    saved.start()
    saved.latch("n1")
    saved.look()
    fd = saved.open_window()
    # The socket goes before ``close`` has made its last write; a person needs two keys, this test must wait for the end.
    assert wait_until(lambda: "stepped aside" in saved.log())
    (saved.world.folder("n1") / "latch.json").unlink()  # what the window's ``c`` then ``y`` removes
    assert saved.end() == 0
    assert saved.record("n1") is None
    windowlock.release(fd)


# ---- F5: one console's lock does not stop the others ----------------------------------


def test_a_held_latch_lock_does_not_stop_the_ticks_of_another_console(saved):
    """Red when a second reason waits for ``latch.lock`` as long as a server does (10 s), or is then not owed."""
    saved.start()
    client = hello(guard_socket_path())
    saved.ask_latch("n1", "first")
    fd = os.open(saved.world.folder("n1") / "latch.lock", os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)  # another process's lock: flock is per open file
    try:
        saved.clear()
        replies = []
        playing = threading.Thread(target=lambda: replies.append(saved.play(client, "o3", ms=300)))
        playing.start()
        assert wait_until(lambda: A_PACKET in saved.rx["o3"].drain(0.02))
        asking = threading.Thread(target=lambda: replies.append(saved.ask_latch("n1", "second")))
        asking.start()
        assert wait_until(lambda: NEUTRAL_PACKET in saved.rx["o3"].drain(0.02), 0.6)
        asking.join(5)
        playing.join(5)
        assert {"ok": True, "persisted": False} in replies
    finally:
        os.close(fd)
    saved.look()
    pending = json.loads((saved.world.folder("n1") / "latch-pending.json").read_text(encoding="utf-8"))
    assert [entry["text"] for entry in pending["reasons"]] == ["second"]
    client.close()
    assert saved.end() == 0


# ---- F1: a press that did not leave the Mac is not "done" ------------------------------


def test_a_play_on_a_dead_network_is_not_done_and_latches(saved):
    """Red when a failed send is not counted against the play, or the keeper does not latch that end."""
    saved.start()
    client = hello(guard_socket_path())
    saved.down.add("n1")
    reply = saved.play(client, "n1")
    assert (reply["ok"], reply["status"], reply["error"]) == (False, "aborted", NOT_SENT_REASON), reply
    assert wait_until(lambda: saved.record("n1") is not None)
    assert (saved.record("n1")["reason"], saved.record("n1")["class"]) == (NOT_SENT_REASON, "input")
    assert saved.record("o3") is None
    client.close()
    saved.down.clear()
    assert saved.end() == 0


def test_sends_blocked_in_a_press_bring_neutral_soon_after_the_network_is_back(saved):
    """Red when a held input waits ``RETRY_SEND_S`` for its neutral, as an idle console may."""
    saved.parts.sleep_clock = time.monotonic  # the retry is timed on it
    saved.start()
    client = hello(guard_socket_path())
    saved.clear()
    replies = []
    playing = threading.Thread(target=lambda: replies.append(saved.play(client, "o3", ms=2000)))
    playing.start()
    assert wait_until(lambda: A_PACKET in saved.rx["o3"].drain(0.02))
    saved.down.add("o3")
    playing.join(5)
    assert replies and replies[0]["status"] == "aborted", replies
    time.sleep(TAIL_DURATION_S + 0.5)  # the tail is over: only a retry can send now
    saved.clear()
    saved.down.clear()
    assert NEUTRAL_PACKET in saved.rx["o3"].drain(2.0)
    client.close()
    assert saved.end() == 0


@pytest.mark.parametrize(
    ("steps", "lost", "status", "tried"),
    [
        ([300], {5}, "done", 18),  # one packet inside a step: the same state goes out again
        ([100, 17, 100], {6, 7}, "aborted", 8),  # a step (two ticks, the shortest) of which nothing left
        ([300], {17}, "aborted", 18),  # the script's last packet
        ([300], set(range(5, 18)), "aborted", 12),  # failed for STALL_S: ended there, not at the step's end
    ],
    ids=["blip", "lost_step", "lost_last", "stalled"],
)
def test_the_guard_ends_a_play_as_aborted_when_its_packets_did_not_leave(tmp_path, steps, lost, status, tried):
    """The guard window's side (no rules, so no latch). Each case is red without its own clause of ``_not_sent``."""
    clock, asked = FakeClock(), []

    def send(packet):
        if packet != NEUTRAL_PACKET:
            asked.append(packet)
            if len(asked) - 1 in lost:
                raise OSError(errno.ENETDOWN, "made up")

    engine = GuardEngine(send, clock, state=tmp_path / "n1", phase0=True)
    engine.grant(5)
    play, error = engine.start_play([Step(("A",), ms) for ms in steps])
    assert play is not None, error
    for _ in range(40):
        engine.tick()
        clock.advance(TICK_S)
    assert (play.status, len(asked)) == (status, tried), play.reason
    assert engine.latch_state()[0] is False


def test_a_good_send_ends_the_retry(saved):
    """Red when ``failed_at`` stays after a send that worked: neutral would be asked for without end."""
    keeper = Keeper(guard_socket_path(), saved.parts)
    assert keeper.build()
    try:
        asked = []
        keeper.engine.member("n1").neutral_if_idle = lambda: asked.append("n1")
        watched = keeper._watched["n1"]
        saved.down.add("n1")
        with pytest.raises(OSError):
            watched(NEUTRAL_PACKET)
        saved.down.clear()
        watched(NEUTRAL_PACKET)
        saved.world.clock.advance(RETRY_SEND_S)
        keeper.retry_failed_sends()
        assert asked == []
    finally:
        keeper.close()


# ---- F7, F8, note 6: the keeper stays reachable, or ends ------------------------------


def test_one_accept_error_does_not_leave_the_keeper_deaf(saved, monkeypatch):
    """Red when any ``OSError`` of ``accept`` ends the socket thread."""
    saved.start()
    real, failed = socket.socket.accept, []

    def accept(sock):
        if sock.family == socket.AF_UNIX and not failed:
            failed.append(True)
            raise OSError(errno.EMFILE, "made up")
        return real(sock)

    monkeypatch.setattr(socket.socket, "accept", accept)
    assert wait_until(lambda: failed)
    assert guardclient.status().get("reachable") is True
    assert saved.end() == 0


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_a_dead_socket_thread_ends_the_keeper_with_neutral(saved, monkeypatch):
    """Red when the main loop does not look at the thread: the keeper would go on, deaf."""
    saved.start()
    saved.clear()

    def accept(sock):
        raise RuntimeError("made up")

    monkeypatch.setattr(socket.socket, "accept", accept)
    saved.thread.join(5)
    assert not saved.thread.is_alive() and saved.code == [1]
    assert saved.rx["n1"].drain(0.5)[-1] == NEUTRAL_PACKET
    assert "the socket thread ended" in saved.log()


def test_a_log_that_cannot_be_written_keeps_the_keeper_and_the_latch(saved, monkeypatch):
    """Red when ``log`` raises: the sleep's log line is written by the tick thread."""

    class Full:
        def write(self, _text):
            raise OSError(errno.ENOSPC, "made up")

        def flush(self):
            raise OSError(errno.ENOSPC, "made up")

    slept = [0.0]
    saved.parts.ticker_sleep_clock = lambda: time.monotonic() + slept[0]
    saved.start()
    client = hello(guard_socket_path())
    saved.clear()
    replies = []
    playing = threading.Thread(target=lambda: replies.append(saved.play(client, "n1", ms=2000)))
    playing.start()
    assert wait_until(lambda: A_PACKET in saved.rx["n1"].drain(0.02))
    with monkeypatch.context() as patched:
        patched.setattr("sys.stderr", Full())
        slept[0] = 60.0
        playing.join(5)
        time.sleep(0.3)
        assert saved.thread.is_alive()
        assert guardclient.status()["ids"]["n1"]["latched"] is True
    client.close()
    assert saved.end() == 0


def test_a_build_that_fails_after_a_window_is_tried_again(saved):
    """Red when the exception of ``build`` ends the keeper."""
    saved.start()
    good = saved.parts.consoles
    fd = saved.open_window()

    def broken():
        raise ValueError("made up")

    saved.parts.consoles = broken
    windowlock.release(fd)
    assert wait_until(lambda: "could not build (ValueError)" in saved.log())
    assert saved.thread.is_alive()
    saved.parts.consoles = good
    saved.rebuilt(2)
    assert saved.end() == 0


# ---- K8 and the router's age (review F10), note 5 -------------------------------------


@pytest.fixture
def sleeper(tmp_path):
    return Sleeper(tmp_path)


def test_a_sleep_latches_every_console_that_plays(sleeper):
    """Red when only the first playing console is latched."""
    sleeper.play("n1")
    sleeper.play("o3")
    sleeper.step()
    sleeper.step(asleep=60)
    assert sleeper.on_disk("n1") == sleeper.on_disk("o3") == SLEPT_REASON


def test_a_play_of_which_nothing_was_sent_is_aborted_and_not_latched(sleeper):
    """Red when ``next_tick`` is not asked: a false message to the owner."""
    play = sleeper.play("n1")
    sleeper.step(asleep=60)
    assert play.status == "aborted" and play.reason == SLEPT_REASON
    assert not sleeper.latched("n1") and sleeper.on_disk("n1") is None


def test_the_routers_age_is_counted_on_the_sleep_clock(saved):
    """Red when ``build`` gives the rules a clock that stands still in a sleep."""
    saved.parts.clock = FakeClock()
    keeper = Keeper(guard_socket_path(), saved.parts)
    assert keeper.build()
    try:
        keeper.rules.refresh_gateway()
        assert keeper.rules.judge("n1", HOSTS["n1"], play=True) == ""
        saved.world.clock.advance(GATEWAY_MAX_AGE_S + 1)
        assert keeper.rules.judge("n1", HOSTS["n1"], play=True).startswith("gateway_")
    finally:
        keeper.close()
