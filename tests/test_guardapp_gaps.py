"""Gaps of the guard app: a test run's time by a click, Stop, the latch lock, a connection that goes, and who is asked
what. The guard, its socket and the client are the real ones, each in the test's own state folder."""

from __future__ import annotations

import fcntl
import os
import threading
import time

import anyio
import pytest

from tests.test_guardapp_cards import (  # noqa: F401 - the last three are fixtures
    ME,
    OTHER,
    PRESS,
    Ask,
    buttons,
    client,
    engine_in,
    live,
    pid_box,
    press_button,
    shown,
    world,
)
from threeds_mcp import guardclient
from threeds_mcp.config import state_dir
from threeds_mcp.guard import KeyHandler, current_front
from threeds_mcp.guardapp import host, words
from threeds_mcp.guardapp.cards import LOST_HEADLINE, RUN_NAMES, Cards
from threeds_mcp.runcli.hwstart import RUNNER_NAME
from threeds_mcp.server.latchfiles import LATCH_LOCK_FILE

pytestmark = pytest.mark.anyio

RUNS = sorted(RUN_NAMES)
WANTS = "A test run you started wants the console."


async def gone(engine, client_) -> None:
    with anyio.fail_after(5):
        while engine.is_connected(client_):
            await anyio.sleep(0.01)


# ---------------------------------------------------------------- a test run
def test_the_runners_names_are_the_ones_that_get_time():
    from threeds_mcp.stress import real  # noqa: PLC0415

    with open(real.__file__, encoding="utf-8") as source:
        assert RUNNER_NAME in RUN_NAMES and 'name="3ds-mcp stress"' in source.read() and "3ds-mcp stress" in RUN_NAMES


@pytest.mark.parametrize("name", RUNS)
async def test_a_test_run_gets_time_by_a_click_and_loses_it_when_it_ends(live, pid_box, world, name):
    cards = world.cards(live.engine)
    async with client(pid_box, live, name=name) as runner:
        state = await shown(cards, "ask")
        assert state["headline"] == WANTS and buttons(state) == ["allow_120", "not_now"]
        assert state["card"]["title"] == "The test run you started."
        assert live.engine.lease_remaining() is None  # asking and looking give nothing
        result = press_button(cards, state, "allow_120")
        assert result["ok"] and result["text"] == "DONE. The test run has the console until 19:40."
        assert (await runner.status()).lease_s > 7100 and (await runner.play(PRESS)).ok
        assert cards.snapshot()["headline"] == "The test run you started has the console until 19:40."
        live.engine.end_lease()
        quiet = cards.snapshot()
        assert quiet["card"]["kind"] == "bound" and buttons(quiet) == ["allow_120"]
        assert press_button(cards, quiet, "allow_120")["ok"]
        bound = live.engine.bound_client()
    await gone(live.engine, bound)
    assert live.engine.lease_remaining() is None and live.engine.bound_client() is None


@pytest.mark.parametrize("name", ["3ds-mcp accept-calibration", "3ds-mcp something"])
async def test_any_other_name_is_a_helper_and_gets_no_time(live, pid_box, world, name):
    cards = world.cards(live.engine)
    async with client(pid_box, live, name=name):
        state = await shown(cards, "helper")
        assert buttons(state) == ["let_ask", "not_now"]
        assert not press_button(cards, state, "allow_120")["ok"]
        assert press_button(cards, state, "let_ask")["ok"]
        assert live.engine.lease_remaining() is None


async def test_a_test_run_takes_over_on_the_usual_card(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live, ME) as chat:
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        async with client(pid_box, live, OTHER, RUNS[0]):
            state = await shown(cards, "ask")
            assert state["headline"] == WANTS and buttons(state) == ["give_120", "not_now"]
            assert state["card"]["body"].startswith("This takes it from the chat opened at 16:02")
            assert press_button(cards, state, "give_120")["ok"]
            runner = live.engine.bound_client()
            assert runner.pid == OTHER
        await gone(live.engine, runner)
        pid_box[0] = ME
        assert (await chat.status()).lease_s is None


# ---------------------------------------------------------------- a Stop
@pytest.mark.parametrize("how", ["key", "button"])
def test_a_persons_stop_is_counted_before_the_play_is_cut(isolated_env, world, monkeypatch, how):
    engine = engine_in(state_dir())
    counted = []
    monkeypatch.setattr(engine, "abort", lambda *_a, **_k: counted.append(engine.person_stops) or True)
    if how == "key":
        KeyHandler(engine).handle("e")
    else:
        world.cards(engine).stop()
    assert counted == [1]


async def test_a_waiting_stop_ends_a_click_on_a_chat_that_is_gone(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live):
        state = await shown(cards, "ask")
        asker = live.engine.hello_clients()[0]
    await gone(live.engine, asker)
    cards.hurry()
    began = time.monotonic()
    result = press_button(cards, state, "allow_120")
    assert time.monotonic() - began < 0.5 and result["text"].startswith("NOT GIVEN.")


def test_the_reader_tells_of_a_stop_before_the_main_loop_takes_it():
    """Red when a Stop only waits in the queue behind a click that is itself waiting."""
    reads, writes = os.pipe()
    told: list[int] = []
    reader = host._Reader(reads, time.monotonic, lambda: told.append(reader.inbox.qsize()))  # noqa: SLF001
    try:
        os.write(writes, b'{"t": "click", "card": 1, "button": "allow_120"}\n{"t": "stop"}\n{"t": "quit"}\n')
        os.close(writes)
        assert reader.gone.wait(5)
    finally:
        os.close(reads)
    assert told == [1, 2] and reader.inbox.qsize() == 3


# ---------------------------------------------------------------- the latch lock
def test_an_unlock_gives_up_soon_on_a_latch_lock_held_elsewhere(isolated_env, world):
    engine = engine_in(state_dir())
    assert engine.set_latch("the link went quiet in a play")
    cards = world.cards(engine)
    state = cards.snapshot()
    holder = os.open(state_dir() / LATCH_LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    result: dict = {}
    click = threading.Thread(target=lambda: result.update(press_button(cards, state, "unlock")), daemon=True)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        click.start()
        click.join(4)
        waited = click.is_alive()
    finally:
        os.close(holder)
        click.join(15)
    assert not waited, "the click still waited for latch.lock after 4 s"
    assert not result["ok"] and result["text"].startswith("NOT UNLOCKED.") and engine.latch_state()[0]


# ---------------------------------------------------------------- a connection that goes
@pytest.mark.parametrize("drop", ["the chat", "the question"])
async def test_a_question_of_a_dropped_connection_leaves_the_window(live, pid_box, world, drop):
    cards = world.cards(live.engine)
    async with client(pid_box, live) as guard:
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        async with anyio.create_task_group() as tg:
            tg.start_soon(Ask().run, guard, "Write it?")
            state = await shown(cards, "question")
            if drop == "the chat":
                live.engine.drop_client(live.engine.bound_client())
            else:
                tg.cancel_scope.cancel()
        with anyio.fail_after(5):
            while live.engine.waiting_confirms():
                await anyio.sleep(0.01)
        after = cards.snapshot()
        assert after["card"] is None or after["card"]["kind"] not in ("question", "ran_out")
        assert not press_button(cards, state, "yes")["ok"]


@pytest.mark.parametrize(("after_s", "said"), [(2.0, True), (30.0, False)])
async def test_time_lost_right_after_done_is_said(live, pid_box, world, after_s, said):
    now = [0.0]
    cards = Cards(live.engine, wall=world.wall, processes=world.table.get, clock=lambda: now[0])
    async with client(pid_box, live):
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        given = live.engine.bound_client()
        assert cards.snapshot()["headline"] != LOST_HEADLINE
        now[0] = after_s
    await gone(live.engine, given)
    state = cards.snapshot()
    assert (state["headline"] == LOST_HEADLINE) is said and live.engine.lease_remaining() is None
    if said:
        assert "Nothing has time" in state["note"] and state["tone"] == "warn"
        cards.stop()
        assert cards.snapshot()["headline"] != LOST_HEADLINE


# ---------------------------------------------------------------- which guard answers
def test_each_guard_is_told_apart_and_gets_its_own_words(live):
    assert guardclient.status().get("front") is None and current_front() == words.WINDOW
    assert "press b in the guard window" in live.engine._refuse("play", 1)  # noqa: SLF001
    live.engine.front = words.APP
    assert current_front() == words.APP
    refusal = live.engine._refuse("play", 1)  # noqa: SLF001
    assert 'click "Allow 2 hours" in the guard app' in refusal and "press b" not in refusal


def test_no_guard_and_a_keeper_name_both():
    assert words.front_of({"ok": False, "reachable": False}) == words.UNKNOWN
    assert words.front_of({"ok": True, "mode": "unattended"}) == words.UNKNOWN
    for text in (words.give_time("", 5), words.unlock(""), words.allow_client(""), words.stress_time("")):
        assert "guard app" in text and "guard window" in text
    for text in (words.give_time(words.APP, 5), words.unlock(words.APP), words.stress_time(words.APP)):
        assert "guard app" in text and "guard window" not in text and "press" not in text
    assert words.give_time(words.WINDOW, 5, "x") == "press g for at least 5 min (pick x if the chooser opens)"
