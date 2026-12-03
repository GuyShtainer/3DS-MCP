"""Regressions for the lane B pre-review (F1-F10, M1-M5 and the minor findings)."""

import json
import os
import random
import signal
import socket
import subprocess
import sys
import threading
import fcntl
import struct
import termios
import time
from pathlib import Path

import pytest

from tests.conftest import UdpReceiver
from tests.test_guard_engine import A_PACKET, Rig, leased
from tests.test_guard_server import LiveGuard, raw_request, wait_until
from threeds_mcp import guard, guardclient
from threeds_mcp.cli import main, send_neutral
from threeds_mcp.config import (
    ConfigError,
    ConsoleConfig,
    ir_port,
    read_console_config,
    validate_host,
    write_console_config,
)
from threeds_mcp.guard import TICK_S, GuardEngine, KeyHandler, Ticker, run_loop
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet, pack_words
from threeds_mcp.script import (
    ScriptError,
    Step,
    script_from_json,
    ticks_for,
    validate_script,
)

REPO = Path(__file__).resolve().parent.parent


class SignalDict(dict):
    """step_starts whose lookup fires a 'signal' between reading the play and sending."""

    hook = None

    def __contains__(self, key):
        if SignalDict.hook:
            hook, SignalDict.hook = SignalDict.hook, None
            hook()
        return super().__contains__(key)


@pytest.fixture
def live(udp_receiver, isolated_env):
    with LiveGuard(udp_receiver, isolated_env / "st" / "g.sock") as guard_:
        yield guard_


# --- M1 (F1, F2) -------------------------------------------------------------------


def test_F1_signal_inside_tick_never_leaves_a_non_neutral_packet_last():
    rig = leased(Rig())
    rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(3)
    play = rig.engine._play
    play.step_starts = SignalDict(play.step_starts)
    SignalDict.hook = rig.engine.shutdown_neutral  # what a signal handler does mid-tick
    rig.tick()
    assert rig.packets()[-1] == NEUTRAL_PACKET
    rig.tick(50)
    assert rig.packets()[-1] == NEUTRAL_PACKET and A_PACKET not in rig.packets()[3:]


def test_F2_a_signal_on_the_last_tick_keeps_the_status_aborted():
    rig = leased(Rig())
    play, _ = rig.engine.start_play([Step(("A",), 17)])  # 2 ticks
    rig.tick(1)
    play.step_starts = SignalDict(play.step_starts)
    SignalDict.hook = rig.engine.shutdown_neutral
    rig.tick()
    assert play.status == "aborted"
    assert rig.engine.play_outcome(play).ok is False


def test_M1_closed_flag_alone_stops_all_play_packets_and_the_tick_sends_neutral():
    rig = leased(Rig())
    rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(3)
    rig.engine.close()  # a signal handler that could not take the lock only sets this
    rig.tick()
    assert rig.packets()[-3:] == [NEUTRAL_PACKET] * 3
    count = len(rig.sent)
    rig.tick(100)
    assert len(rig.sent) == count  # and then silence
    assert rig.engine.start_play([Step(("A",), 100)])[0] is None  # closed guard plays nothing


def test_M1_finish_never_overwrites_a_terminal_status():
    rig = leased(Rig())
    play, _ = rig.engine.start_play([Step(("A",), 2000)])
    rig.tick()
    rig.engine.abort("x")
    rig.engine._finish(play, "done")
    assert play.status == "aborted"


# --- M2 ----------------------------------------------------------------------------


def test_M2_ticker_watchdog_aborts_a_late_tick_while_playing():
    rig = leased(Rig())
    ticker = Ticker(rig.engine, rig.clock)
    rig.engine.start_play([Step(("A",), 2000)])
    for _ in range(5):
        rig.clock.advance()
        ticker.step(rig.clock())
    assert rig.packets()[-1] == A_PACKET
    rig.clock.advance(0.15)  # the tick thread was stalled for 150 ms
    ticker.step(rig.clock())
    assert rig.packets()[-1] == NEUTRAL_PACKET
    assert A_PACKET not in rig.packets()[5:]
    assert any("stall" in a for a in rig.engine.status()["last_actions"])


def test_M2_ticker_tolerates_ordinary_jitter():
    rig = leased(Rig())
    ticker = Ticker(rig.engine, rig.clock)
    rig.engine.start_play([Step(("A",), 1000)])
    for index in range(30):
        rig.clock.advance(0.08 if index == 10 else TICK_S)  # one 80 ms hiccup, under the watchdog
        ticker.step(rig.clock())
    assert len(rig.sent) == 30 and all(p == A_PACKET for p in rig.packets())


def test_M2_a_blocked_terminal_does_not_stop_the_ticks(udp_receiver):
    """draw() blocks for 0.6 s in the key thread; the tick thread keeps the 60 Hz stream."""
    send, udp = guard.make_udp_sender("127.0.0.1", udp_receiver.port)
    engine = GuardEngine(send)
    engine.grant(1)
    stop = threading.Event()
    ticker = Ticker(engine)
    thread = threading.Thread(target=ticker.run, args=(stop,))
    thread.start()
    handler = KeyHandler(engine)
    keys = type("K", (), {"poll": lambda self, t: (time.sleep(min(t, 0.01)), None)[1]})()
    blocked = threading.Event()

    def draw():
        blocked.set()
        time.sleep(0.6)

    loop = threading.Thread(target=run_loop, args=(engine, handler, keys, stop), kwargs={"draw": draw})
    loop.start()
    assert blocked.wait(1)
    play, _ = engine.start_play([Step(("A",), 400)])
    assert play.finished.wait(3) and play.status == "done"
    stop.set()
    thread.join(2)
    loop.join(2)
    engine.shutdown_neutral()
    udp.close()
    packets = udp_receiver.drain(0.3)
    assert packets.count(build_packet(["A"])) == ticks_for(400)
    assert packets[-1] == NEUTRAL_PACKET


def test_M2_sigtstp_sends_neutral_before_suspending_and_aborts_on_resume():
    rig = leased(Rig())
    rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(3)
    assert rig.engine.lease_remaining() is not None
    log = []
    stop = threading.Event()
    uninstall = guard.install_signal_handlers(
        rig.engine, stop, suspend=lambda: log.append(("suspend", len(rig.sent), rig.packets()[-1])),
        on_resume=lambda: log.append("redraw"),
    )
    try:
        os.kill(os.getpid(), signal.SIGTSTP)  # handled; the real suspend is injected
        assert wait_until(lambda: len(log) >= 2, 1.0)
    finally:
        uninstall()
    assert log[0][0] == "suspend" and log[0][2] == NEUTRAL_PACKET  # neutral BEFORE stopping
    assert log[-1] == "redraw" and not stop.is_set()
    assert rig.engine.lease_remaining() is None  # resuming needs a fresh grant
    assert rig.engine.status()["playing"] is False


def test_M2_ctrl_s_cannot_pause_output_under_cbreak():
    import termios

    from threeds_mcp.guard import TtyKeys

    master, slave = os.openpty()
    try:
        with TtyKeys(os.fdopen(slave, "r", closefd=False)):
            assert termios.tcgetattr(slave)[0] & termios.IXON == 0
    finally:
        os.close(master)
        os.close(slave)


# --- M3 ----------------------------------------------------------------------------


def test_F3_neutral_goes_out_on_the_very_next_tick_under_jitter():
    rig = leased(Rig())
    rig.engine.start_play([Step(("A",), 17)])
    rig.tick(1)
    rig.clock.advance(TICK_S + 0.004)  # the last script tick runs 4 ms late
    rig.engine.tick()
    rig.clock.advance(TICK_S - 0.004)  # the next tick is back on the schedule
    rig.engine.tick()
    assert rig.packets()[-1] == NEUTRAL_PACKET


def test_M3_tail_shape_survives_jitter_and_a_stall_does_not_burst():
    rig = leased(Rig())
    rig.engine.start_play([Step(("A",), 17)])
    rng = random.Random(3)
    for _ in range(2):
        rig.clock.advance(TICK_S + rng.uniform(-0.004, 0.006))
        rig.engine.tick()
    rig.clock.advance(1.0)  # a stall in the middle of the tail
    rig.engine.tick()
    sent = len(rig.sent)
    rig.engine.tick()  # same instant: no burst
    assert len(rig.sent) == sent
    for _ in range(400):
        rig.clock.advance(TICK_S + rng.uniform(-0.004, 0.006))
        rig.engine.tick()
    neutrals = [p for p in rig.packets() if p == NEUTRAL_PACKET]
    assert 2 <= len(neutrals) <= 12  # bounded, never an unbounded stream


# --- M4 ----------------------------------------------------------------------------


def test_M4_second_guard_sends_nothing_and_exits_cleanly(live, isolated_env, capsys):
    second_rx = UdpReceiver()
    master, slave = os.openpty()
    try:
        stream = os.fdopen(slave, "r", closefd=False)
        code = guard.run_guard("127.0.0.1", second_rx.port, live.server.path, stream)
    finally:
        os.close(master)
        os.close(slave)
    err = capsys.readouterr().err
    assert code == 3 and "already" in err and "Traceback" not in err
    assert second_rx.drain(0.2) == []  # not even a start neutral
    second_rx.sock.close()


def test_M4_the_socket_is_claimed_before_any_packet_is_sent():
    import inspect

    src = inspect.getsource(guard.run_guard)
    assert src.index("server.start()") < src.index("neutral_burst()")


# --- M5 ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad",
    [
        {"buttons": [], "ms": 100, "cpad": [10**400, 0]},
        {"buttons": [], "ms": 100, "cstick": [0, -(10**400)]},
        {"buttons": ["TOUCH"], "ms": 100, "touch": [10**400, 1]},
        {"buttons": ["TOUCH"], "ms": 100, "touch": [1.5, 2]},
        {"buttons": [], "ms": 100, "cpad": [float("nan"), 0]},
        {"buttons": [], "ms": 10**400},
        {"buttons": [["A"]], "ms": 100},
        {"buttons": [], "ms": 100, "touch": [[1], [2]]},
    ],
)
def test_F4_hostile_values_are_scripterrors_not_other_exceptions(bad):
    with pytest.raises(ScriptError):
        script_from_json([bad])


def test_F4b_float_touch_in_a_hand_built_step_is_a_scripterror():
    with pytest.raises(ScriptError):
        validate_script([Step(("TOUCH",), 100, touch=(1.5, 2.5))])
    with pytest.raises(ScriptError):
        validate_script([Step("A", 100)])  # a str is not a tuple of names
    with pytest.raises(ScriptError):
        validate_script([Step((), 100, cpad=(10**400, 0))])


def test_M5_a_script_with_too_many_steps_is_refused_before_building_steps():
    with pytest.raises(ScriptError):
        script_from_json([{"buttons": [], "ms": 17}] * 100_000)


def test_F5_overflow_over_the_socket_gets_an_error_reply(live):
    live.engine.grant(1)
    req = {"op": "play", "script": [{"buttons": [], "ms": 100, "cpad": [10**400, 0]}]}
    reply = raw_request(live.server.path, json.dumps(req).encode() + b"\n")
    assert reply["ok"] is False and "error" in reply


def test_F5b_deep_nesting_gets_an_error_reply_and_the_server_survives(live):
    for payload in (b"[" * 100_000 + b"\n", b'{"op":"play","script":' + b"[" * 5000 + b"\n"):
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(3)
            sock.connect(str(live.server.path))
            sock.sendall(payload)
            assert json.loads(sock.recv(65536))["ok"] is False
    assert guardclient.status()["reachable"]


def test_M5_oversized_request_is_refused(live):
    with socket.socket(socket.AF_UNIX) as sock:
        sock.settimeout(5)
        sock.connect(str(live.server.path))
        try:
            sock.sendall(b"x" * (guard.MAX_REQUEST_BYTES + 100))
        except OSError:
            pass
        assert json.loads(sock.recv(65536))["ok"] is False


def test_M5_any_unexpected_exception_in_dispatch_is_an_error_reply(live, monkeypatch):
    def boom(_script):
        raise ZeroDivisionError("boom")

    monkeypatch.setattr(guard, "script_from_json", boom)
    reply = raw_request(live.server.path, b'{"op":"play","script":[]}\n')
    assert reply["ok"] is False and "internal" in reply["error"]
    assert guardclient.status()["reachable"]


# --- F6 fuzz, F7 (M4), F8-F10 and minors ------------------------------------------


def test_F6_fuzz_packets_never_set_power_or_out_of_range_bits():
    from threeds_mcp.buttons import BUTTONS

    rnd = random.Random(1)
    for _ in range(5000):
        names = rnd.sample(BUTTONS, rnd.randint(0, 8))
        touch = (rnd.randint(-50, 400), rnd.randint(-50, 300)) if ("TOUCH" in names or rnd.random() < 0.3) else None

        def axis():
            return (rnd.uniform(-1, 1), rnd.uniform(-1, 1)) if rnd.random() < 0.5 else None

        packet = build_packet(names, touch, axis(), axis())
        pad, tch, cpad, ir, special = (int.from_bytes(packet[i : i + 4], "little") for i in range(0, 20, 4))
        assert special in (0, 1) and pad & ~0xFFF == 0 and tch >> 26 == 0 and cpad >> 24 == 0
        assert ir & 0xFF == 0x81 and (ir >> 8) & 0xFF & ~6 == 0


def test_pack_words_rejects_every_special_bit_but_home():
    for special in (2, 4, 6, 0x80000000, 3):
        with pytest.raises(ValueError):
            pack_words(0xFFF, 0, 0, 0, special)
    pack_words(0xFFF, 0x02000000, 0x007FF7FF, 0x80800081, 1)


@pytest.mark.parametrize("host", ["::1", "::", "fe80::1", "0.0.0.0", "224.0.0.1", "255.255.255.255", "1.2.3", "", "x"])
def test_F8_only_unicast_ipv4_hosts_are_accepted(host):
    with pytest.raises(ConfigError):
        validate_host(host)


def test_F8_loopback_needs_the_explicit_test_env(monkeypatch):
    validate_host("127.0.0.1")  # conftest sets the test env
    monkeypatch.delenv("THREEDS_MCP_ALLOW_LOOPBACK")
    with pytest.raises(ConfigError):
        validate_host("127.0.0.1")
    assert validate_host("203.0.113.9") == "203.0.113.9"


def test_F8_cli_prints_oserror_instead_of_a_traceback(monkeypatch, capsys):
    monkeypatch.setattr("threeds_mcp.cli.send_neutral", lambda *a: (_ for _ in ()).throw(OSError("down")))
    assert main(["--host", "127.0.0.1", "neutral"]) == 1
    assert "down" in capsys.readouterr().err


def test_F9_setup_keeps_a_customised_combo_and_denylist():
    write_console_config(ConsoleConfig("127.0.0.1", combo="R+X", denylist="d.txt"))
    assert main(["setup", "--host", "127.0.0.1"]) == 0
    cfg = read_console_config()
    assert (cfg.combo, cfg.denylist) == ("R+X", "d.txt")


def test_F10_total_play_time_is_bounded_in_ticks_too():
    steps = [Step((), 17)] * 588  # 9996 ms but 1176 ticks (19.6 s)
    with pytest.raises(ScriptError):
        validate_script(steps)
    validate_script([Step((), 100)] * 100)  # 600 ticks: fine


def test_ir_port_override_only_for_loopback_hosts(monkeypatch):
    monkeypatch.setenv("THREEDS_MCP_IR_PORT", "5555")
    assert ir_port("127.0.0.1") == 5555
    assert ir_port("203.0.113.9") == 4950


def test_state_dir_is_created_0700(isolated_env, udp_receiver):
    path = isolated_env / "newstate" / "sub" / "g.sock"
    server = guard.GuardServer(GuardEngine(lambda p: None), path)
    server.start()
    try:
        assert (path.parent.stat().st_mode & 0o777) == 0o700
    finally:
        server.close()


def test_the_fence_records_violations_from_any_thread(fence_violations):
    def worker():
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
                sock.sendto(b"x", ("203.0.113.9", 4950))
        except Exception:
            pass  # a thread swallows its own exceptions; the fence must still remember

    thread = threading.Thread(target=worker)
    thread.start()
    thread.join()
    assert len(fence_violations) == 1
    fence_violations.clear()  # expected here; the teardown check would otherwise fail


def test_the_banner_is_honest_about_the_lease_boundary():
    assert "keypress on a TTY" in guard.BANNER or "keypress on a TTY" in guard.__doc__


# --- run_guard end to end under a pty ----------------------------------------------


class PtyGuard:
    """A real ``python -m threeds_mcp guard`` child on a pty, aimed at a loopback receiver."""

    def __init__(self, receiver, isolated_env, drain=True):
        self.master, slave = os.openpty()
        fcntl.ioctl(self.master, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))  # a window with a size
        env = dict(os.environ, THREEDS_MCP_IR_PORT=str(receiver.port), PYTHONPATH=str(REPO))
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "threeds_mcp", "--host", "127.0.0.1", "guard", "--phase0"],
            stdin=slave, stdout=slave, stderr=slave, env=env, cwd=REPO, start_new_session=True,
        )  # fmt: skip
        os.close(slave)
        self.sock_path = Path(os.environ["THREEDS_MCP_GUARD_SOCK"])
        self._draining = threading.Event()
        if drain:
            self._draining.set()
        threading.Thread(target=self._drain, daemon=True).start()
        assert wait_until(self.sock_path.exists, 10.0), "guard did not start"
        time.sleep(0.2)

    def _drain(self):
        while True:
            if not self._draining.is_set():
                time.sleep(0.02)  # an undrained terminal: nobody reads the window
                if self.proc.poll() is not None:
                    return
                continue
            try:
                if not os.read(self.master, 65536):
                    return
            except OSError:
                return

    def type(self, text):
        for char in text:
            os.write(self.master, char.encode())
            time.sleep(0.05)

    def grant(self, minutes="5"):
        was = self._draining.is_set()
        self._draining.set()  # a prompt is answerable only once it was drawn: someone must read the window
        self.type("g" + minutes)
        time.sleep(0.6)  # the number must be drawn and on screen 300 ms before Enter counts
        self.type("\r")
        assert wait_until(lambda: (guardclient.status().get("lease_s") or 0) > 0, 3.0)
        if not was:
            self._draining.clear()  # now the terminal stops being read

    def close(self):
        if self.proc.poll() is None:
            self.proc.kill()
        self.proc.wait(5)
        os.close(self.master)


@pytest.fixture
def pty_guard(udp_receiver, isolated_env):
    guard_ = PtyGuard(udp_receiver, isolated_env)
    yield guard_
    guard_.close()


def test_run_guard_end_to_end_start_grant_play_quit(pty_guard, udp_receiver):
    first = udp_receiver.drain(0.3)
    assert first == [NEUTRAL_PACKET] * 3  # neutral on start
    pty_guard.grant()
    result = guardclient.play([Step(("A",), 100), Step((), 50)])
    assert result.ok and len(result.sent_ms) == 2
    pty_guard.type("q")
    assert pty_guard.proc.wait(5) == 0
    packets = udp_receiver.drain(0.5)
    assert build_packet(["A"]) in packets
    assert packets[-1] == NEUTRAL_PACKET and packets[-3:] == [NEUTRAL_PACKET] * 3
    assert not pty_guard.sock_path.exists()


def test_run_guard_without_the_key_there_is_no_lease(pty_guard):
    result = guardclient.play([Step(("A",), 100)])
    assert (result.ok, result.error) == (False, "no lease")


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT, signal.SIGHUP])
def test_run_guard_signal_mid_script_ends_neutral(pty_guard, udp_receiver, signum):
    pty_guard.grant()
    outcome = []
    thread = threading.Thread(target=lambda: outcome.append(guardclient.play([Step(("A",), 2000)])))
    thread.start()
    assert wait_until(lambda: guardclient.status().get("playing"), 3.0)
    time.sleep(0.2)
    pty_guard.proc.send_signal(signum)
    assert pty_guard.proc.wait(5) is not None
    thread.join(3)
    packets = udp_receiver.drain(0.5)
    assert build_packet(["A"]) in packets
    assert packets[-3:] == [NEUTRAL_PACKET] * 3
    assert not outcome or outcome[0].ok is False  # an aborted script is never reported ok


def test_run_guard_undrained_terminal_does_not_stall_the_script(udp_receiver, isolated_env):
    guard_ = PtyGuard(udp_receiver, isolated_env, drain=False)
    try:
        guard_.grant()
        result = guardclient.play([Step(("A",), 1500)])
        assert result.ok
        packets = udp_receiver.drain(0.5)
        assert packets.count(build_packet(["A"])) == ticks_for(1500)
    finally:
        guard_.close()


def test_play_from_a_client_that_already_left_sends_no_input():
    sent: list[bytes] = []
    engine = GuardEngine(sent.append)
    engine.grant(5)
    server = guard.GuardServer(engine, Path("/nonexistent/unused.sock"))  # _handle only
    real_start = engine.start_play

    def start_then_tick(steps):
        result = real_start(steps)
        engine.tick()
        return result

    engine.start_play = start_then_tick
    client, guard_end = socket.socketpair()
    client.sendall(json.dumps({"op": "play", "script": [{"buttons": ["A"], "ms": 100}]}).encode() + b"\n")
    client.close()
    worker = threading.Thread(target=server._handle, args=(guard_end,))
    worker.start()
    worker.join(2)
    assert build_packet(["A"]) not in sent
    assert sent and sent[-1] == NEUTRAL_PACKET


@pytest.mark.parametrize("combo", ["L+Y", "R+Y", "Y", "l+y", ["R", "Y"]])
def test_combo_safe_outside(combo):
    from threeds_mcp.config import validate_combo_for_outside

    assert validate_combo_for_outside(combo) is None


@pytest.mark.parametrize("combo", ["L+DOWN+SELECT", "L+R+Y", "L", "R", "A+Y", "", "L++Y", []])
def test_combo_unsafe_outside(combo):
    from threeds_mcp.config import validate_combo_for_outside

    assert isinstance(validate_combo_for_outside(combo), str)


def test_setup_default_is_rosalinas_combo():
    from threeds_mcp.config import DEFAULT_COMBO

    assert main(["setup", "--host", "127.0.0.1"]) == 0
    assert read_console_config().combo == DEFAULT_COMBO == "L+DOWN+SELECT"
