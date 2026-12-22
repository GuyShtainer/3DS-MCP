"""Clock time for the link tests that a loaded Mac cannot spend. ``link.Clock(200)`` counts every real moment 200 times, so a test
process that gets no CPU for 50 ms "waited" 10 s. ``WaitClock`` moves only when the code under test waits: by the length of a
``sleep``, and by one poll when a socket wait ended with nothing to read while the scripted console was idle, silent on purpose
(``Conn.hold``) or gone. While the console still works on an answer nothing is counted, for at most ``CAP_S`` real seconds in a row, so a
console that hangs still runs into the rule under test. A client that goes on for ever without a pause would stop this clock; past
``MAX_TURNS`` its test fails. All clocks of a test share one time line."""

from __future__ import annotations

import itertools
import select
import socket
import threading
import time
from threading import local
from typing import TYPE_CHECKING

import pytest

from threeds_mcp.link import client as link

if TYPE_CHECKING:
    from tests.link.scripted import ScriptedConsole

CAP_S = 20.0  # real seconds one unbroken wait for a busy scripted console stays uncounted
FAKE_SCALE = 2.0  # against the fakeconsole process nobody can see "busy": one clock second is 0.5 real seconds of patience
MAX_TURNS = 5000  # answers and sends with no move of the time line between them; the most any test needs is about 600
MAX_LOOKS = 5000  # looks at the clock with nothing between them; the most any test needs is about 10
CONSOLES: set[ScriptedConsole] = set()  # the open scripted consoles
_line = threading.Condition()
_now = [1000.0]
_numbers = itertools.count(1)
_move = [0]


def moved() -> None:
    """A scripted console did something (read, sent, accepted, began or ended a hold). Every move gets its own number, so whatever
    order two threads write in, a move after a look is never mistaken for the one seen."""
    _move[0] = next(_numbers)


def last_move() -> int:
    return _move[0]


def advance(seconds: float) -> None:
    """Move the time line on (a test may call it for time that passes outside the client)."""
    with _line:
        _now[0] += max(seconds, 0.0)
        _line.notify_all()


def line_now() -> float:
    return _now[0]


def wait_until(when: float, stop: threading.Event) -> None:
    """Block a console thread until the time line reaches ``when`` or ``stop`` is set."""
    with _line:
        while _now[0] < when and not stop.is_set():
            _line.wait(0.05)


def readable(sock: socket.socket, wait_ms: int = 0) -> bool:
    try:
        poll = select.poll()
        poll.register(sock, select.POLLIN)
        return bool(poll.poll(wait_ms))
    except (OSError, ValueError):  # closed
        return False


def wait_for_reply(client: link.LinkClient) -> None:
    """Until the reply sits unread in the socket: the console has then run and journalled the command (it answers after both)."""
    assert client._sock is not None and readable(client._sock, 30_000), "no reply in 30 s"  # noqa: SLF001


class _Seen(local):
    """What one thread saw at its last look: a move seen by one waiting thread must not be hidden from another."""

    move = -1
    busy_since: float | None = None
    line = -1.0
    turns = 0
    looks = 0


class WaitClock(link.Clock):
    def __init__(self, scale: float = 200.0) -> None:
        super().__init__(scale)
        self._seen = _Seen()

    def _spin(self, turns: int, looks: int) -> None:
        """Fail a client that goes on for ever without a pause: its clock would stand still and no deadline would come. Counted in
        steps, not in seconds, so the Mac's load cannot reach it."""
        seen = self._seen
        if seen.line != line_now():
            seen.line, seen.turns, seen.looks = line_now(), 0, 0
        seen.turns += turns
        seen.looks = seen.looks + looks if looks else 0
        if seen.turns > MAX_TURNS or seen.looks > MAX_LOOKS:
            seen.turns = seen.looks = 0
            pytest.fail("the client goes on without a pause: the test's clock has not moved for "
                        f"{MAX_TURNS} answers (or {MAX_LOOKS} looks at the clock)")

    def now(self) -> float:
        self._spin(0, 1)
        return line_now()

    def sleep(self, seconds: float) -> None:
        advance(seconds)
        time.sleep(min(max(seconds, 0.0) / self.scale, 0.02))  # let the other threads run

    def real(self, seconds: float) -> float:
        self._spin(1, 0)  # asked before every wait for the console
        return max(seconds, 0.0) / (self.scale if CONSOLES else FAKE_SCALE)

    def waited(self, seconds: float) -> None:
        self._spin(-1, 0)  # this wait brought no answer
        seen = self._seen
        busy = any(console.busy() for console in list(CONSOLES))  # before the move is read: a reply sent in between still shows as one
        move = last_move()
        if move != seen.move:  # a console did something during this wait: it was not silent, and the cap starts again
            seen.move, seen.busy_since = move, None
            return
        if busy:
            seen.busy_since = seen.busy_since or time.monotonic()
            if time.monotonic() - seen.busy_since < CAP_S:
                return
        else:
            seen.busy_since = None
        advance(seconds)
