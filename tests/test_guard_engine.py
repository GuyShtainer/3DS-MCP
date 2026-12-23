"""The play engine on a fake clock: no sockets, no terminal, no sleeping."""

import threading

import pytest

from threeds_mcp.guard import (
    TAIL_PACKETS,
    TICK_S,
    GuardEngine,
    KeyHandler,
    run_loop,
)
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.script import Step, press

A_PACKET = build_packet(["A"])


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float = TICK_S) -> None:
        self.now += seconds


def type_keys(handler, keys: str) -> None:
    """Type keys at a KeyHandler as a user who saw each prompt for over 300 ms before pressing Enter."""
    for key in keys:
        if (key in "\r\n" or (key.isdigit() and handler.mode == "choose")) and handler.prompting:
            ask = handler.asked()
            if ask is not None:
                ask.drawn_at = handler._clock() - 1.0  # drawn a second ago
        handler.handle(key)


class Rig:
    """An engine whose sends are recorded with the clock time of each."""

    def __init__(self) -> None:
        self.clock = FakeClock()
        self.sent: list[tuple[float, bytes]] = []
        self.engine = GuardEngine(
            lambda p: self.sent.append((self.clock.now, p)), self.clock, lambda: 5000.0, host="127.0.0.1",
            pid_alive=lambda pid: True,  # tests use made-up pids
        )

    def packets(self) -> list[bytes]:
        return [p for _, p in self.sent]

    def tick(self, count: int = 1) -> None:
        for _ in range(count):
            self.clock.advance()
            self.engine.tick()


@pytest.fixture
def rig():
    return Rig()


def leased(rig: Rig) -> Rig:
    rig.engine.grant(5)
    return rig


def test_no_lease_refuses_and_sends_nothing(rig):
    play, error = rig.engine.start_play(press("A"))
    assert play is None and error == "no lease"
    rig.tick(30)
    assert rig.sent == []


def test_expired_lease_is_no_lease(rig):
    rig.engine.grant(1)
    rig.clock.advance(61)
    assert rig.engine.lease_remaining() is None
    assert rig.engine.start_play(press("A"))[0] is None


def test_lease_bounds():
    engine = GuardEngine(lambda p: None)
    for bad in (0, 121, True, "5"):
        with pytest.raises(ValueError):
            engine.grant(bad)  # type: ignore[arg-type]
    engine.grant(1)
    engine.grant(120)


def test_one_packet_per_tick_then_exact_neutral_and_full_tail(rig):
    leased(rig)
    play, _ = rig.engine.start_play(press("A"))  # 6 ticks of A, 6 of neutral
    assert play is not None
    for expected in range(1, 13):
        rig.tick()
        assert len(rig.sent) == expected  # exactly one packet per tick
    assert rig.packets() == [A_PACKET] * 6 + [NEUTRAL_PACKET] * 6
    assert play.status == "done"
    rig.tick(200)  # the tail, then silence
    tail = rig.sent[12:]
    assert len(tail) == TAIL_PACKETS == 9
    assert all(p == NEUTRAL_PACKET for _, p in tail)
    times = [t for t, _ in tail]
    assert times[0] - rig.sent[11][0] <= TICK_S + 1e-6  # next tick
    for earlier, later in zip(times, times[1:]):
        assert 0.25 - 1e-6 <= later - earlier <= 0.25 + TICK_S + 1e-6
    assert times[-1] - times[0] <= 2.0 + TICK_S + 1e-6  # bounded
    count = len(rig.sent)
    rig.tick(300)
    assert len(rig.sent) == count  # idle is silent


def test_script_ending_on_a_held_button_still_ends_neutral(rig):
    leased(rig)
    rig.engine.start_play([Step(("A",), 100)])
    rig.tick(6)
    assert rig.packets() == [A_PACKET] * 6
    rig.tick()
    assert rig.packets()[-1] == NEUTRAL_PACKET  # the very next tick


def test_sent_ms_is_monotonic_one_per_step_at_each_first_packet(rig):
    leased(rig)
    play, _ = rig.engine.start_play([Step(("A",), 100), Step((), 50), Step(("B",), 17)])
    rig.tick(6 + 3 + 2)
    outcome = rig.engine.play_outcome(play)
    assert outcome.ok and len(outcome.sent_ms) == 3
    assert outcome.sent_ms == sorted(outcome.sent_ms)
    start = rig.sent[0][0]
    assert outcome.sent_ms == pytest.approx([start * 1000, (start + 6 * TICK_S) * 1000,
                                             (start + 9 * TICK_S) * 1000])  # fmt: skip
    assert (outcome.anchor_wall, outcome.anchor_mono) == (5000.0, start)


def test_abort_sends_neutral_at_once_and_ends_the_script(rig):
    leased(rig)
    play, _ = rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(5)
    before = len(rig.sent)
    rig.engine.abort("test")  # no tick in between
    assert len(rig.sent) == before + 1 and rig.packets()[-1] == NEUTRAL_PACKET
    assert play.status == "aborted"
    rig.tick(300)
    assert all(p == NEUTRAL_PACKET for p in rig.packets()[before:])
    assert A_PACKET not in rig.packets()[before:]


def test_new_play_cuts_the_tail_short_and_busy_is_refused(rig):
    leased(rig)
    rig.engine.start_play([Step(("A",), 17)])
    rig.tick(4)  # played, tail running
    assert rig.engine.status()["tail"]
    play, _ = rig.engine.start_play([Step(("B",), 100)])
    assert play is not None and not rig.engine.status()["tail"]
    assert rig.engine.start_play(press("A")) == (None, "busy: a script is already playing")
    rig.tick()
    assert rig.packets()[-1] == build_packet(["B"])


def test_invalid_script_is_refused_whole(rig):
    leased(rig)
    assert rig.engine.start_play([Step(("A",), 100), Step(("POWER",), 100)])[0] is None
    assert rig.engine.start_play([Step(("A",), 2000)] * 6)[0] is None
    rig.tick(10)
    assert rig.sent == []


def test_lease_expiring_mid_script_does_not_cut_it(rig):
    rig.engine.grant(1)
    rig.clock.advance(59.9)
    rig.engine.start_play([Step(("A",), 1000)])
    rig.tick(30)  # crosses the 60 s mark
    assert rig.engine.lease_remaining() is None
    rig.tick(40)
    assert rig.packets()[59] == A_PACKET and rig.packets()[60] == NEUTRAL_PACKET


@pytest.mark.parametrize("key", ["n", "e", "q"])
def test_stop_keys_abort_first_and_send_neutral(rig, key):
    leased(rig)
    handler = KeyHandler(rig.engine)
    play, _ = rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(3)
    count = len(rig.sent)
    handler.handle(key)
    assert len(rig.sent) == count + 1 and rig.packets()[-1] == NEUTRAL_PACKET
    assert play.status == "aborted"
    assert (rig.engine.lease_remaining() is None) == (key == "e")
    assert handler.quit == (key == "q")


def test_g_prompts_and_grants_only_inside_the_range(rig):
    handler = KeyHandler(rig.engine)
    for keys, minutes in (("g15\r", 15), ("g0\r", None), ("g121\r", None), ("g\r", None),
                          ("g9\x7f\x7f2\n", 2), ("g5\x1b", None)):  # fmt: skip
        rig.engine.end_lease()
        type_keys(handler, keys)
        remaining = rig.engine.lease_remaining()
        assert (remaining is None) if minutes is None else abs(remaining - minutes * 60) < 1, keys
    handler.handle("x")  # nothing else grants
    assert not handler.prompting


def test_no_other_key_grants(rig):
    handler = KeyHandler(rig.engine)
    for key in "abcdfhijklmoprstuvwxyz0123456789\r\x1b ":
        handler.handle(key)
    assert rig.engine.lease_remaining() is None


def test_shutdown_sends_three_neutrals_and_ends_the_script(rig):
    leased(rig)
    play, _ = rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(2)
    rig.engine.shutdown_neutral()
    assert rig.packets()[-3:] == [NEUTRAL_PACKET] * 3 and play.status == "aborted"
    count = len(rig.sent)
    rig.tick(100)
    assert len(rig.sent) == count


def test_send_errors_are_counted_not_swallowed(rig):
    def failing(_packet: bytes) -> None:
        raise OSError("network down")

    engine = GuardEngine(failing, rig.clock)
    engine.abort("x")
    assert engine.send_errors == 1 and "SEND ERROR" in engine.status()["last_actions"][0]


def test_status_and_last_ten_actions(rig):
    for i in range(15):
        rig.engine.abort(f"a{i}")
    status = rig.engine.status()
    assert "host" not in status and list(status["ids"]) == ["n1"] and len(status["last_actions"]) == 10
    assert status["lease_s"] is None and not status["playing"]


class ScriptedKeys:
    """Key source for run_loop: feeds scripted keys on the n-th poll, advancing the fake clock."""

    def __init__(self, clock: FakeClock, plan: dict[int, str]) -> None:
        self.clock, self.plan, self.calls = clock, plan, 0

    def poll(self, timeout: float):
        self.calls += 1
        self.clock.advance(max(timeout, 0.0) + 1e-6)
        return self.plan.get(self.calls)


def test_run_loop_handles_keys_and_q_ends_neutral(rig):
    leased(rig)
    rig.engine.start_play([Step(("A",), 2000)])
    rig.tick(3)
    handler = KeyHandler(rig.engine)
    keys = ScriptedKeys(rig.clock, {5: "q"})
    run_loop(rig.engine, handler, keys, threading.Event(), clock=rig.clock)
    assert handler.quit and keys.calls == 5
    assert rig.packets()[-1] == NEUTRAL_PACKET


def test_run_loop_stops_on_the_stop_event(rig):
    stop = threading.Event()
    stop.set()
    run_loop(rig.engine, KeyHandler(rig.engine), ScriptedKeys(rig.clock, {}), stop, clock=rig.clock)
    assert rig.sent == []


def test_shutdown_neutral_sends_the_spaced_step_and_the_settle_wait():
    from threeds_mcp.guard import GuardEngine
    from threeds_mcp.ir import NEUTRAL_PACKET

    sent: list[bytes] = []
    naps: list[float] = []
    engine = GuardEngine(sent.append, sleep=naps.append)
    engine.shutdown_neutral()
    assert sent.count(NEUTRAL_PACKET) >= 6
    assert naps[-3:] == [0.02, 0.02, 0.05]
