"""The clock of the link tests (``waitclock.py``): a wait counts only when the scripted console had nothing to say."""

import contextlib
import re
import socket
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.link import waitclock
from tests.link._shared import KEY
from tests.link.scripted import ScriptedConsole
from tests.link.waitclock import WaitClock, line_now
from threeds_mcp.link import client as link


class Console(ScriptedConsole):
    def __init__(self, script) -> None:
        super().__init__(KEY, script)

    def close(self) -> None:
        self.stop()


def open_client(console: ScriptedConsole) -> link.LinkClient:
    client = link.LinkClient("127.0.0.1", console.port, KEY, clock=WaitClock(), io_timeout=10.0)
    client.connect()
    return client


def test_a_console_that_works_slowly_costs_no_clock_time():
    """0.4 s of work at 200x was 80 clock s, eight times the 10 s silence limit: the wait must neither end nor count."""

    def script(conn):
        conn.read_frame()
        time.sleep(0.4)  # the console is busy (a loaded Mac), not silent on purpose
        conn.ok()

    with contextlib.closing(Console(script)) as console:
        client = open_client(console)
        began = line_now()
        client.ping()
        assert line_now() == began
        client.close()


def test_a_console_that_holds_its_answer_is_silent_for_the_clock():
    def script(conn):
        conn.read_frame()
        conn.hold(1000)

    with contextlib.closing(Console(script)) as console:
        client = open_client(console)
        began = line_now()
        with pytest.raises(link.LinkLost):
            client.ping()
        assert 10.0 <= line_now() - began < 13.0


def test_quick_answers_never_move_the_clock():
    """5 ms of work per answer: a wait that ends just as the answer goes out must not count (it did for about one ping in four)."""

    def script(conn):
        while True:
            conn.read_frame()
            time.sleep(0.005)
            conn.ok()

    with contextlib.closing(Console(script)) as console:
        client = open_client(console)
        began = line_now()
        for _ in range(300):
            client.ping()
        assert line_now() == began
        client.close()


class LateSocket:
    """The console's thread loses the CPU for 0.5 s right after it took the bytes from the socket."""

    def __init__(self, sock) -> None:
        self._sock = sock

    def recv(self, *args):
        data = self._sock.recv(*args)
        time.sleep(0.5)
        return data

    def __getattr__(self, name):
        return getattr(self._sock, name)


def test_a_console_that_loses_the_cpu_after_reading_is_not_silent():
    def script(conn):
        conn.sock = LateSocket(conn.sock)
        conn.read_frame()
        conn.ok()

    with contextlib.closing(Console(script)) as console:
        client = open_client(console)
        began = line_now()
        client.ping()
        assert line_now() == began
        client.close()


def test_a_console_that_hangs_runs_into_the_rule_after_the_cap(monkeypatch):
    """A stuck script (no ``hold``) is not waited for for ever: past ``CAP_S`` real seconds the silence counts."""
    monkeypatch.setattr(waitclock, "CAP_S", 3.0)
    free = threading.Event()

    def script(conn):
        conn.read_frame()
        free.wait(60)

    with contextlib.closing(Console(script)) as console:
        client = open_client(console)
        began = time.monotonic()
        try:
            with pytest.raises(link.LinkLost):
                client.ping()
        finally:
            free.set()
        assert time.monotonic() - began < 25  # one cap, not one cap per counted second (that is 33 s)


class Peer:
    """Stands in for a scripted console: the test says whether it is at work."""

    working = False

    def busy(self) -> bool:
        return self.working


@pytest.fixture
def peer(monkeypatch):
    stub = Peer()
    monkeypatch.setattr(waitclock, "CONSOLES", {stub})
    return stub


def cost(clock: WaitClock) -> float:
    began = line_now()
    clock.waited(1.0)
    return line_now() - began


def test_the_cap_starts_with_the_work_not_with_the_silence_before_it(monkeypatch, peer):
    """A long ``hold`` may take more real time than the cap; the console that then works again still has its whole cap."""
    monkeypatch.setattr(waitclock, "CAP_S", 5.0)
    clock, real = WaitClock(), [100.0]
    monkeypatch.setattr(waitclock, "time", SimpleNamespace(monotonic=lambda: real[0]))
    clock.waited(1.0)
    peer.working = True
    assert cost(clock) == 0.0
    peer.working = False
    assert cost(clock) == 1.0  # silent
    real[0] += 60.0
    peer.working = True  # the hold is over, its thread has had no CPU yet
    assert cost(clock) == 0.0
    real[0] += 4.0
    assert cost(clock) == 0.0
    real[0] += 2.0
    assert cost(clock) == 1.0 and cost(clock) == 1.0  # past the cap every wait counts, not one per cap


def test_a_move_seen_by_one_waiting_thread_still_counts_for_another(peer):
    clock, looks = WaitClock(), []
    cost(clock)
    both = [threading.Barrier(2) for _ in range(2)]

    def other():
        cost(clock)
        both[0].wait(10)
        both[1].wait(10)
        looks.append(cost(clock))

    thread = threading.Thread(target=other)
    thread.start()
    both[0].wait(10)
    waitclock.moved()
    assert cost(clock) == 0.0
    both[1].wait(10)
    thread.join(10)
    assert looks == [0.0]


class RefusingServer:
    """A listening socket whose ``accept`` fails."""

    def __init__(self, server) -> None:
        self._server = server

    def accept(self):
        raise OSError("refused")

    def __getattr__(self, name):
        return getattr(self._server, name)


def test_a_failed_accept_does_not_leave_the_console_at_work():
    with contextlib.closing(Console(lambda conn: None)) as console:
        console.server = RefusingServer(console.server)
        with socket.create_connection(("127.0.0.1", console.port), timeout=10):
            console._threads[0].join(10)
            assert not console._threads[0].is_alive() and not console.accepting


def test_a_client_that_asks_for_ever_without_a_pause_fails(monkeypatch):
    """The console answers at once and the client never sleeps, so no deadline can come: the clock says so instead of standing still."""
    monkeypatch.setattr(waitclock, "MAX_TURNS", 200)

    def script(conn):
        while True:
            conn.read_frame()
            conn.ok()

    with contextlib.closing(Console(script)) as console:
        client = open_client(console)
        with pytest.raises(pytest.fail.Exception, match="without a pause"):
            for _ in range(1000):
                client.ping()
        client.close()


def test_a_client_that_only_looks_at_the_clock_for_ever_fails(monkeypatch):
    monkeypatch.setattr(waitclock, "MAX_LOOKS", 200)
    clock = WaitClock()
    with pytest.raises(pytest.fail.Exception, match="without a pause"):
        for _ in range(1000):
            clock.now()


def test_no_link_test_runs_on_a_fast_real_clock():
    """``link.Clock(200)`` turns 50 ms without CPU into 10 clock s. Real time (no scale, or 1) is fine. The exceptions: test_m6b_fix's blocked
    send checks the arithmetic of ``Clock.real`` itself; test_au_flow (all ``real_time``) shares its time line with a fake console that is a
    process of its own, on real time."""
    root = Path(__file__).resolve().parents[1]
    fast = [f"{path.name}: {found}" for path in sorted(root.rglob("*.py")) if path.name not in {"test_waitclock.py", "waitclock.py"}
            for found in re.findall(r"\bClock\((?!\)|1(?:\.0)?\))[^)]*\)", path.read_text(encoding="utf-8"))]
    assert fast == ["test_au_flow.py: Clock(float(speed)", "test_au_flow.py: Clock(float(SPEED)", "test_m6b_fix.py: Clock(SCALE)"], \
        "use tests.link.waitclock.WaitClock"
