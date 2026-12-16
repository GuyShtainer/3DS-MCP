"""X3a: the fake test app (``tests/fakes/monkey_app.py``) that the B2 explore lanes run against.

A state machine fed by played ``Step``s: a chord (ZL and ZR held, one chord key newly pressed) fires a trigger; anything else
is noise. Fakes only: no console, no emulator.
"""

from __future__ import annotations

import anyio
import pytest

from tests.fakes.gdb import FakeNextAppStub
from tests.fakes.monkey_app import (
    CRASH_PC,
    FUNCTIONS,
    HOME_PIXELS,
    MonkeyApp,
    MonkeyGuard,
    chord_steps,
    pixels_of_png,
)
from threeds_mcp.gdb.rsp import parse_stop
from threeds_mcp.screens.templates import matches
from threeds_mcp.script import Step

pytestmark = pytest.mark.anyio

FAULT = ("ZL", "ZR", "A")
HANG = ("ZL", "ZR", "B")
USER_BREAK = ("ZL", "ZR", "RIGHT")
PANIC = ("ZL", "ZR", "START")
EXIT = ("ZL", "ZR", "SELECT")


def play(app: MonkeyApp, chord: tuple[str, ...]) -> None:
    for step in chord_steps(chord):
        app.feed(step)


# ---- the triggers ---------------------------------------------------------------------------------
@pytest.mark.parametrize(
    ("chord", "state", "signal", "r0"),
    [(FAULT, "fault", 0x0B, None), (PANIC, "panic", 0x02, 0), (USER_BREAK, "user_break", 0x02, 2), (EXIT, "exited", None, None)],
)
def test_each_trigger_answers_its_stop(chord, state, signal, r0) -> None:
    app = MonkeyApp()
    play(app, chord)
    assert app.state == state
    reply = app.stop_reply()
    if signal is None:  # the process ended: Luma pushes W00
        assert reply == b"W00"
        assert [p.name for p in app.processes()] == []
        return
    stop = parse_stop(reply)
    assert stop.signal == signal
    if r0 is None:
        assert stop.registers["pc"] == CRASH_PC
        assert FUNCTIONS["kit_crash_here"][0] <= CRASH_PC < FUNCTIONS["kit_crash_here"][0] + FUNCTIONS["kit_crash_here"][1]
    else:
        assert stop.registers["r0"] == r0
        assert app.stop.function == ("kit_panic_here" if r0 == 0 else "kit_break_here")


def test_input_after_a_stop_changes_nothing_and_is_counted() -> None:
    app = MonkeyApp()
    play(app, FAULT)
    before = (app.state, app.frame)
    play(app, HANG)
    assert (app.state, app.frame) == before
    assert app.inputs_after_stop == len(chord_steps(HANG))


def test_a_chord_needs_a_new_press_and_both_zl_and_zr() -> None:
    app = MonkeyApp()
    app.feed(Step(("ZL", "ZR", "A")))  # all three arrive in one step: A is newly pressed
    assert app.state == "fault"
    app = MonkeyApp()
    for names in (("ZL", "A"), ("ZR", "A"), ("A",), ("ZL", "ZR"), ("ZL", "ZR", "L", "R", "A")):  # no chord, or L+R (picture modes)
        app.feed(Step(names))
        app.feed(Step(()))
    assert app.state == "running"
    app.feed(Step(("ZL", "ZR", "A")))
    app.feed(Step(("ZL", "ZR", "A")))  # held on: a second step is not a new press
    assert app.state == "fault" and app.inputs_after_stop == 1


def test_two_chord_keys_in_one_step_are_nothing() -> None:
    app = MonkeyApp()
    app.feed(Step(("ZL", "ZR", "A", "B")))
    assert app.state == "running"


# ---- the probe hang -------------------------------------------------------------------------------
def test_probe_hang_freezes_frame_counter_and_names_both_threads() -> None:
    app = MonkeyApp()
    for _ in range(5):
        app.feed(Step(()))
    running = app.frame
    assert running > 0
    play(app, HANG)
    frozen = app.frame
    for _ in range(20):
        app.feed(Step(("X",)))
        app.tick(1000)
    assert app.state == "hung" and app.frame == frozen
    assert app.frame_word() == frozen.to_bytes(4, "little")
    rows = app.thread_rows()
    assert [name for name, _ in rows] == ["kit_deadlock_a", "kit_deadlock_b", "threadJoin"]
    for name, pc in rows:
        start, size = FUNCTIONS[name]
        assert start <= pc < start + size
    assert [p.name for p in app.processes()] == ["0MCPTEST"]  # still listed: a hang is not an exit


def test_a_running_app_counts_frames() -> None:
    app = MonkeyApp()
    first = app.frame
    app.tick(1000)
    assert app.frame > first


# ---- the two switches -----------------------------------------------------------------------------
async def test_close_fails_switch_keeps_the_app_listed() -> None:
    app = MonkeyApp()
    play(app, HANG)
    app.close_fails = True
    assert app.close() is False
    assert [p.name for p in app.processes()] == ["0MCPTEST"] and app.state == "hung"
    app.close_fails = False
    assert app.close() is True
    assert app.processes() == [] and app.state == "closed"


def test_close_of_a_healthy_app_works_even_with_the_switch() -> None:
    app = MonkeyApp()
    app.close_fails = True
    assert app.close() is True  # the switch models a deadlocked main thread: only a hung app refuses
    assert app.processes() == []


def test_left_switch_makes_link_shots_match_home_menu() -> None:
    app = MonkeyApp()
    template = pixels_of_png(app.link_shot_png())  # inside the app: not HOME
    assert not matches(template, HOME_PIXELS)
    app.left = True
    assert matches(pixels_of_png(app.link_shot_png()), HOME_PIXELS)
    app.left = False
    assert not matches(pixels_of_png(app.link_shot_png()), HOME_PIXELS)


def test_shots_change_while_alive_and_freeze_while_hung() -> None:
    app = MonkeyApp()
    a = app.link_shot_png()
    app.tick(1000)
    assert app.link_shot_png() != a
    play(app, HANG)
    b = app.link_shot_png()
    app.tick(5000)
    assert app.link_shot_png() == b


# ---- noise ----------------------------------------------------------------------------------------
def test_noise_never_triggers() -> None:
    import random

    rng = random.Random(7)
    keys = ["A", "B", "X", "Y", "L", "R", "ZL", "ZR", "START", "SELECT", "UP", "DOWN", "LEFT", "RIGHT"]
    app = MonkeyApp()
    for _ in range(10_000):
        held = tuple(rng.sample(keys, rng.choice((0, 1, 1, 1, 2))))
        if "ZL" in held and "ZR" in held:  # a chord base: ZL+ZR with another key is the trigger, not noise
            held = tuple(k for k in held if k not in ("ZL", "ZR"))
        app.feed(Step(held, touch=(rng.randrange(320), rng.randrange(240))) if rng.random() < 0.2 else Step(held))
    assert app.state == "running" and app.inputs_after_stop == 0
    assert app.inputs_seen == 10_000


# ---- over the socket stub and the fake guard ------------------------------------------------------
async def _stop_seen(stub: FakeNextAppStub, app: MonkeyApp) -> bytes:
    """Connect a bare client, let the app announce itself, and return the payload of the one packet that arrives."""
    async with await anyio.connect_tcp("127.0.0.1", stub.port) as client:
        with anyio.fail_after(3):
            while not stub._streams:
                await anyio.sleep(0.01)
            await app.announce(stub)
            data = b""
            while b"#" not in data or len(data) < data.index(b"#") + 3:
                data += await client.receive()
        return data[data.index(b"$") + 1 : data.index(b"#")]


async def test_announce_pushes_the_fault_as_luma_would() -> None:
    stub = FakeNextAppStub()
    app = MonkeyApp(pid=stub.app_pid)
    async with stub.serving():
        play(app, FAULT)
        reply = await _stop_seen(stub, app)
    stop = parse_stop(reply)
    assert stop.signal == 0x0B and stop.registers["pc"] == CRASH_PC and stop.pid == stub.app_pid


async def test_announce_of_a_hang_prepares_two_threads_and_a_frozen_counter() -> None:
    stub = FakeNextAppStub()
    app = MonkeyApp(pid=stub.app_pid)
    async with stub.serving():
        play(app, HANG)
        await app.announce(stub)  # nothing to push: a hang is silent
    assert len(stub.thread_ids) == 3
    assert stub.memory[0x100000][:4] == app.frame.to_bytes(4, "little")


async def test_the_guard_feeds_the_app_the_steps_it_plays() -> None:
    app = MonkeyApp()
    guard = MonkeyGuard(app)
    outcome = await guard.play(chord_steps(FAULT))
    assert outcome.ok and app.state == "fault" and len(guard.plays) == 1
    guard.bound = False
    refused = await guard.play(chord_steps(HANG))
    assert not refused.ok and app.inputs_after_stop == 0  # a refused play never reaches the app
