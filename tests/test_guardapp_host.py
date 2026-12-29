"""The guard app's host and its wait command (GUARD-APP-PLAN rows 10-14): real pipes, real Unix sockets, a loopback
console in a temporary state folder, and a ten-line stand-in for the cards."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from threeds_mcp import guardclient
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guardapp import host, waitcmd
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import Step
from threeds_mcp.unattended import windowlock

GRANTS = {"allow_120": 120, "allow_30": 30}


class StandIn:
    """The ten lines that stand for the cards: one card, whose yes-buttons grant through the engine."""

    def __init__(self, engine):
        self.engine, self.number, self.clicks, self.pad = engine, 1, [], ""

    def snapshot(self):
        buttons = [{"id": i, "yes": i in GRANTS} for i in (*GRANTS, "not_now", "again", "leave", "unlock")]
        return {"headline": "test", "note": self.pad, "card": {"id": self.number, "buttons": buttons}}

    def click(self, card, button):
        self.clicks.append(button)
        if button in GRANTS:
            self.engine.grant(GRANTS[button])
        return {"ok": True, "text": "done"}

    def stop(self):
        self.engine.abort("stop")
        self.engine.end_lease()
        return True, "STOPPED. Neutral was sent."

    def tick(self):
        self.pad = self.pad and str(time.monotonic()) * 500  # a test that fills the pipe sets ``pad``


class Awake:
    def __init__(self):
        self.ended = False

    def terminate(self):
        self.ended = True

    def wait(self):
        pass


class App:
    """The app's side: a host on two pipes, in a thread."""

    def __init__(self, receiver, read=True, **changes):
        self.cards, self.awake, self.lines, self.code = None, [], [], None
        to_host, self.to_host = os.pipe()
        self.from_host, from_host = os.pipe()
        self.fds = [to_host, self.to_host, self.from_host, from_host]
        self.stop = threading.Event()

        def make_cards(engine):
            self.cards = StandIn(engine)
            return self.cards

        def keep_awake():
            self.awake.append(Awake())
            return self.awake[-1]

        parts = host.HostParts(**{"cards": make_cards, "parent_ok": lambda: True, "keep_awake": keep_awake,
                                  "consoles": lambda: [("n1", "127.0.0.1", receiver.port, None)],
                                  "wanted": lambda: False, **changes})  # fmt: skip
        self.thread = threading.Thread(target=self._host, args=(parts, to_host, from_host), daemon=True)
        self.thread.start()
        self.pinging = True
        self.reader = threading.Thread(target=self._read, daemon=True)
        if read:
            self.reader.start()
        threading.Thread(target=self._ping, daemon=True).start()

    def _host(self, parts, in_fd, out_fd):
        self.code = host.main(parts, in_fd, out_fd, self.stop)

    def _read(self):
        buffer = b""
        try:
            while chunk := os.read(self.from_host, 65536):
                *done, buffer = (buffer + chunk).split(b"\n")
                self.lines += [json.loads(line) for line in done]
        except OSError:
            pass

    def _ping(self):
        while self.pinging and self.thread.is_alive():
            self.send(t="alive")
            time.sleep(0.1)

    def send(self, **message):
        try:
            os.write(self.to_host, json.dumps(message).encode() + b"\n")
        except OSError:
            pass

    def of(self, kind):
        return [line for line in list(self.lines) if line["t"] == kind]

    def card(self):
        states = self.of("state")
        return states[-1]["card"] if states else None

    def click(self, button, card=None):
        before = len(self.of("result"))
        self.send(t="click", card=self.card()["id"] if card is None else card, button=button)
        assert wait_until(lambda: len(self.of("result")) > before)
        return self.of("result")[-1]

    def end(self):
        self.pinging = False
        self.stop.set()
        self.thread.join(8)
        assert not self.thread.is_alive()
        for fd in self.fds:
            try:
                os.close(fd)
            except OSError:
                pass


def wait_until(predicate, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.005)
    return False


@pytest.fixture
def apps(udp_receiver, isolated_env):
    made = []

    def start(**changes):
        made.append(App(udp_receiver, **changes))
        return made[-1]

    yield start
    for app in made:
        app.end()


def claimed(app):
    assert wait_until(lambda: app.card() is not None)
    return app


def lease(app):
    return app.cards.engine.lease_remaining()


class Listener:
    """Another program on the guard socket: a terminal window, or with ``mode`` a keeper that steps aside for the window
    lock and removes its socket file."""

    def __init__(self, mode=None):
        self.reply = {"ok": True, **({"mode": mode} if mode else {})}
        self.mode, self.ops = mode, []
        self.path = guard_socket_path()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.bind(str(self.path))
        self.sock.listen(8)
        self.sock.settimeout(0.05)
        self.closing = threading.Event()
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.closing.is_set():
            if self.mode and windowlock.held(windowlock.lock_path(self.path)):
                break
            try:
                conn, _ = self.sock.accept()
            except TimeoutError:
                continue
            with conn:
                conn.settimeout(1)
                self.ops.append(json.loads(conn.recv(65536))["op"])
                conn.sendall(json.dumps(self.reply).encode() + b"\n")
        self.sock.close()
        Path(self.path).unlink(missing_ok=True)

    def close(self):
        self.closing.set()
        self.thread.join(2)


# --- row 10: the host's own wait ---------------------------------------------------


def test_a_yes_click_younger_than_a_second_is_refused_by_the_host(apps):
    app = claimed(apps())
    time.sleep(0.5)
    result = app.click("allow_30")
    assert (result["ok"], result["text"], result["card"], result["button"]) == (False, host.TOO_EARLY, 1, "allow_30")
    assert app.cards.clicks == [] and lease(app) is None
    assert app.click("not_now")["ok"]  # a no works at once
    assert app.click("allow_30", card=7) == {"t": "result", "card": 7, "button": "allow_30", "ok": False, "text": host.GONE_CARD}
    assert app.click("take_over")["ok"] is False  # not a button of this card
    time.sleep(0.6)
    assert app.click("allow_30")["ok"] and 1700 < lease(app) <= 1800
    app.cards.number = 2  # a new card: a new wait
    assert wait_until(lambda: app.card()["id"] == 2)
    assert app.click("allow_120")["text"] == host.TOO_EARLY and lease(app) <= 1800


def test_time_keeps_the_mac_awake_and_stop_and_quit_end_clean(apps, udp_receiver):
    app = claimed(apps())
    assert udp_receiver.drain(0.2) and app.awake == []  # neutral at start
    time.sleep(1.05)
    app.click("allow_30")
    assert wait_until(lambda: len(app.awake) == 1) and not app.awake[0].ended
    app.send(t="stop")
    assert wait_until(lambda: any(r["button"] == "stop" for r in app.of("result")))
    assert app.of("result")[-1] == {"t": "result", "card": 0, "button": "stop", "ok": True, "text": "STOPPED. Neutral was sent."}
    assert wait_until(lambda: app.awake[0].ended) and lease(app) is None
    app.send(t="quit")
    assert wait_until(lambda: app.of("bye"))
    assert app.lines[-1] == {"t": "bye", "neutral_sent": True}
    app.thread.join(5)
    assert app.code == 0 and not Path(guard_socket_path()).exists()
    assert not windowlock.held(windowlock.lock_path(Path(guard_socket_path())))
    assert udp_receiver.drain(0.3)[-1] == NEUTRAL_PACKET


def test_a_question_without_a_time_waits_the_hosts_own(apps):
    app = claimed(apps(question_s=0.3))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as chat:
        chat.settimeout(5)
        chat.connect(str(guard_socket_path()))

        def ask(**request):
            chat.sendall(json.dumps(request).encode() + b"\n")
            return json.loads(chat.recv(65536))

        token = ask(op="hello", pid=os.getpid(), name="serve", code="abcd")["token"]
        app.cards.engine.bind(app.cards.engine.latest_hello())
        began = time.monotonic()
        assert ask(op="confirm", token=token, tool="t", question="q") == {"ok": True, "answer": False, "error": "timeout"}
        assert time.monotonic() - began < 3
    assert host.QUESTION_S == 120.0 and host.HostParts().question_s == 120.0


# --- row 11: only the installed app ------------------------------------------------


def test_the_host_started_by_anything_but_the_installed_app_claims_nothing(isolated_env, udp_receiver, monkeypatch):
    (isolated_env / "cfg" / "console.toml").write_text('host = "127.0.0.1"\n')  # all else is ready: only the parent is wrong
    monkeypatch.setenv("THREEDS_MCP_IR_PORT", str(udp_receiver.port))
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1]))
    code = "import sys; from threeds_mcp.guardapp import host; sys.exit(host.main())"
    command = [sys.executable, "-c", code]
    shell = ["/bin/sh", "-c", '"$0" -c "$1"; exit $?', sys.executable, code]
    renamed = [str(host.app_exe()), "-c", '"$0" -c "$1"; exit $?', sys.executable, code]  # argv[0] says it is the app
    for argv, executable in ((command, None), (shell, None), (renamed, "/bin/sh")):
        done = subprocess.run(argv, executable=executable, input=b'{"t":"click","card":1,"button":"allow_120"}\n',
                              capture_output=True, timeout=60, check=False)  # fmt: skip
        assert (done.returncode, done.stdout) == (2, b"") and host.NOT_THE_APP.encode() in done.stderr
    assert not Path(guard_socket_path()).exists() and not waitcmd.state_file().exists()
    assert udp_receiver.drain(0.2) == []


def test_the_installed_app_is_known_by_its_file_and_home_cannot_move_it(isolated_env):
    assert str(isolated_env) not in str(host.app_exe())  # HOME points into the test folder
    assert host.is_installed_app(str(host.app_exe()))
    assert not host.is_installed_app(sys.executable) and not host.is_installed_app(None)
    assert not host.is_installed_app("3ds-mcp-guard")
    if sys.platform == "darwin":
        program = host.parent_program(os.getpid())
        assert program and Path(program).is_file()


# --- row 12: app gone, app hung, Mac slept -------------------------------------------


def playing(app, udp_receiver):
    engine = app.cards.engine
    engine.grant(1)
    assert engine.start_play([Step(("A",), 2000)] * 5)[1] == ""
    assert wait_until(lambda: build_packet(["A"]) in udp_receiver.drain(0.05))
    return engine


def test_a_closed_pipe_ends_in_neutral_and_keeps_the_latch(apps, udp_receiver):
    app = claimed(apps())
    engine = playing(app, udp_receiver)
    engine.set_latch("something is not clear")
    app.pinging = False
    time.sleep(0.15)
    os.close(app.to_host)
    app.thread.join(5)
    assert app.code == 0 and engine.lease_remaining() is None and not engine.status()["playing"]
    assert udp_receiver.drain(0.3)[-1] == NEUTRAL_PACKET
    assert (state_dir() / "latch.json").is_file()


def test_a_hung_app_that_reads_nothing_ends_the_play_but_not_the_ticks_before(apps, udp_receiver, monkeypatch):
    assert host.ALIVE_LIMIT_S == 5.0
    monkeypatch.setattr(host, "ALIVE_LIMIT_S", 1.0)
    app = apps(read=False)
    assert wait_until(lambda: app.cards is not None and udp_receiver.drain(0.05))
    app.cards.pad = "x"  # every state line is new and long: the unread pipe fills
    time.sleep(0.3)
    engine = playing(app, udp_receiver)
    app.pinging = False
    silent_at = time.monotonic()
    time.sleep(0.5)
    assert engine.status()["playing"]  # the full pipe stops nothing, and the 5 s are not over
    udp_receiver.packets.clear()
    assert udp_receiver.drain(0.2)[0] == build_packet(["A"])
    assert wait_until(lambda: not engine.status()["playing"])
    assert 0.8 < time.monotonic() - silent_at < 3
    assert engine.lease_remaining() is None and app.thread.is_alive()
    assert udp_receiver.drain(0.5, settle=0.3)[-1] == NEUTRAL_PACKET
    assert any("does not answer" in line for line in engine.actions)


def test_a_sleep_ends_the_time_and_a_play_it_cut_latches(apps, udp_receiver):
    jump = [0.0]
    app = claimed(apps(sleep_clock=lambda: time.monotonic() + jump[0]))
    engine = app.cards.engine
    engine.grant(1)
    jump[0] = 3600.0  # asleep with nothing playing
    assert wait_until(lambda: engine.lease_remaining() is None)
    assert not (state_dir() / "latch.json").exists()
    playing(app, udp_receiver)
    jump[0] = 7200.0
    assert wait_until(lambda: not engine.status()["playing"])
    assert engine.lease_remaining() is None and (state_dir() / "latch.json").is_file()
    assert udp_receiver.drain(0.5, settle=0.3)[-1] == NEUTRAL_PACKET


# --- row 13: a keeper, a terminal window ---------------------------------------------


def test_a_keeper_keeps_the_console_until_take_over(apps, udp_receiver):
    keeper = Listener(mode="unattended")
    app = claimed(apps())
    lock = windowlock.lock_path(Path(guard_socket_path()))
    assert app.of("state")[-1]["headline"] == "Unattended mode has the console."
    assert [b["id"] for b in app.card()["buttons"]] == ["take_over", "tests", "quit"]
    assert app.card()["id"] >= host.HOST_CARD_BASE and app.cards.clicks == []
    assert app.click("take_over")["text"] == host.TOO_EARLY
    assert udp_receiver.drain(0.2) == [] and not windowlock.held(lock) and keeper.thread.is_alive()
    time.sleep(1.0)
    assert app.click("take_over")["ok"]
    assert windowlock.held(lock) and not keeper.thread.is_alive()
    assert wait_until(lambda: app.card()["id"] == 1)  # the cards' own card now
    reply = guardclient.status()
    assert reply["reachable"] and "mode" not in reply
    assert udp_receiver.drain(0.3)[-1] == NEUTRAL_PACKET


def test_the_tests_open_from_the_keepers_card(apps):
    """Red when the card shows the button and the host drops its click."""
    keeper = Listener(mode="unattended")
    app = claimed(apps())
    assert app.click("tests")["ok"]
    assert wait_until(lambda: "test_front" in [b["id"] for b in app.card()["buttons"]]), app.card()
    keeper.close()


@pytest.mark.parametrize("act", ["_cancel_and_take", "_stop_pressed"])
def test_take_over_and_stop_cancel_a_running_test_first(act):
    """Red when Take over or Stop leaves a test armed, which could still write its row."""
    stand_in = MagicMock()
    stand_in._claim_now.claimed = True
    getattr(host.Host, act)(stand_in)
    assert stand_in.mock_calls[0][0] == "flows.cancel_tests", stand_in.mock_calls


def test_a_wanted_keeper_that_does_not_run_is_not_pushed_aside(apps, udp_receiver):
    app = claimed(apps(wanted=lambda: True))
    assert app.card()["kind"] == "keeper" and not Path(guard_socket_path()).exists()
    assert udp_receiver.drain(0.2) == []
    time.sleep(1.05)
    assert app.click("take_over")["ok"] and Path(guard_socket_path()).exists()


def test_an_open_terminal_window_is_left_alone_until_it_closes(apps, udp_receiver, monkeypatch):
    monkeypatch.setattr(host, "LOOK_S", 0.2)
    window = Listener()
    app = apps()
    assert wait_until(lambda: app.of("state"))
    state = app.of("state")[-1]
    assert state["headline"] == "An old guard window is open in a terminal." and state["card"] is None
    time.sleep(0.5)
    assert udp_receiver.drain(0.2) == [] and set(window.ops) == {"status"}
    assert not windowlock.held(windowlock.lock_path(Path(guard_socket_path())))
    app.send(t="stop")
    assert wait_until(lambda: app.of("result")) and window.ops[-1] in ("abort", "status") and "abort" in window.ops
    window.close()
    assert claimed(app).card()["id"] == 1 and "mode" not in guardclient.status()


# --- row 14: the wait command --------------------------------------------------------


class Waiting:
    def __init__(self, mine=lambda server: True):
        self.word = None
        self.thread = threading.Thread(target=self._run, args=(mine,), daemon=True)
        self.thread.start()

    def _run(self, mine):
        self.word = waitcmd.wait(waitcmd.state_file(), mine=mine)

    def result(self, timeout=5.0):
        self.thread.join(timeout)
        assert not self.thread.is_alive()
        return self.word


def stored():
    return waitcmd.read_state(waitcmd.state_file())


def test_wait_ends_with_each_change_and_the_file_holds_no_text(apps, monkeypatch):
    monkeypatch.setattr(waitcmd, "POLL_S", 0.02)
    monkeypatch.setattr(host, "REASK_GAP_S", 0.6)
    app = claimed(apps())
    assert wait_until(lambda: stored() is not None)
    assert stat.S_IMODE(waitcmd.state_file().stat().st_mode) == 0o600
    time.sleep(1.05)

    declined = Waiting()
    app.click("not_now")
    assert declined.result() == "not-now"
    again = Waiting(mine=lambda server: True)
    assert again.result() == "not-now"  # still silent: said at once
    asked_at = time.monotonic()
    app.click("again")
    # The host writes the file after it sends the result.
    assert wait_until(lambda: (stored()["again"] or {}).get("after", 0) > time.time())
    app.click("unlock")
    assert wait_until(lambda: (stored()["unlocked"] or {}).get("n", 0) > stored()["again"]["n"])

    engine = app.cards.engine
    engine.register_hello(os.getpid(), "serve", "abcd")
    engine.bind(engine.latest_hello())
    given = Waiting(mine=lambda server: False)  # given after the wait began: it wakes every chat
    time.sleep(0.1)
    app.click("allow_30")
    assert given.result() == "time"
    assert Waiting(mine=lambda server: True).result() == "time"  # already given to this chat
    other = Waiting(mine=lambda server: False)
    time.sleep(0.2)
    assert other.thread.is_alive()  # another chat's time and marks do not wake a new wait

    app.click("again")
    engine.end_lease()
    assert wait_until(lambda: stored()["time"] is None and stored()["not_now"] is None)
    assert Waiting().result() == "again" and time.monotonic() - asked_at >= 0.6

    def plain(value):
        return all(map(plain, value.values())) if isinstance(value, dict) else value is None or isinstance(value, (int, float))

    assert plain(stored()) and set(stored()) == {"v", "n", "host", "gone", "time", "again", "not_now", "unlocked"}
    app.send(t="quit")
    assert other.result() == "gone" and stored()["gone"] is True


def test_a_question_that_ran_out_is_asked_again_no_sooner_than_the_server_allows(apps):
    app = claimed(apps())
    engine = app.cards.engine
    engine.register_hello(os.getpid(), "serve", "abcd")
    engine.bind(engine.latest_hello())
    request = engine.request_confirm(os.getpid(), "q", "t", 30)
    time.sleep(0.2)
    engine.answer_confirm(request, False, "timeout")
    ran_out = time.time()
    time.sleep(1.1)
    app.click("again")
    mark = stored()["again"]
    assert mark["pid"] == os.getpid() and abs(mark["after"] - (ran_out + 30.0)) < 0.5
    engine.request_confirm(os.getpid(), "q", "t", 30)  # the chat has asked: the mark is used up
    assert wait_until(lambda: stored()["again"] is None)


def test_wait_says_gone_without_a_host_and_knows_its_own_chat(isolated_env):
    path = waitcmd.state_file()
    assert waitcmd.wait(path) == "gone"
    done = subprocess.Popen([sys.executable, "-c", "pass"])
    done.wait()
    waitcmd.write_state(path, {"v": 1, "n": 1, "host": done.pid, "gone": False, "again": {"n": 1, "pid": 1, "after": 0}})
    assert waitcmd.wait(path) == "gone"  # a host that was killed
    table = lambda: "1 0 launchd\n10 1 claude\n11 10 zsh\n12 11 python\n20 10 python\n30 1 claude\n31 30 uv\n32 31 python\n"
    assert waitcmd.is_mine(20, 12, table) is True and waitcmd.is_mine(32, 12, table) is False
    assert waitcmd.is_mine(99, 12, table) is None and waitcmd.is_mine(None, 12, table) is None
