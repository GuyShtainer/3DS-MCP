"""The guard engine with rules instead of a person (brief UN-U1a-1; UNATTENDED-PLAN 6.1 rows K1 to K5 and K11).

Each test names the change that must turn it red. Time is the fake clock; only the socket rows wait.
"""

import json
import os
import socket
import threading
import time

import pytest

from threeds_mcp.config import guard_socket_path
from threeds_mcp.guard import STALL_S, TAIL_PACKETS, TICK_S, GuardEngine, GuardServer, Ticker
from threeds_mcp.hostdigest import host_digest
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import Step, press
from threeds_mcp.server.answers import is_human_yes
from threeds_mcp.server.facade import ConfirmResult
from threeds_mcp.server.latchfiles import write_pending
from threeds_mcp.unattended.rules import Peer
from tests.conftest import UdpReceiver
from tests.test_guard_binding import hello
from tests.test_guard_engine import FakeClock
from tests.test_guard_server import raw_request, wait_until
from tests.test_unattended_rules import HOSTS, UID, World

A_PACKET = build_packet(["A"])
B_PACKET = build_packet(["B"])
NO_CLIENT = "unattended: no admitted client"


class FakeRules:
    """Rules whose answers a test sets."""

    def __init__(self):
        self.admit_answer = ""
        self.judge_answer = ""
        self.on_judge = None

    def admit(self, peer, name):
        return self.admit_answer

    def judge(self, console_id, host, *, play=False):
        if self.on_judge is not None:
            self.on_judge()
        return self.judge_answer

    def check_script(self, console_id, steps):
        return ""

    def console_status(self, console_id, host):
        return {"refused": self.judge_answer, "park": {"parked": bool(self.judge_answer)}}

    def policy_status(self):
        return {"code": "", "days_left": 9, "warn": False}


class Keeper:
    """Two consoles on one guard with ``rules``; no bind, no grant."""

    def __init__(self, tmp_path, rules, clock=None):
        self.clock = clock or FakeClock()
        self.dead: set[int] = set()
        self.sent = {"n1": [], "o3": []}
        self.engine = GuardEngine(self.sent["n1"].append, self.clock, lambda: 5000.0, host=HOSTS["n1"], state=tmp_path / "n1",
                                  console_id="n1", pid_alive=lambda pid: pid not in self.dead, sleep=lambda s: None,
                                  rules=rules)  # fmt: skip
        self.engine.add_console("o3", self.sent["o3"].append, HOSTS["o3"], tmp_path / "o3")

    def hello(self, pid=100):
        return self.engine.register_hello(pid, "3ds-mcp serve", "KQZT", Peer(pid, UID, "/"))

    def play(self, client, console_id="n1", steps=None, *, pid=None, secret=None):
        return self.engine.play_for(pid or client.pid, secret or client.secret, steps or press("A"), console_id,
                                    host_digest(console_id, HOSTS[console_id]))  # fmt: skip

    def tick(self, count=1):
        for _ in range(count):
            self.clock.advance()
            self.engine.tick()


@pytest.fixture
def rules():
    return FakeRules()


@pytest.fixture
def keeper(tmp_path, rules):
    return Keeper(tmp_path, rules)


class LiveKeeper:
    """The real socket, a 60 Hz ticker, one loopback receiver per console and the real ``PolicyRules`` over fake sources."""

    def __init__(self, tmp_path, *, with_peer=True):
        self.world = World(tmp_path)
        self.world.rules._sleep_clock = time.monotonic
        self.world.rules.refresh_gateway()
        self.rx = {ident: UdpReceiver() for ident in HOSTS}
        self.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

        def sender(ident):
            return lambda packet: self.out.sendto(packet, ("127.0.0.1", self.rx[ident].port))

        self.engine = GuardEngine(sender("n1"), host=HOSTS["n1"], state=tmp_path / "n1", console_id="n1",
                                  rules=self.world.rules)  # fmt: skip
        self.engine.add_console("o3", sender("o3"), HOSTS["o3"], tmp_path / "o3")
        cwd = str(self.world.project)
        peer_of = (lambda conn: Peer(os.getpid(), UID, cwd)) if with_peer else None
        self.server = GuardServer(self.engine, guard_socket_path(), peer_of=peer_of)
        self.stop = threading.Event()
        self.ticker = threading.Thread(target=self._run, daemon=True)

    def _run(self):
        while not self.stop.wait(TICK_S):
            self.engine.tick()

    def __enter__(self):
        self.server.start()
        self.ticker.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.ticker.join(2)
        self.server.close()
        self.out.close()
        for receiver in self.rx.values():
            receiver.sock.close()

    def request(self, payload):
        return raw_request(self.server.path, json.dumps(payload).encode() + b"\n")

    @staticmethod
    def play_request(token, console_id, script):
        return {"op": "play", "token": token, "id": console_id, "digest": host_digest(console_id, HOSTS[console_id]),
                "script": script}  # fmt: skip


# ---- K1, K1b: playing with no person ----------------------------------------------


def test_k1_two_clients_play_with_no_bind(isolated_env, tmp_path):
    """Red when the single bound client is asked."""
    with LiveKeeper(tmp_path) as live:
        first, second = hello(live.server.path), hello(live.server.path)
        replies = {}

        def play(client, ident, button):
            script = [{"buttons": [button], "ms": 100}]
            replies[ident] = live.request(live.play_request(client.reply["token"], ident, script))

        threads = [threading.Thread(target=play, args=args) for args in ((first, "n1", "A"), (second, "o3", "B"))]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)
        assert replies["n1"]["status"] == "done" and replies["o3"]["status"] == "done"
        assert A_PACKET in live.rx["n1"].drain(1.0) and B_PACKET in live.rx["o3"].drain(1.0)
        first.close()
        second.close()


def test_k1b_the_pid_and_the_secret_must_both_match(keeper):
    """Red when one half of the check goes."""
    client = keeper.hello(pid=100)
    keeper.hello(pid=200)
    for kwargs in ({"pid": 200}, {"secret": "0" * 32}):
        assert keeper.play(client, **kwargs) == (None, NO_CLIENT)
    keeper.tick(5)
    assert keeper.sent == {"n1": [], "o3": []}


def test_a_dead_client_is_dropped_alone(keeper):
    """Red when a dead process may play, or its death stops another client's script."""
    first, second = keeper.hello(pid=100), keeper.hello(pid=200)
    other, _ = keeper.play(second, "o3")
    keeper.dead.add(100)
    assert keeper.play(first) == (None, NO_CLIENT)
    assert keeper.engine.hello_count() == 1 and other.status is None


def test_a_client_that_went_while_the_rules_ran_starts_nothing(keeper, rules):
    """Red when the client is not looked up again in the critical section that starts the script."""
    client = keeper.hello()
    rules.on_judge = lambda: keeper.engine.drop_client(client)
    assert keeper.play(client) == (None, NO_CLIENT)


def test_a_play_keeps_the_host_digest_check(keeper):
    """Red when the keeper's path skips the digest."""
    client = keeper.hello()
    play, error = keeper.engine.play_for(client.pid, client.secret, press("A"), "o3", host_digest("o3", HOSTS["n1"]))
    assert play is None and error.startswith("GUARD_HOST_MISMATCH")


# ---- K2, K2b: a lost client --------------------------------------------------------


def test_k2_a_lost_client_stops_its_own_play_only(isolated_env, tmp_path):
    """Red when ``drop_client`` calls ``abort_if_playing``."""
    with LiveKeeper(tmp_path) as live:
        first, second = hello(live.server.path), hello(live.server.path)
        replies = {}
        long = [{"buttons": [], "ms": 1500}]

        def play(client, ident):
            replies[ident] = live.request(live.play_request(client.reply["token"], ident, long))

        threads = [threading.Thread(target=play, args=args) for args in ((first, "n1"), (second, "o3"))]
        for thread in threads:
            thread.start()
        assert wait_until(lambda: all(engine._play is not None for engine in live.engine.all_engines()))
        first.close()
        for thread in threads:
            thread.join(8)
        assert replies["n1"]["status"] == "aborted" and replies["o3"]["status"] == "done"
        assert live.rx["n1"].drain(1.0)[-1] == NEUTRAL_PACKET
        second.close()


def test_k2b_a_client_gone_before_its_play_stops_nobody(keeper, tmp_path):
    """Red when the abort with no id stays."""
    client, second = keeper.hello(pid=100), keeper.hello(pid=200)
    other, _ = keeper.play(second, "o3")
    server = GuardServer(keeper.engine, tmp_path / "unused.sock")
    ours, theirs = socket.socketpair()
    theirs.close()
    with ours:
        assert server._play(ours, [{"buttons": ["A"], "ms": 100}], client.secret) is False
    assert other.status is None and keeper.sent["n1"] == []


# ---- K3: neutral as with a person ---------------------------------------------------


def _full(engine, start, tick):
    engine.neutral_burst()
    start(press("A"))
    tick(12 + 200)


def _held(engine, start, tick):
    engine.neutral_burst()
    start([Step(("A",), 100)])
    tick(6 + 200)


def _stall(engine, start, tick):
    engine.neutral_burst()
    start([Step(("A",), 500)])
    tick(3)
    engine._clock.advance(STALL_S * 3)
    Ticker(engine, engine._clock).step(engine._clock() + STALL_S * 3)
    tick(200)


EXPECTED = {
    _full: [NEUTRAL_PACKET] * 3 + [A_PACKET] * 6 + [NEUTRAL_PACKET] * (6 + TAIL_PACKETS),
    _held: [NEUTRAL_PACKET] * 3 + [A_PACKET] * 6 + [NEUTRAL_PACKET] * TAIL_PACKETS,
}


@pytest.mark.parametrize("script", [_full, _held, _stall])
def test_k3_neutral_on_start_end_and_stall_is_the_same_with_rules(tmp_path, rules, script):
    """Red when the tail is skipped with rules."""
    with_rules = Keeper(tmp_path / "a", rules)
    client = with_rules.hello()
    script(with_rules.engine, lambda steps: with_rules.play(client, steps=steps), with_rules.tick)

    plain: list[bytes] = []
    clock = FakeClock()
    engine = GuardEngine(plain.append, clock, lambda: 5000.0, state=tmp_path / "b", sleep=lambda s: None)
    engine.grant(5)

    def tick(count):
        for _ in range(count):
            clock.advance()
            engine.tick()

    script(engine, engine.start_play, tick)
    assert with_rules.sent["n1"] == plain
    assert plain[-1] == NEUTRAL_PACKET and plain == EXPECTED.get(script, plain)


# ---- K4, K5: nothing widens ----------------------------------------------------------


def test_k4_no_message_widens_anything(isolated_env, tmp_path):
    """Red when a ``clear`` (or any other widening) op is added."""
    with LiveKeeper(tmp_path) as live:
        client = hello(live.server.path)
        live.engine.set_latch("a result was unclear")
        before = live.request({"op": "status"})
        assert before["latched"] is True
        for op in ("grant", "bind", "clear", "unpark", "mode", "frobnicate"):
            reply = live.request({"op": op, "token": client.reply["token"], "id": "n1", "minutes": 5})
            assert reply["ok"] is False and reply["error"].startswith("unknown op"), op
        assert live.request({"op": "status"}) == before
        client.close()


def test_k4_the_window_calls_are_refused(keeper):
    """Red when a lease or a binding can be made in keeper mode, from the root or a member."""
    client = keeper.hello()
    for engine in keeper.engine.all_engines():
        for call in (lambda: engine.grant(5), lambda: engine.bind(client), lambda: engine.grant_and_bind(5, client)):
            with pytest.raises(RuntimeError, match="unattended"):
                call()
    assert keeper.engine.lease_remaining() is None and keeper.engine.bound_client() is None


def test_phase0_has_no_rules(rules):
    """Red when a keeper can be built that lets anyone play."""
    with pytest.raises(ValueError):
        GuardEngine(lambda p: None, phase0=True, rules=rules)


def test_k5_a_confirm_is_no_at_once(isolated_env, tmp_path):
    """Red when it answers yes, or waits for a person."""
    with LiveKeeper(tmp_path) as live:
        client = hello(live.server.path)
        ask = {"op": "confirm", "question": "delete?", "tool": "n3ds_rm", "timeout_s": 60, "token": client.reply["token"]}
        started = time.monotonic()
        reply = live.request(ask)
        assert time.monotonic() - started < 2.0
        assert (reply["ok"], reply["answer"], reply["error"]) == (True, False, "unattended")
        assert is_human_yes(ConfirmResult(reply["answer"], reply["error"])) is False
        assert live.engine.pending_confirms() == 0
        assert live.request({**ask, "token": "0" * 32}) == {"ok": False, "error": NO_CLIENT}
        client.close()


def test_a_confirm_of_nobody_admitted_is_none(keeper):
    """Red when an unknown caller gets a request object."""
    keeper.hello()
    assert keeper.engine.request_confirm(100, "q", "t", 5.0, "0" * 32) is None
    assert keeper.engine.request_confirm(100, "q", "t", 5.0) is None


# ---- K11: the menu combo wall -----------------------------------------------------------


@pytest.mark.parametrize(
    "step",
    [{"buttons": ["L", "DOWN", "SELECT"], "ms": 100}, {"buttons": ["L", "SELECT"], "cpad": [0, -1], "ms": 100}],
    ids=["buttons", "circle-pad"],
)
def test_k11_a_raw_play_with_the_menu_combo_is_refused(isolated_env, tmp_path, step):
    """Red when the check goes, or ``held_set`` is replaced by the buttons."""
    with LiveKeeper(tmp_path) as live:
        client = hello(live.server.path)
        reply = live.request(live.play_request(client.reply["token"], "n1", [step]))
        assert reply["ok"] is False and reply["error"].startswith("menu_combo")
        assert live.rx["n1"].drain(0.2) == []
        client.close()


def test_k11_each_console_has_its_own_combo(isolated_env, tmp_path):
    """Red when one combo is used for every console."""
    with LiveKeeper(tmp_path) as live:
        client = hello(live.server.path)
        script = [{"buttons": ["X", "Y"], "ms": 100}]
        refused = live.request(live.play_request(client.reply["token"], "o3", script))
        assert refused["ok"] is False and refused["error"].startswith("menu_combo")
        assert live.rx["o3"].drain(0.2) == []
        assert live.request(live.play_request(client.reply["token"], "n1", script))["status"] == "done"
        client.close()


# ---- fail closed, the ticker, the latch -----------------------------------------------


def test_order_start_play_with_rules_and_no_owner_is_refused(keeper):
    """Red when the owner defaults to someone."""
    assert keeper.engine.start_play(press("A")) == (None, "unattended: no admitted client")


def test_order_a_judge_that_fails_inside_refuses_the_play(tmp_path):
    """Red when an inner error of the rules gives ""."""
    world = World(tmp_path)
    keeper = Keeper(tmp_path, world.rules, world.clock)
    client = keeper.engine.register_hello(100, "3ds-mcp serve", "KQZT", Peer(100, UID, str(world.project)))

    def fail():
        raise RuntimeError("x")

    world.rules._consoles = fail
    assert keeper.play(client) == (None, "rules_error: RuntimeError")


def test_order_a_server_with_no_peer_of_admits_nobody(isolated_env, tmp_path):
    """Red when a missing ``peer_of`` is passed over."""
    with LiveKeeper(tmp_path, with_peer=False) as live:
        client = hello(live.server.path)
        assert client.reply["ok"] is False and client.reply["error"].startswith("wrong_user: ")
        assert live.engine.hello_count() == 0
        client.close()


def test_a_hello_the_rules_refuse_is_not_registered(isolated_env, tmp_path):
    """Red when ``_hello`` does not ask ``admit``."""
    with LiveKeeper(tmp_path) as live:
        client = hello(live.server.path, name="3ds-mcp other")
        assert client.reply["ok"] is False and client.reply["error"].startswith("wrong_name: ")
        assert live.engine.hello_count() == 0
        client.close()


@pytest.mark.parametrize("answer", ["admit", "judge"])
def test_a_play_asks_the_rules_again(keeper, rules, answer):
    """Red when only the hello is checked."""
    client = keeper.hello()
    setattr(rules, f"{answer}_answer", "expired: over")
    assert keeper.play(client) == (None, "expired: over")


def test_ticker_the_rules_never_hold_the_lock(keeper, rules):
    """Red when ``judge`` runs under the lock."""
    client = keeper.hello()
    keeper.play(client, "o3")
    entered, release = threading.Event(), threading.Event()

    def block():
        entered.set()
        release.wait(5)

    rules.on_judge = block
    player = threading.Thread(target=keeper.play, args=(client,), daemon=True)
    ticker = threading.Thread(target=keeper.tick, daemon=True)
    player.start()
    assert entered.wait(2)
    ticker.start()
    ticker.join(2)
    ticked = not ticker.is_alive()
    release.set()
    player.join(5)
    ticker.join(5)
    assert ticked and keeper.sent["o3"] == [A_PACKET]


def test_latch_is_first_and_always(keeper, rules, tmp_path):
    """Red when the latch is not read in keeper mode (a record written while the rules ran starts the script)."""
    client = keeper.hello()
    rules.on_judge = lambda: write_pending("left by the server", tmp_path / "n1", console_id="n1")
    play, error = keeper.play(client)
    assert play is None and error.startswith("latched: ")
    keeper.tick(5)
    assert keeper.sent["n1"] == []


# ---- status ----------------------------------------------------------------------------


def test_keeper_status(keeper, rules):
    """Red when a keeper key goes, or ``bound`` is true for a pid with no hello."""
    keeper.hello(pid=100)
    rules.judge_answer = "parked: x"
    status = keeper.engine.status(100)
    assert (status["mode"], status["bound"], status["lease_s"]) == ("unattended", True, None)
    assert status["policy"] == {"code": "", "days_left": 9, "warn": False}
    for ident in ("n1", "o3"):
        assert status["ids"][ident]["refused"] == "parked: x" and status["ids"][ident]["park"] == {"parked": True}
    assert keeper.engine.status(200)["bound"] is False and keeper.engine.status()["bound"] is False


def test_window_status_has_no_new_key(tmp_path):
    """Red when a key is always added."""
    status = GuardEngine(lambda p: None, state=tmp_path / "w").status()
    assert set(status) == {"ok", "protocol", "features", "bound", "latched", "latch_reason", "latches", "ids", "lease_s",
                           "playing", "tail", "send_errors", "last_actions", "person_stops"}  # fmt: skip
    assert [set(entry) for entry in status["ids"].values()] == [
        {"digest", "latched", "latch_reason", "playing", "tail", "send_errors"}]  # fmt: skip
