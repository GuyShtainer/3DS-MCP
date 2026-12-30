"""The keeper process over a real socket, real ticks and loopback receivers (brief UN-U1a-2; UNATTENDED-PLAN 6.1 K6, K7a).

Each test names the change that must turn it red. The policy, the router, the consoles and the machine's sleep clock are
fakes; every id, path and address is made up.
"""

import errno
import json
import os
import re
import signal
import socket
import subprocess
import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from threeds_mcp import guardclient
from threeds_mcp.config import console_state_dir, console_toml_path, guard_socket_path
from threeds_mcp.guard import GuardEngine
from threeds_mcp.hostdigest import host_digest
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import Step
from threeds_mcp.unattended import keeper as keeper_module
from threeds_mcp.unattended import positions as switches
from threeds_mcp.unattended.keeper import Keeper, KeeperParts, run_keeper
from threeds_mcp.unattended.peer import read_peer
from threeds_mcp.unattended.policy import PolicyError
from threeds_mcp.unattended.rules import Peer
from tests.conftest import UdpReceiver
from tests.test_guard_binding import hello
from tests.test_guard_server import LiveGuard, raw_request, wait_until
from tests.test_unattended_rules import HOSTS, OTHER_ROUTER, ROUTER, UID, World

A_PACKET = build_packet(["A"])
NO_CLIENT = "unattended: no admitted client"


class Harness:
    """Fake ``KeeperParts``: one loopback receiver per console, a sender that can be made to fail."""

    def __init__(self, tmp_path, capsys):
        self.world = World(tmp_path)
        self.capsys = capsys
        self.logged = ""
        self.rx = {ident: UdpReceiver() for ident in HOSTS}
        self.ident_of = {host: ident for ident, host in HOSTS.items()}
        self.down: set[str] = set()  # ids whose send raises "no route to host"
        self.tries = {ident: 0 for ident in HOSTS}
        self.break_once = False  # the next packet that is not neutral raises a non-OSError
        self.senders_made = 0
        self.peer = Peer(os.getpid(), UID, str(self.world.project))
        self.code: list[int] = []
        self.thread: threading.Thread | None = None
        self.parts = KeeperParts(
            load=lambda: self.world.policy, consoles=lambda: self.world.consoles, folder=self.world.folder,
            read_mac=self.world.read_mac, combo=lambda ident: self.world.combos[ident], sender=self.sender,
            sleep_clock=self.world.clock, peer_of=lambda conn: self.peer, start_awake=lambda: None,
        )  # fmt: skip

    def sender(self, host):
        ident = self.ident_of[host]
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.senders_made += 1

        def send(packet):
            self.tries[ident] += 1
            if self.break_once and packet != NEUTRAL_PACKET:
                self.break_once = False
                raise ValueError("made up")
            if ident in self.down:
                raise OSError(errno.EHOSTUNREACH, "no route to host")
            udp.sendto(packet, ("127.0.0.1", self.rx[ident].port))

        return send, udp

    def run(self):
        """``run_keeper`` in this thread; a keeper that wrongly starts is stopped after 10 s, so the row fails, not hangs."""
        fallback = threading.Timer(10, self.parts.stop.set)
        fallback.start()
        try:
            return run_keeper(guard_socket_path(), self.parts)
        finally:
            fallback.cancel()

    def start(self):
        self.thread = threading.Thread(target=lambda: self.code.append(self.run()), daemon=True)
        self.thread.start()
        assert wait_until(lambda: "serving" in self.log())

    def end(self):
        self.parts.stop.set()
        self.thread.join(5)
        assert not self.thread.is_alive()
        return self.code[0]

    def log(self):
        self.logged += self.capsys.readouterr().err
        return self.logged

    def clear(self):
        for receiver in self.rx.values():
            receiver.drain(0.05)
            receiver.packets.clear()

    def play(self, client, ident, ms=100):
        """One play of A; asks again while the router thread has not read yet."""
        request = {"op": "play", "token": client.reply["token"], "id": ident, "digest": host_digest(ident, HOSTS[ident]),
                   "script": [{"buttons": ["A"], "ms": ms}]}  # fmt: skip
        deadline = time.monotonic() + 3
        while True:
            reply = raw_request(guard_socket_path(), json.dumps(request).encode() + b"\n")
            if "gateway_unreadable" not in reply.get("error", "") or time.monotonic() > deadline:
                return reply
            time.sleep(0.02)

    def close(self):
        self.parts.stop.set()
        if self.thread is not None:
            self.thread.join(5)
        for receiver in self.rx.values():
            receiver.sock.close()


@pytest.fixture
def harness(isolated_env, tmp_path, capsys):
    made = Harness(tmp_path, capsys)
    yield made
    made.close()
    text = made.log()  # every row's log: no address, no folder, no title id, no peer
    assert not any(host in text for host in HOSTS.values()), text
    assert "/" not in text and str(os.getpid()) not in text, text
    assert re.search(r"[0-9A-Fa-f]{16}", text) is None, text


# ---- who may play (K6) -----------------------------------------------------------


@pytest.mark.parametrize("case", ["wrong_name", "wrong_user", "wrong_folder"])
def test_k6_a_stranger_may_not_play(harness, case):
    """Red when that one check is skipped. The folder case asks the kernel: this process runs outside the projects."""
    name = "3ds-mcp serve"
    if case == "wrong_name":
        name = "another program"
    elif case == "wrong_user":
        harness.peer = Peer(os.getpid(), UID + 1, str(harness.world.project))
    else:
        harness.parts.peer_of = read_peer
    harness.start()
    client = hello(guard_socket_path(), name=name)
    assert client.reply["ok"] is False and client.reply["error"].startswith(f"{case}: ")
    client.reply["token"] = "0" * 32
    assert harness.play(client, "n1") == {"ok": False, "error": NO_CLIENT, "started": False}
    client.close()
    assert harness.end() == 0
    for receiver in harness.rx.values():
        assert set(receiver.drain(0.2)) == {NEUTRAL_PACKET}


# ---- a normal life ---------------------------------------------------------------


def test_serve_is_neutral_first_and_last_on_every_console(harness, monkeypatch):
    """Red when the last neutral goes, the socket stays, the real peer reader is not wired, or a failed "keep awake"
    ends the keeper."""

    def no_caffeinate():
        raise OSError(errno.ENOENT, "no such program")

    monkeypatch.chdir(harness.world.project)
    harness.parts.peer_of = read_peer
    harness.parts.start_awake = no_caffeinate
    harness.start()
    for receiver in harness.rx.values():
        assert receiver.drain(1.0)[0] == NEUTRAL_PACKET
    client = hello(guard_socket_path())
    assert client.reply["ok"] is True
    assert harness.play(client, "o3")["status"] == "done"
    assert A_PACKET in harness.rx["o3"].drain(0.5)
    harness.clear()
    assert harness.end() == 0
    for receiver in harness.rx.values():
        assert receiver.drain(0.5)[-1] == NEUTRAL_PACKET
    assert not guard_socket_path().exists()
    assert "cannot keep the machine awake" in harness.log()
    client.close()


def test_a_stop_signal_ends_it_neutral(harness):
    """Red when the signal handlers are not installed on the main thread, or the old ones are not put back."""
    ignore = lambda signum, frame: None  # noqa: E731 - so a keeper with no handler cannot kill the test run
    previous = signal.signal(signal.SIGTERM, ignore)
    by_fallback = []

    def send_signal():
        wait_until(guard_socket_path().exists)
        time.sleep(0.2)
        os.kill(os.getpid(), signal.SIGTERM)
        if not harness.parts.stop.wait(3):
            by_fallback.append(True)
            harness.parts.stop.set()

    sender = threading.Thread(target=send_signal)
    try:
        sender.start()
        assert harness.run() == 0
        sender.join(5)
        assert by_fallback == [] and signal.getsignal(signal.SIGTERM) is ignore
        assert harness.rx["n1"].drain(0.5)[-1] == NEUTRAL_PACKET and not guard_socket_path().exists()
    finally:
        signal.signal(signal.SIGTERM, previous)


# ---- what stops the start, and what does not ---------------------------------------


def test_no_policy_means_no_start(harness):
    """Red when the policy is checked after ``server.start()``, or anything is made or sent."""
    socket_there = []

    def absent():
        socket_there.append(guard_socket_path().exists())
        raise PolicyError("absent", "the policy file: is not installed")

    harness.parts.load = absent
    assert harness.run() == 2
    assert socket_there == [False] and harness.senders_made == 0 and not guard_socket_path().exists()
    assert "not started: absent: the policy file: is not installed" in harness.log()


def test_no_console_means_no_start(harness):
    """Red when a keeper with nothing to serve claims the socket."""
    harness.world.consoles = {}
    assert harness.run() == 2
    assert not guard_socket_path().exists() and "no console" in harness.log()


def test_a_fault_in_the_console_files_is_logged_once_per_refusal(harness, monkeypatch):
    """Red when a keeper that launchd starts again each minute logs the same fault each time."""
    found = SimpleNamespace(slots={}, problems=[SimpleNamespace(text="made up fault")])
    monkeypatch.setattr(keeper_module, "audit", lambda: found)
    harness.parts.consoles = keeper_module.paired_consoles
    assert [harness.run() for _ in range(3)] == [2, 2, 2]
    assert harness.log().count("made up fault") == 1


def test_two_ids_on_one_host_are_both_left_out(harness):
    """Red when either of the two gets an engine."""
    harness.world.consoles = {"n1": HOSTS["n1"], "m2": HOSTS["n1"], "o3": HOSTS["o3"]}
    keeper = Keeper(guard_socket_path(), harness.parts)
    assert keeper.build() is True
    assert list(keeper.engine.members) == ["o3"] and harness.senders_made == 1
    keeper.close()
    assert not guard_socket_path().exists() and "n1 shares its host" in harness.log()


def test_the_wrong_router_at_the_start_is_not_a_file_fault(harness, monkeypatch):
    """Red when the start refuses it, or the router is read only once."""
    monkeypatch.setattr(keeper_module, "ROUTER_REFRESH_S", 0.05)
    harness.world.router = OTHER_ROUTER
    harness.start()
    client = hello(guard_socket_path())
    assert harness.play(client, "n1")["error"].startswith("not_home_network: ")
    harness.world.router = ROUTER
    assert wait_until(lambda: harness.play(client, "n1").get("status") == "done")
    assert harness.end() == 0
    client.close()


# ---- macOS says no at first ----------------------------------------------------------


def test_a_denied_send_is_tried_again_and_stops_nothing(harness):
    """Red when the first error ends the keeper, there is no second try, a try does not wait 10 s, or ``neutral_burst``
    is used (it would abort the play on the other console)."""
    harness.down.add("n1")
    harness.start()
    assert wait_until(lambda: "cannot send to n1" in harness.log())
    time.sleep(0.4)
    assert harness.tries["n1"] == 3  # the burst at the start, and no try before 10 s
    client = hello(guard_socket_path())
    harness.world.clock.advance(10)
    assert wait_until(lambda: harness.tries["n1"] == 3 + 9)  # the second try: one whole tail, all refused
    replies = []
    other = threading.Thread(target=lambda: replies.append(harness.play(client, "o3", ms=1500)))
    other.start()
    assert wait_until(lambda: A_PACKET in harness.rx["o3"].drain(0.05))
    assert harness.rx["n1"].drain(0.1) == []
    harness.down.clear()
    harness.world.clock.advance(10)
    assert wait_until(lambda: NEUTRAL_PACKET in harness.rx["n1"].drain(0.05))
    other.join(5)
    assert replies[0]["status"] == "done"
    assert harness.play(client, "n1")["status"] == "done"
    assert harness.thread.is_alive() and harness.log().count("cannot send to n1") == 1
    assert f"(error {errno.EHOSTUNREACH})" in harness.log()
    assert harness.end() == 0
    client.close()


def test_neutral_if_idle_touches_only_an_idle_console(tmp_path):
    """Red when a playing console is asked for a tail, or an idle one gets none."""
    sent: list[bytes] = []
    engine = GuardEngine(sent.append, state=tmp_path / "st")
    engine.grant(1)
    play, _ = engine.start_play([Step(("A",), 500)])
    assert engine.neutral_if_idle() is False and play.status is None
    engine.tick()
    assert sent == [A_PACKET]
    engine.abort("test")
    sent.clear()
    assert engine.neutral_if_idle() is True and sent == []
    engine.tick()
    assert sent == [NEUTRAL_PACKET]


# ---- another guard, a dead tick thread, a latch --------------------------------------


def test_k7a_a_second_keeper_sends_nothing(harness):
    """Red when neutral goes out before the socket is claimed, or the loser removes the socket."""
    harness.start()
    harness.clear()
    second = replace(harness.parts, stop=threading.Event())
    fallback = threading.Timer(10, second.stop.set)
    fallback.start()
    try:
        assert run_keeper(guard_socket_path(), second) == 3
    finally:
        fallback.cancel()
    assert all(receiver.drain(0.2) == [] for receiver in harness.rx.values())
    assert guardclient.status()["reachable"] is True
    assert harness.end() == 0


def test_a_dead_tick_thread_ends_it_with_1(harness):
    """Red when ``Ticker.error`` is not read."""
    harness.start()
    client = hello(guard_socket_path())
    harness.clear()
    harness.break_once = True
    reply = harness.play(client, "o3")
    assert reply["ok"] is False
    harness.thread.join(5)
    assert harness.code == [1]
    assert harness.rx["o3"].drain(0.5)[-1] == NEUTRAL_PACKET
    assert not guard_socket_path().exists() and "the tick thread failed (ValueError)" in harness.log()
    client.close()


def test_a_latch_on_disk_is_read_at_the_start(harness):
    """Red when a console's state folder is not passed to its engine."""
    folder = harness.world.folder("o3")
    folder.mkdir(parents=True)
    (folder / "latch.json").write_text(json.dumps({"reason": "made up"}), encoding="utf-8")
    harness.start()
    client = hello(guard_socket_path())
    assert harness.play(client, "o3") == {"ok": False, "error": "latched: made up", "started": False}
    assert harness.play(client, "n1")["status"] == "done"
    assert harness.end() == 0
    client.close()


# ---- the real defaults ---------------------------------------------------------------


def test_the_real_sources(isolated_env, monkeypatch):
    """Red when the combo is not the console file's menu combo text, the policy is not judged for today, the latch folder
    is not the console's, or the peer reader is not the kernel's."""
    path = console_toml_path("n1")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('host = "127.0.0.1"\ncombo = "X+Y"\n', encoding="utf-8")
    days = []
    monkeypatch.setattr(keeper_module, "load_installed", lambda *, today: days.append(today) or "policy")
    parts = KeeperParts()
    assert parts.combo("n1") == "X+Y"
    assert parts.load() == "policy" and parts.load() == "policy" and len(days) == 2
    assert parts.folder is console_state_dir and parts.peer_of is read_peer
    before = parts.sleep_clock()
    assert parts.sleep_clock() >= before > 0


def test_keep_awake_starts_caffeinate_on_a_mac_only(monkeypatch):
    """Red when the call changes, or one is made on Linux."""
    calls = []
    monkeypatch.setattr(keeper_module.subprocess, "Popen", lambda args, **kwargs: calls.append((args, kwargs)))
    monkeypatch.setattr(keeper_module.sys, "platform", "linux")
    KeeperParts().start_awake()
    assert calls == []
    monkeypatch.setattr(keeper_module.sys, "platform", "darwin")
    KeeperParts().start_awake()
    quiet = subprocess.DEVNULL
    assert calls == [(["/usr/bin/caffeinate", "-i", "-w", str(os.getpid())], {"stdin": quiet, "stdout": quiet, "stderr": quiet})]


# ---- the guard app's switches ---------------------------------------------------------
def playing(harness, client, ms):
    """Start a play of A on n1 on its own thread and wait for its first packet: ``(thread, replies)``."""
    replies: list[dict] = []
    thread = threading.Thread(target=lambda: replies.append(harness.play(client, "n1", ms=ms)))
    thread.start()
    ok = wait_until(lambda: A_PACKET in harness.rx["n1"].drain(0.02))
    assert ok, (replies, harness.rx["n1"].packets[-3:], harness.log())
    return thread, replies


@pytest.mark.parametrize("cut", ["off", "chat_ended"])
def test_off_and_the_end_of_a_chat_stop_a_play_at_once_and_latch_nothing(harness, monkeypatch, cut):
    """Red when a play goes on after the guard app's Off or End, when the stop latches the console, or when an idle
    console gets a packet."""
    monkeypatch.setattr(keeper_module.seats, "seats", lambda: [{"chat": "c1", "pid": os.getpid()}])
    harness.start()
    client = hello(guard_socket_path())
    harness.clear()
    thread, replies = playing(harness, client, 2000)
    since = time.monotonic()
    if cut == "off":
        switches.save(switches.Positions(levels={"press": switches.OFF}))
    else:
        switches.save(switches.Positions(levels={"press": switches.ON}, ended=("c1",)))
    assert wait_until(lambda: NEUTRAL_PACKET in harness.rx["n1"].drain(0.02))
    assert time.monotonic() - since < 0.3
    thread.join(5)
    assert replies[0]["ok"] is False and replies[0]["status"] == "aborted"
    assert harness.rx["o3"].drain(0.1) == [] and not (harness.world.folder("n1") / "latch.json").exists()
    switches.save(switches.Positions(levels={"press": switches.ON}))
    assert harness.play(client, "n1")["status"] == "done"
    assert harness.end() == 0
    client.close()


def test_a_play_goes_on_past_the_end_of_the_time_and_another_chats_end(harness, monkeypatch):
    """Red when a change of the switches cuts off a call that started in time, or one chat's end stops another's play."""
    monkeypatch.setattr(keeper_module.seats, "seats", lambda: [{"chat": "c2", "pid": os.getpid() + 1}])
    harness.start()
    client = hello(guard_socket_path())
    harness.clear()
    thread, replies = playing(harness, client, 600)
    switches.save(switches.Positions(levels={"press": switches.ON}, until=int(time.time()) - 3600, ended=("c2",)))
    thread.join(5)
    assert replies[0]["status"] == "done"
    assert harness.play(client, "n1")["error"].startswith("time_over: ")
    assert harness.end() == 0
    client.close()
