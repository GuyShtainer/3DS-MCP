"""The guard over a real Unix socket and loopback UDP, with a real 60 Hz ticker thread."""

import inspect
import json
import os
import re
import signal
import socket
import stat
import threading
import time

import pytest

from threeds_mcp import guardclient
from threeds_mcp.guard import (
    GuardEngine,
    GuardServer,
    install_signal_handlers,
    make_udp_sender,
    run_guard,
)
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import Step, press


class LiveGuard:
    """Engine + socket server + ticker thread + UDP sender aimed at a loopback receiver."""

    def __init__(self, receiver, path, phase0=False):
        send, self.udp = make_udp_sender("127.0.0.1", receiver.port)
        self.engine = GuardEngine(send, host="127.0.0.1", phase0=phase0)
        self.server = GuardServer(self.engine, path)
        self.stop = threading.Event()
        self.ticker = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        deadline = time.monotonic()
        while not self.stop.is_set():
            self.engine.tick()
            deadline += 1 / 60
            time.sleep(max(0.0, deadline - time.monotonic()))

    def __enter__(self):
        self.server.start()
        self.ticker.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.ticker.join(2)
        self.server.close()
        self.udp.close()


@pytest.fixture
def live(udp_receiver, isolated_env):
    with LiveGuard(udp_receiver, isolated_env / "st" / "g.sock", phase0=True) as guard:  # Phase 0 plays (no hello)
        yield guard


def raw_request(path, payload: bytes, expect_reply=True):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(str(path))
        sock.sendall(payload)
        return json.loads(sock.recv(65536)) if expect_reply else None


def wait_until(predicate, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return False


def test_socket_is_mode_0600(live):
    mode = stat.S_IMODE(os.stat(live.server.path).st_mode)
    assert mode == 0o600


def test_status_over_the_client(live):
    reply = guardclient.status()
    assert reply["ok"] and reply["reachable"] and "host" not in reply and "127.0.0.1" not in str(reply)
    assert reply["lease_s"] is None and reply["playing"] is False


def test_play_without_a_lease_is_refused_and_silent(live, udp_receiver):
    result = guardclient.play(press("A"))
    assert (result.ok, result.error) == (False, "no lease")
    assert udp_receiver.drain(0.2) == []


def test_play_with_a_lease_sends_packets_ending_neutral(live, udp_receiver):
    live.engine.grant(1)
    script = [Step(("A",), 50), Step((), 34)]
    result = guardclient.play(script)
    assert result.ok and result.error == ""
    assert len(result.sent_ms) == 2 and result.sent_ms == sorted(result.sent_ms)
    assert result.anchor_wall > 0 and result.anchor_mono > 0
    packets = udp_receiver.drain(1.0, settle=0.6)  # the whole 2 s tail (250 ms apart)
    a, neutral = build_packet(["A"]), NEUTRAL_PACKET
    assert packets[:3] == [a] * 3 and packets[3:6] == [neutral] * 3
    assert len(packets) == 3 + 3 + 9 and set(packets[6:]) == {neutral}
    assert all(len(p) == 20 for p in packets)


def test_invalid_script_over_the_socket_is_refused_whole(live, udp_receiver):
    live.engine.grant(1)
    bad = {"op": "play", "script": [{"buttons": ["A"], "ms": 100}, {"buttons": ["POWER"], "ms": 100}]}
    reply = raw_request(live.server.path, json.dumps(bad).encode() + b"\n")
    assert reply["ok"] is False and "invalid script" in reply["error"]
    assert udp_receiver.drain(0.2) == []


def test_there_is_no_grant_operation(live):
    for op in ("grant", "lease", "set_lease", "end_lease", "quit"):
        reply = raw_request(live.server.path, json.dumps({"op": op, "minutes": 60}).encode() + b"\n")
        assert reply["ok"] is False and "unknown op" in reply["error"]
    assert live.engine.lease_remaining() is None
    assert raw_request(live.server.path, b"not json\n")["ok"] is False


def test_the_socket_operations_are_exactly_these():
    """The whole set, from the source (GUARD-APP-PLAN row 11): the guard app gives the socket no new power."""
    source = inspect.getsource(GuardServer._dispatch_checked)
    assert set(re.findall(r'op == "(\w+)"', source)) == {"status", "abort", "play", "hello", "confirm", "latch"}
    assert source.count("op ==") == 6 and "op in " not in source


def test_client_disconnect_mid_script_aborts_and_ends_neutral(live, udp_receiver):
    live.engine.grant(1)
    request = {"op": "play", "script": [{"buttons": ["A"], "ms": 2000}]}
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.connect(str(live.server.path))
    sock.sendall(json.dumps(request).encode() + b"\n")
    assert wait_until(lambda: live.engine.status()["playing"])
    time.sleep(0.1)
    sock.close()
    assert wait_until(lambda: not live.engine.status()["playing"])
    assert any("client disconnected" in a for a in live.engine.status()["last_actions"])
    packets = udp_receiver.drain(0.3)
    assert packets[-1] == NEUTRAL_PACKET
    assert build_packet(["A"]) in packets and len(packets) < 100  # far from 2 s of A


def test_abort_op_from_another_connection_ends_the_script(live, udp_receiver):
    live.engine.grant(1)
    results = []
    thread = threading.Thread(target=lambda: results.append(guardclient.play([Step(("A",), 2000)])))
    thread.start()
    assert wait_until(lambda: live.engine.status()["playing"])
    assert guardclient.abort()["ok"]
    thread.join(3)
    assert results[0].ok is False and results[0].error == "socket abort"
    assert udp_receiver.drain(0.2)[-1] == NEUTRAL_PACKET


def test_client_is_fail_closed_without_a_guard(isolated_env):
    assert guardclient.status()["reachable"] is False
    result = guardclient.play(press("A"))
    assert not result.ok and "unreachable" in result.error
    assert guardclient.abort()["ok"] is False
    assert not guardclient.play([Step(("POWER",), 100)]).ok  # refused client-side


def test_a_second_guard_is_refused_and_a_stale_socket_is_replaced(live, udp_receiver, isolated_env):
    other = GuardServer(live.engine, live.server.path)
    with pytest.raises(RuntimeError, match="already listening"):
        other.start()
    dead = isolated_env / "st" / "dead.sock"
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.bind(str(dead))
    sock.close()  # leaves a stale socket file behind
    replacement = GuardServer(live.engine, dead)
    replacement.start()
    replacement.close()


def test_sigterm_mid_script_sends_neutral_and_stops(udp_receiver):
    send, udp = make_udp_sender("127.0.0.1", udp_receiver.port)
    engine = GuardEngine(send)
    engine.grant(1)
    engine.start_play([Step(("A",), 2000)])
    for _ in range(5):
        engine.tick()
    stop = threading.Event()
    uninstall = install_signal_handlers(engine, stop)
    try:
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            stop.clear()
            engine.start_play([Step(("A",), 2000)])
            engine.tick()
            os.kill(os.getpid(), signum)
            assert wait_until(stop.is_set, 1.0)
            packets = udp_receiver.drain(0.3)
            assert packets[-3:] == [NEUTRAL_PACKET] * 3
            udp_receiver.packets.clear()
    finally:
        uninstall()
        udp.close()


def test_guard_refuses_to_run_without_a_terminal(isolated_env, capsys):
    class NotATty:
        def isatty(self):
            return False

    assert run_guard("127.0.0.1", 4950, isolated_env / "st" / "g.sock", NotATty()) == 2
    assert "terminal" in capsys.readouterr().err
    assert not (isolated_env / "st" / "g.sock").exists()


def test_tty_keys_read_single_keypresses_and_restore_the_terminal():
    import termios

    from threeds_mcp.guard import TtyKeys

    master, slave = os.openpty()
    try:
        stream = os.fdopen(slave, "r", closefd=False)
        before = termios.tcgetattr(slave)
        with TtyKeys(stream) as keys:
            assert termios.tcgetattr(slave)[3] & (termios.ECHO | termios.ICANON) == 0  # cbreak
            assert keys.poll(0.01) is None
            os.write(master, b"g")
            assert keys.poll(1.0) == "g"
        wanted = termios.ECHO | termios.ICANON  # the kernel may add PENDIN; compare what we change
        assert termios.tcgetattr(slave)[3] & wanted == before[3] & wanted == wanted
    finally:
        os.close(master)
        os.close(slave)


def test_close_closes_open_client_connections_and_unbinds(live):
    """A real shutdown must not leave a client thinking it is still connected (or bound)."""
    idle = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # connected, never said hello
    idle.connect(str(live.server.path))
    helloed = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    helloed.connect(str(live.server.path))
    helloed.sendall(json.dumps({"op": "hello", "pid": os.getpid(), "name": "t", "code": "c"}).encode() + b"\n")
    helloed.settimeout(3)
    assert json.loads(helloed.recv(65536))["ok"]
    assert wait_until(lambda: len(live.server._conns) == 2)
    live.server.close()
    for sock in (idle, helloed):
        sock.settimeout(3)
        assert sock.recv(65536) == b""  # EOF: the server closed it
        sock.close()
    assert wait_until(lambda: not live.server._clients and not live.server._conns)
