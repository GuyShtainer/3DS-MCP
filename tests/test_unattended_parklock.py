"""The lock of the park file (brief UN-U1a-2b, step 1). Each test names the change that must turn it red.

Every folder is a temp folder, every id is made up, and nothing is sent: ``run`` is a fake.
"""

import multiprocessing
import threading
import time
from types import SimpleNamespace

from threeds_mcp.unattended import notify, park
from threeds_mcp.unattended.park import clear_park, read_park, write_park

ROUNDS = 20
SENT = SimpleNamespace(returncode=0)


def in_thread(call):
    thread = threading.Thread(target=call, daemon=True)
    thread.start()
    return thread


def test_a_pause_never_replaces_a_freeze(tmp_path, monkeypatch):
    """Red when the lock leaves ``write_park``."""
    folder = tmp_path / "n1"
    write_park(folder, "latched_wait")
    between, go_on = threading.Event(), threading.Event()
    real = park.save_park

    def paused(directory, record):
        if record.reason == "recover_cap":
            between.set()
            go_on.wait(5)
        real(directory, record)

    monkeypatch.setattr(park, "save_park", paused)
    first = in_thread(lambda: write_park(folder, "recover_cap"))
    assert between.wait(5)
    second = in_thread(lambda: write_park(folder, "debugger_stopped"))
    second.join(0.3)
    waited = second.is_alive()
    go_on.set()
    first.join(5)
    second.join(5)
    assert read_park(folder).reason == "debugger_stopped" and waited


def _notify_child(folders, out, barrier):
    """One of two processes: tells about every park once, with a pause between the read and the save of the mark."""
    real = notify.save_park

    def slow(directory, record):
        time.sleep(0.02)
        real(directory, record)

    notify.save_park = slow

    def run(argv, **kwargs):
        with open(out, "a", encoding="utf-8") as handle:
            handle.write("sent\n")
        return SENT

    for folder in folders:
        barrier.wait(30)
        notify.notify_once(folder, "n1", [], run=run)


def test_one_message_from_two_processes(tmp_path):
    """Red when the lock leaves the mark."""
    folders = [tmp_path / f"round{number}" for number in range(ROUNDS)]
    for folder in folders:
        write_park(folder, "latched_wait")
    out = tmp_path / "sent.txt"
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(2)
    children = [context.Process(target=_notify_child, args=(folders, out, barrier)) for _ in range(2)]
    for child in children:
        child.start()
    for child in children:
        child.join(60)
    assert [child.exitcode for child in children] == [0, 0]
    assert len(out.read_text(encoding="utf-8").splitlines()) == ROUNDS


def test_the_park_is_free_while_the_message_is_sent(tmp_path):
    """Red when the lock spans the send."""
    folder = tmp_path / "n1"
    write_park(folder, "latched_wait")
    sending, finish = threading.Event(), threading.Event()

    def run(argv, **kwargs):
        sending.set()
        finish.wait(5)
        return SENT

    sender = in_thread(lambda: notify.notify_once(folder, "n1", [], run=run))
    assert sending.wait(5)
    writer = in_thread(lambda: write_park(folder, "debugger_stopped"))
    writer.join(2)
    returned = not writer.is_alive()
    finish.set()
    sender.join(5)
    writer.join(5)
    assert returned and read_park(folder).reason == "debugger_stopped"


def test_a_clear_takes_only_what_it_saw(tmp_path):
    """Red when ``only`` is ignored, or the marked copy of the same park counts as another one."""
    folder = tmp_path / "o3"
    old = write_park(folder, "latched_wait")
    write_park(folder, "debugger_stopped")
    assert clear_park(folder, only=old) is False
    assert read_park(folder).reason == "debugger_stopped"
    seen = read_park(folder)
    notify.notify_once(folder, "o3", [], run=lambda argv, **kwargs: SENT)
    assert clear_park(folder, only=seen) is True and read_park(folder) is None


def test_a_lock_that_cannot_be_taken_sends_once(tmp_path, monkeypatch):
    """Red when ``notify_once`` passes the lock's ``OSError`` on, or sends at every call."""
    folder = tmp_path / "n1"
    write_park(folder, "console_silent")
    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())

    def no_lock(directory):
        raise OSError("made up")

    monkeypatch.setattr(notify, "park_lock", no_lock)
    sent = []
    run = lambda argv, **kwargs: sent.append(argv) or SENT  # noqa: E731
    assert notify.notify_once(folder, "n1", [], run=run) is True
    assert notify.notify_once(folder, "n1", [], run=run) is False
    assert len(sent) == 1
