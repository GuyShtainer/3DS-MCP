"""A machine that slept, and consoles that come and go (brief UN-U1a-3; UNATTENDED-PLAN 6.1 K8, K9).

K8 rows run the ticker on two fake clocks; K9 rows run the keeper with loopback receivers. Each test names the change that
must turn it red. Every id, path and address is made up.
"""

import json
import threading
import time

import pytest

from threeds_mcp import guardclient
from threeds_mcp.config import guard_socket_path
from threeds_mcp.guard import TICK_S, GuardEngine
from threeds_mcp.hostdigest import host_digest
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import Step
from threeds_mcp.unattended import keeper as keeper_module
from threeds_mcp.unattended.keeper import SLEPT_REASON, KeeperParts, KeeperTicker, sleep_seconds
from tests.conftest import UdpReceiver
from tests.test_guard_binding import hello
from tests.test_guard_engine import FakeClock
from tests.test_guard_server import raw_request, wait_until
from tests.test_unattended_keeper import Harness
from tests.test_unattended_rules import HOSTS

A_PACKET = build_packet(["A"])
MOVED = "192.0.2.4"  # where n1 goes; its receiver is "spare"


# ---- a sleep (K8) ----------------------------------------------------------------


class Sleeper:
    """Two consoles on one engine, a tick clock and a sleep clock, both fake."""

    def __init__(self, tmp_path):
        self.clock, self.sleep_clock = FakeClock(), FakeClock()
        self.sent = {"n1": [], "o3": []}
        self.engine = GuardEngine(self.sent["n1"].append, self.clock, lambda: 5000.0, host=HOSTS["n1"], state=tmp_path / "n1",
                                  phase0=True, pid_alive=lambda pid: True, console_id="n1", sleep=lambda s: None)  # fmt: skip
        self.o3 = self.engine.add_console("o3", self.sent["o3"].append, HOSTS["o3"], tmp_path / "o3")
        self.engine.grant(5)
        self.folders = {"n1": tmp_path / "n1", "o3": tmp_path / "o3"}
        self.ticker = KeeperTicker(self.engine, self.clock, self.sleep_clock)

    def play(self, console_id):
        play, error = self.engine.play_for(1, None, [Step(("A",), 1000)], console_id, host_digest(console_id, HOSTS[console_id]))
        assert play is not None, error
        return play

    def step(self, awake=TICK_S, asleep=0.0):
        self.clock.advance(awake)
        self.sleep_clock.advance(awake + asleep)
        self.ticker.step(self.clock())

    def latched(self, console_id):
        return self.engine.member(console_id).latch_state()[0]

    def on_disk(self, console_id):
        path = self.folders[console_id] / "latch.json"
        return json.loads(path.read_text(encoding="utf-8"))["reason"] if path.exists() else None


@pytest.fixture
def sleeper(tmp_path):
    return Sleeper(tmp_path)


def test_k8_a_sleep_during_a_play_aborts_it_and_latches(sleeper):
    """Red when only the tick clock is read (K8), or when every console is latched (K8b: o3 is idle)."""
    play = sleeper.play("n1")
    for _ in range(3):
        sleeper.step()
    assert sleeper.sent["n1"] == [A_PACKET] * 3
    sleeper.step(asleep=60)
    assert play.status == "aborted" and play.reason == SLEPT_REASON
    for _ in range(5):
        sleeper.step()
    assert sleeper.sent["n1"][:3] == [A_PACKET] * 3 and len(sleeper.sent["n1"]) > 3
    assert set(sleeper.sent["n1"][3:]) == {NEUTRAL_PACKET}  # the script's next packet never goes out
    assert sleeper.latched("n1") and sleeper.on_disk("n1") == SLEPT_REASON
    assert not sleeper.latched("o3") and sleeper.on_disk("o3") is None and sleeper.sent["o3"] == []


def test_k8c_a_sleep_with_nothing_playing_latches_nothing(sleeper):
    """Red when the latch does not ask for a play."""
    sleeper.step()
    sleeper.step(asleep=3600)
    assert not sleeper.latched("n1") and not sleeper.latched("o3") and sleeper.sent == {"n1": [], "o3": []}
    play = sleeper.play("n1")
    sleeper.step()
    assert sleeper.sent["n1"] == [A_PACKET] and play.status is None


def test_k8d_a_plain_stall_aborts_and_does_not_latch(sleeper):
    """Red when a late tick and a sleep are handled the same way."""
    play = sleeper.play("n1")
    sleeper.step()
    sleeper.step(awake=1.0)
    assert play.status == "aborted" and play.reason.startswith("stall: ")
    assert not sleeper.latched("n1") and sleeper.on_disk("n1") is None


def test_a_hold_between_the_two_clock_reads_is_not_a_sleep(sleeper):
    """Red when one read of the tick clock is paired with the sleep clock: a thread held up between them latches."""
    real = sleeper.sleep_clock

    def held_up():
        sleeper.clock.advance(0.5)  # the thread waits here; both clocks run on
        real.advance(0.5)
        return real()

    play = sleeper.play("n1")
    sleeper.ticker._sleep_clock = held_up
    sleeper.ticker.step(sleeper.clock())
    assert not sleeper.latched("n1") and play.reason != SLEPT_REASON


def test_close_if_idle_changes_nothing_while_a_script_plays(sleeper):
    """Red when a playing engine is marked closing, or a script can start after True."""
    play = sleeper.play("o3")
    assert sleeper.engine.close_if_idle() is False
    sleeper.step()
    assert sleeper.sent["o3"] == [A_PACKET] and play.status is None
    sleeper.engine.abort("test")
    assert sleeper.engine.close_if_idle() is True
    for console_id in ("n1", "o3"):
        assert sleeper.engine.member(console_id).start_play([Step((), 100)]) == (None, "guard is shutting down")


# ---- consoles that come and go (K9) ----------------------------------------------


class Changes(Harness):
    """The keeper harness, with a spare receiver at ``MOVED`` and the console list this test's to change."""

    def __init__(self, tmp_path, capsys):
        super().__init__(tmp_path, capsys)
        self.ident_of[MOVED] = "spare"
        self.rx["spare"] = UdpReceiver()
        self.tries["spare"] = 0

    def look(self):
        """Let one console look fall due."""
        self.world.clock.advance(keeper_module.CONSOLE_LOOK_S)

    def rebuilt(self, count=2):
        """Wait until the keeper has served ``count`` times."""
        assert wait_until(lambda: self.log().count("keeper: serving") >= count), self.log()

    def send(self, client, ident, host, ms=100):
        """One play of A at ``host``; asks again while the router thread has not read that host yet."""
        request = {"op": "play", "token": client.reply["token"], "id": ident, "digest": host_digest(ident, host),
                   "script": [{"buttons": ["A"], "ms": ms}]}  # fmt: skip
        deadline = time.monotonic() + 3
        while True:
            reply = raw_request(guard_socket_path(), json.dumps(request).encode() + b"\n")
            if "gateway_unreadable" not in reply.get("error", "") or time.monotonic() > deadline:
                return reply
            time.sleep(0.02)


@pytest.fixture
def changes(isolated_env, tmp_path, capsys):
    made = Changes(tmp_path, capsys)
    yield made
    made.close()
    text = made.log()
    assert MOVED not in text and not any(host in text for host in HOSTS.values()), text
    assert "/" not in text, text


def test_k9a_an_added_console_plays(changes):
    """Red when the console list is read only at the start."""
    changes.world.consoles = {"n1": HOSTS["n1"]}
    changes.start()
    changes.world.consoles = dict(HOSTS)
    changes.look()
    changes.rebuilt()
    client = hello(guard_socket_path())
    assert changes.send(client, "o3", HOSTS["o3"])["status"] == "done"
    assert A_PACKET in changes.rx["o3"].drain(0.5)
    assert changes.end() == 0
    client.close()


def test_k9b_a_moved_console_is_refused_then_served_at_its_new_address(changes):
    """Red when the old sender is kept."""
    changes.start()
    client = hello(guard_socket_path())
    changes.world.consoles = {**HOSTS, "n1": MOVED}
    assert changes.send(client, "n1", HOSTS["n1"])["error"].startswith("console_changed: ")  # before any look
    changes.look()
    changes.rebuilt()
    client.close()
    changes.clear()
    client = hello(guard_socket_path())
    assert changes.send(client, "n1", MOVED)["status"] == "done"
    assert A_PACKET in changes.rx["spare"].drain(0.5)
    assert changes.rx["n1"].drain(0.2) == []
    assert changes.end() == 0
    client.close()


def test_k9c_a_disabled_console_is_gone(changes):
    """The same path as K9a."""
    changes.start()
    changes.world.consoles = {"n1": HOSTS["n1"]}
    changes.look()
    changes.rebuilt()
    client = hello(guard_socket_path())
    assert changes.send(client, "o3", HOSTS["o3"]) == {"ok": False, "error": "this guard does not serve that console"}
    assert changes.send(client, "n1", HOSTS["n1"])["status"] == "done"
    assert changes.end() == 0
    client.close()


def test_k9d_a_play_that_runs_ends_before_the_rebuild(changes):
    """Red when the keeper closes without asking whether a script plays."""
    changes.world.consoles = {"n1": HOSTS["n1"]}
    changes.start()
    client = hello(guard_socket_path())
    replies = []
    playing = threading.Thread(target=lambda: replies.append(changes.send(client, "n1", HOSTS["n1"], ms=500)))
    playing.start()
    assert wait_until(lambda: A_PACKET in changes.rx["n1"].drain(0.05))
    changes.world.consoles = dict(HOSTS)
    changes.look()
    playing.join(5)
    assert replies[0]["status"] == "done", replies
    changes.rebuilt()
    client.close()
    client = hello(guard_socket_path())
    assert client.reply["ok"] is True and changes.send(client, "o3", HOSTS["o3"])["status"] == "done"
    assert changes.end() == 0
    client.close()


def test_no_console_left_stays_up_and_serves_again(changes):
    """Red when an empty list ends the keeper, or it is not looked at again."""
    changes.start()
    changes.world.consoles = {}
    changes.look()
    assert wait_until(lambda: "no console to serve" in changes.log())
    assert not guard_socket_path().exists() and changes.thread.is_alive()
    changes.world.consoles = dict(HOSTS)
    changes.rebuilt()
    assert changes.end() == 0


def test_two_consoles_on_one_host_do_not_rebuild_for_ever(changes):
    """Red when the list is compared without leaving those two out, as ``build`` does."""
    changes.world.consoles = {"n1": HOSTS["n1"], "m2": HOSTS["n1"], "o3": HOSTS["o3"]}
    changes.start()
    for _ in range(3):
        changes.look()
        time.sleep(0.25)
    assert changes.log().count("keeper: serving") == 1 and "building again" not in changes.log()
    assert changes.end() == 0


def test_a_latch_that_is_only_in_memory_holds_the_rebuild(changes, monkeypatch):
    """Red when the engines are made new from disk and so forget the latch."""
    monkeypatch.setattr(GuardEngine, "_persist_latch", lambda self: False)  # a disk that takes nothing
    changes.world.consoles = {"n1": HOSTS["n1"]}
    changes.start()
    client = hello(guard_socket_path())
    latch = json.dumps({"op": "latch", "id": "n1", "reason": "made up"}).encode() + b"\n"
    assert raw_request(guard_socket_path(), latch) == {"ok": True, "persisted": False}
    changes.world.consoles = dict(HOSTS)
    changes.look()
    assert wait_until(lambda: "is not on disk" in changes.log())
    assert changes.send(client, "n1", HOSTS["n1"])["error"].startswith(("latched: ", "parked: latched_wait: "))
    assert guardclient.status()["ids"]["n1"]["latched"] is True
    assert "o3" not in guardclient.status()["ids"]
    assert "building again" not in changes.log()
    assert changes.end() == 0
    client.close()


# ---- the keeper's own wiring -----------------------------------------------------


def test_a_sleep_during_a_play_of_the_keeper_latches(changes):
    """Red when ``serve`` makes a plain ``Ticker``, or gives it the wrong clock."""
    slept = [0.0]
    changes.parts.ticker_sleep_clock = lambda: time.monotonic() + slept[0]
    changes.start()
    client = hello(guard_socket_path())
    replies = []
    playing = threading.Thread(target=lambda: replies.append(changes.send(client, "n1", HOSTS["n1"], ms=2000)))
    playing.start()
    assert wait_until(lambda: A_PACKET in changes.rx["n1"].drain(0.05))
    slept[0] = 60.0
    playing.join(5)
    assert replies[0]["status"] == "aborted" and replies[0]["error"] == SLEPT_REASON, replies
    # the reply can come before the latch is on the disk: the same locked section writes it just after the abort
    assert wait_until((changes.world.folder("n1") / "latch.json").exists)
    assert not (changes.world.folder("o3") / "latch.json").exists()
    assert "latched n1" in changes.log()
    assert changes.end() == 0
    client.close()


def test_the_ticker_reads_the_real_sleep_clock():
    """Red when the default of ``ticker_sleep_clock`` is a clock that stands still in a sleep."""
    assert KeeperParts().ticker_sleep_clock is sleep_seconds


def test_the_router_is_read_again_right_after_a_sleep(changes, monkeypatch):
    """Red when the router thread waits its 30 s on a clock that stands still in a sleep."""
    monkeypatch.setattr(keeper_module, "ROUTER_POLL_S", 0.05)
    changes.start()
    assert wait_until(lambda: len(changes.world.reads) == len(HOSTS))
    time.sleep(0.2)
    assert len(changes.world.reads) == len(HOSTS)
    changes.world.clock.advance(keeper_module.ROUTER_REFRESH_S)
    assert wait_until(lambda: len(changes.world.reads) == 2 * len(HOSTS))
    assert changes.end() == 0
