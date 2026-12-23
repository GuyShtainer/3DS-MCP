"""A latch that missed the disk, and a press that did not leave the Mac (brief UN-FA1; review UN-REVIEW-A B1, F1, F5, F7, F8).

The keeper runs over a real socket with loopback receivers. A latch write is made to fail by a folder in the place of its
temporary file, so the real write path fails. Every id, path and address is made up.
"""

import fcntl
import json
import os
import threading

import pytest

from threeds_mcp import guardclient
from threeds_mcp.config import guard_socket_path
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.unattended import windowlock
from tests.test_guard_binding import hello
from tests.test_guard_server import raw_request, wait_until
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
