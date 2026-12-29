"""Seats and waiting marks with real processes and real flocks (TOGGLES-PLAN, test rows 8 and 9: the seats module alone)."""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time

import pytest

from threeds_mcp.config import state_dir
from threeds_mcp.unattended import seats

pytestmark = pytest.mark.anyio

# Another chat: it does what each line says and answers with one line.
OTHER = """
import anyio, sys
from threeds_mcp.unattended import seats
print(seats.chat_id(), flush=True)
for line in sys.stdin:
    word, arg = line.split()
    if word == "take":
        print(anyio.run(seats.take, int(arg)) or "ok", flush=True)
    else:
        getattr(seats, word)(*([] if arg == "-" else [arg]))
        print("ok", flush=True)
"""


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def _no_seat_left():
    yield
    seats.leave()


class Chat:
    def __init__(self) -> None:
        self.process = subprocess.Popen([sys.executable, "-c", OTHER], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True)  # fmt: skip
        self.chat = self.process.stdout.readline().strip()

    def do(self, word: str, arg: object = "-") -> str:
        self.process.stdin.write(f"{word} {arg}\n")
        self.process.stdin.flush()
        return self.process.stdout.readline().strip()

    def kill(self) -> None:
        self.process.kill()
        self.process.wait()


@pytest.fixture
def chats():
    started: list[Chat] = []

    def start() -> Chat:
        started.append(Chat())
        return started[-1]

    yield start
    for chat in started:
        chat.kill()


def ids() -> list[str]:
    return [seat["chat"] for seat in seats.seats()]


async def test_a_seat_holds_what_section_1_says_and_is_left():
    assert await seats.take(0) == ""
    seats.note(consoles=["n1"], running="a folder copy")
    [seat] = seats.seats()
    assert set(seat) == {"v", "chat", "pid", "opened", "since", "last", "consoles", "open"}
    assert (seat["chat"], seat["pid"], seat["consoles"], seat["open"]) == (
        seats.chat_id(), os.getpid(), ["n1"], "a folder copy")
    assert len(seats.chat_id()) == 8 and seat["opened"] == seats.opened()
    path = state_dir() / "seats" / f"{seats.chat_id()}.json"
    assert path.stat().st_mode & 0o777 == 0o600
    before = seat["last"]
    time.sleep(0.01)
    assert await seats.take(1) == "" and seats.seats()[0]["last"] > before and ids() == [seats.chat_id()]
    seats.leave()
    assert seats.seats() == [] and not path.exists()


async def test_the_first_comers_keep_the_seats(chats):
    first = chats()
    assert first.do("take", 2) == "ok"
    assert await seats.take(2) == ""
    third = chats()
    assert third.do("take", 2) == "limit" and ids() == [first.chat, seats.chat_id()]
    assert await seats.take(1) == "limit"  # lowered: the newer is refused and keeps its place
    assert first.do("take", 1) == "ok"
    first.kill()
    assert ids() == [seats.chat_id()] and await seats.take(1) == ""


async def test_a_file_nobody_holds_is_no_seat_even_with_a_live_pid():
    folder = state_dir() / "seats"
    folder.mkdir(parents=True)
    (folder / "deadbeef.json").write_text(json.dumps({"v": 1, "chat": "deadbeef", "pid": os.getppid(), "since": 1.0}))
    assert seats.seats() == []
    assert await seats.take(1) == "" and not (folder / "deadbeef.json").exists()


async def test_a_busy_seats_lock_is_a_refusal_after_half_a_second():
    state_dir().mkdir(parents=True, exist_ok=True)
    fd = os.open(state_dir() / "seats.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        began = time.monotonic()
        assert await seats.take(0) == "limit"
        assert 0.4 < time.monotonic() - began < 3
    finally:
        os.close(fd)


async def test_a_lock_without_a_seat_is_an_older_server_and_counts_as_one(chats):
    other = chats()  # any live process
    held = []
    for folder, extra in ((state_dir(), {}), (state_dir() / "consoles" / "n2", {})):
        folder.mkdir(parents=True, exist_ok=True)
        fd = os.open(folder / "console.lock", os.O_RDWR | os.O_CREAT, 0o600)
        os.write(fd, json.dumps({"pid": other.process.pid, "since_wall": 5.0, **extra}).encode())
        fcntl.flock(fd, fcntl.LOCK_EX)
        held.append(fd)
    try:
        [old] = seats.seats()
        assert (old["chat"], old["old"], old["pid"], sorted(old["consoles"])) == ("", True, other.process.pid, ["n1", "n2"])
        assert await seats.take(1) == "limit"
        record = json.dumps({"pid": other.process.pid, "since_wall": 5.0, "seats": 1}).encode()
        for fd in held:  # a server that knows seats, holding a lock for a free tool: not counted
            os.ftruncate(fd, 0)
            os.pwrite(fd, record, 0)
        assert seats.seats() == []
    finally:
        for fd in held:
            os.close(fd)
    assert seats.seats() == []


async def test_waiting_marks_oldest_first_and_only_while_fresh(chats, monkeypatch):
    other = chats()
    assert seats.next_waiting("n1") is None
    other.do("wait_mark", "n1")
    seats.wait_mark("n1")
    mark = seats.next_waiting("n1")
    assert mark["chat"] == other.chat and set(mark) == {"v", "chat", "opened", "pid", "console", "first", "last"}
    assert seats.next_waiting("n2") is None
    other.do("wait_mark", "n1")  # calling again keeps its place
    assert seats.next_waiting("n1")["first"] == mark["first"]
    other.do("clear_mark", "n1")
    assert seats.next_waiting("n1")["chat"] == seats.chat_id()
    other.do("wait_mark", "n1")
    assert seats.next_waiting("n1")["chat"] == seats.chat_id()  # it queues behind
    real = time.time
    monkeypatch.setattr(seats.time, "time", lambda: real() + seats.FRESH_S + 1)
    assert seats.next_waiting("n1") is None


async def test_a_dead_or_leaving_chat_waits_no_more(chats):
    dead, leaving = chats(), chats()
    dead.do("wait_mark", "n1")
    leaving.do("wait_mark", "n1")
    dead.kill()
    assert seats.next_waiting("n1")["chat"] == leaving.chat
    leaving.do("leave")
    assert seats.next_waiting("n1") is None
