"""The guard app's cards (GUARD-APP-PLAN section 7, rows 1-9): what is shown and what a click does.

The cards read an injected process table and wall clock, so no test waits for a process to grow old. The guard, its
socket, the client, the gate and the lock files are the real ones, each in the test's own state folder.
"""

from __future__ import annotations

import fcntl
import io
import json
import os
import threading
import time
from contextlib import asynccontextmanager

import anyio
import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.server_helpers import console_specs
from tests.test_guard_server import LiveGuard
from threeds_mcp import guard as guard_module
from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guard import GuardEngine
from threeds_mcp.guardapp.cards import Cards, ProcessInfo, ps_process
from threeds_mcp.run.unknowns import UnknownLedger
from threeds_mcp.script import Step
from threeds_mcp.server.app import assemble
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.calaccept import accepted_digest, confirm_and_record
from threeds_mcp.server.gate import ServerIdentity

pytestmark = pytest.mark.anyio

SERVE = "3ds-mcp serve"
ME, OTHER = os.getpid(), os.getppid()  # two live processes: the lock file's holder must be alive
PRESS = [Step(("A",), 100)]


def at(hour: int, minute: int) -> float:
    return time.mktime((2026, 1, 15, hour, minute, 0, 0, 0, -1))


class World:
    """The wall clock and the process table: chat A opened 16:02, chat B opened 17:23; both servers are 5 minutes old."""

    def __init__(self) -> None:
        self.now = at(17, 40)
        self.table = {
            ME: ProcessInfo(100, self.now - 300),
            OTHER: ProcessInfo(200, self.now - 300),
            100: ProcessInfo(1, at(16, 2)),
            200: ProcessInfo(1, at(17, 23)),
        }

    def wall(self) -> float:
        return self.now

    def cards(self, engine: GuardEngine) -> Cards:
        return Cards(engine, wall=self.wall, processes=self.table.get)


@pytest.fixture
def world() -> World:
    return World()


@pytest.fixture
def live(udp_receiver, isolated_env):
    with LiveGuard(udp_receiver, guard_socket_path()) as running:
        yield running


def buttons(state: dict) -> list[str]:
    return [b["id"] for b in state["card"]["buttons"]] if state["card"] else []


async def shown(cards: Cards, kind: str) -> dict:
    """The next snapshot whose card is of ``kind``."""
    with anyio.fail_after(5):
        while True:
            state = cards.snapshot()
            if state["card"] and state["card"]["kind"] == kind:
                return state
            await anyio.sleep(0.01)


def press_button(cards: Cards, state: dict, button: str) -> dict:
    return cards.click(state["card"]["id"], button)


@asynccontextmanager
async def client(pid_box: list[int], live: LiveGuard, pid: int = ME, name: str = SERVE):
    """A real AsyncGuard that has said hello as ``pid`` (the socket compares the claimed pid with the peer's)."""
    guard = AsyncGuard(live.server.path)
    pid_box[0] = pid
    assert await guard.hello(pid=pid, name=name, code="KQZT")
    try:
        yield guard
    finally:
        with anyio.CancelScope(shield=True):
            await guard.aclose()


@pytest.fixture
def pid_box(live, monkeypatch) -> list[int]:
    """The pid the guard's socket sees for the next hello or question: one test process plays two servers."""
    box = [ME]
    monkeypatch.setattr(live.server, "_peer_pid_of", lambda _conn: box[0])
    return box


class Ask:
    """One question asked over the socket, run beside the test."""

    def __init__(self) -> None:
        self.answer = None

    async def run(self, guard: AsyncGuard, question: str, timeout_s: float = 30) -> None:
        self.answer = await guard.confirm(question, "n3ds_t_tool", timeout_s)

    async def done(self):
        with anyio.fail_after(10):
            while self.answer is None:
                await anyio.sleep(0.01)
        return self.answer


# ---------------------------------------------------------------- rows 1-4: asking and time
async def test_one_click_binds_and_gives_time(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live) as guard:
        assert not (await guard.play(PRESS)).ok
        state = await shown(cards, "ask")
        assert buttons(state) == ["allow_120", "allow_30", "not_now"]
        assert state["card"]["title"] == "The chat opened at 16:02." and state["card"]["ring"]
        result = press_button(cards, state, "allow_120")
        status = await guard.status()
        assert status.bound and 7190 < status.lease_s <= 7200
        assert result["ok"] and result["text"] == "DONE. The chat has the console until 19:40."
        running = cards.snapshot()
        assert running["headline"] == "The chat opened at 16:02 has the console until 19:40."
        assert running["card"]["kind"] == "running" and running["card"]["body"] == "Now: nothing"
        assert (await guard.play(PRESS)).ok


async def test_a_first_hello_at_startup_is_no_question_but_the_second_is(live, pid_box, world):
    world.table[ME] = ProcessInfo(100, world.now - 5)
    cards = world.cards(live.engine)
    async with client(pid_box, live):
        state = cards.snapshot()
        assert state["card"] is None and state["headline"] == "Ready. Nobody has time on the console."
    async with client(pid_box, live):
        first = await shown(cards, "ask")
        assert cards.snapshot()["card"]["id"] == first["card"]["id"]  # one card, not a new one per look


async def test_a_click_goes_to_the_newest_hello_of_the_asker(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live):
        old_card = await shown(cards, "ask")
        async with client(pid_box, live) as again:
            assert press_button(cards, old_card, "allow_120")["ok"]
            assert (await again.status()).bound and (await again.status()).lease_s > 7000


async def test_stop_then_allow_again_with_no_new_hello(live, pid_box, world, udp_receiver):
    cards = world.cards(live.engine)
    async with client(pid_box, live) as guard:
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        played = []

        async def long_play() -> None:
            played.append(await guard.play([Step(("A",), 2000)]))

        async with anyio.create_task_group() as tg:
            tg.start_soon(long_play)
            with anyio.fail_after(5):
                while not live.engine.status()["playing"]:
                    assert not played, played
                    await anyio.sleep(0.01)
            assert cards.snapshot()["card"]["body"] == "Now: sending buttons"
            udp_receiver.drain(0.05)
            result = cards.stop()
        assert result == {"t": "result", "card": 0, "button": "stop", "ok": True, "text": "STOPPED. Neutral was sent."}
        assert not played[0].ok and udp_receiver.drain(0.2)  # neutral went out after the abort
        assert (await guard.status()).lease_s is None
        assert (await guard.play(PRESS)).error == "no lease"
        state = cards.snapshot()
        assert state["headline"] == "STOPPED. Neutral was sent." and state["card"]["kind"] == "bound"
        assert buttons(state) == ["allow_120", "allow_30"] and not state["card"]["ring"]
        assert press_button(cards, state, "allow_30")["ok"]
        assert 1790 < (await guard.status()).lease_s <= 1800
        assert cards.snapshot()["headline"].startswith("The chat opened at 16:02 has the console")


async def test_not_now_keeps_that_chat_quiet_and_a_gone_card_does_nothing(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live):
        state = await shown(cards, "ask")
        assert press_button(cards, state, "not_now")["ok"]
        assert cards.snapshot()["card"] is None
        stale = press_button(cards, state, "allow_120")
        assert not stale["ok"] and live.engine.lease_remaining() is None and live.engine.bound_client() is None
    async with client(pid_box, live):
        again = await shown(cards, "ask")
        assert not again["card"]["ring"] and cards.marks() == {"again": 0, "not_now": 1}


async def test_the_result_names_the_chat_of_the_drawn_card_not_a_later_asker(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live, ME):
        state = await shown(cards, "ask")
        async with client(pid_box, live, OTHER):  # asks after the card was drawn
            result = press_button(cards, state, "not_now")
            assert result["ok"] and result["pid"] == ME
            assert "pid" not in press_button(cards, state, "not_now")  # a gone card is about no one
    assert "pid" not in cards.stop()


# ---------------------------------------------------------------- rows 5-6: two chats, a helper
def gate_for(live: LiveGuard, pid: int):
    """A real gate (lock file, hello, guard checks) over a real AsyncGuard, with fakes for the console."""
    rig = make_rig(loaded(state_dir(), ""), fence_allow_all=True)
    rig.console.guard = AsyncGuard(live.server.path)
    registry, gate = assemble(rig.console, identity=ServerIdentity(pid, SERVE, "KQZT"), extra_specs=console_specs(),
                              directory=state_dir())  # fmt: skip
    return registry.build_mcp(), gate, rig.console.guard


async def press_tool(pid_box: list[int], pid: int, mcp) -> str:
    pid_box[0] = pid
    return (await mcp.call_tool("n3ds_t_press", {})).content[0].text


async def test_the_second_chat_takes_over_after_the_first_lets_go_of_the_lock(live, pid_box, world):
    mcp_a, gate_a, guard_a = gate_for(live, ME)
    mcp_b, gate_b, guard_b = gate_for(live, OTHER)
    cards = world.cards(live.engine)
    try:
        await press_tool(pid_box, ME, mcp_a)  # A takes the lock, says hello, has no time yet
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        live.engine.end_lease()  # A's time ran out; it used the console 10 minutes ago
        lock_file = gate_a.lock.path
        record = json.loads(lock_file.read_text())
        record["last_used_wall"] = world.now - 600
        lock_file.write_text(json.dumps(record))

        await press_tool(pid_box, OTHER, mcp_b)  # refused by the lock, before any hello
        state = cards.snapshot()
        assert state["card"]["kind"] == "bound"  # no card for B
        assert state["note"] == ("The chat opened at 16:02 still holds the console. It lets go by 18:00, or tell "
                                 "Claude in that chat: let the console go.")  # fmt: skip

        gate_a.release_lock()
        await press_tool(pid_box, OTHER, mcp_b)
        record = json.loads(lock_file.read_text())
        record["pid"] = OTHER  # both gates live in this process; in life each server has its own
        lock_file.write_text(json.dumps(record))
        state = await shown(cards, "ask")
        assert state["card"]["title"] == "The chat opened at 17:23." and state["note"] == ""

        asked = Ask()
        async with anyio.create_task_group() as tg:
            pid_box[0] = ME
            tg.start_soon(asked.run, guard_a, "May chat A write?")
            with anyio.fail_after(5):
                while live.engine.active_confirm() is None:
                    await anyio.sleep(0.01)
            assert press_button(cards, state, "allow_120")["ok"]
        assert not asked.answer.yes and asked.answer.reason == "taken over"
        assert live.engine.bound_client().pid == OTHER and live.engine.lease_remaining() > 7000
    finally:
        await guard_a.aclose()
        await guard_b.aclose()
        gate_a.release_lock()
        gate_b.release_lock()


async def test_taking_a_running_console_says_so_and_ends_its_question(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live, ME) as first:
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        async with client(pid_box, live, OTHER) as second:
            state = await shown(cards, "ask")
            assert state["headline"] == "Another chat wants the console."
            assert state["card"]["body"] == ("This takes it from the chat opened at 16:02, and answers its open "
                                             "questions with no.")  # fmt: skip
            assert buttons(state) == ["give_120", "not_now"]
            asked = Ask()
            async with anyio.create_task_group() as tg:
                pid_box[0] = ME
                tg.start_soon(asked.run, first, "May chat A write?")
                with anyio.fail_after(5):
                    while live.engine.active_confirm() is None:
                        await anyio.sleep(0.01)
                assert press_button(cards, state, "give_120")["ok"]  # the takeover card stays clickable
            assert asked.answer.reason == "taken over"
            pid_box[0] = OTHER
            assert (await second.status()).bound and (await second.status()).lease_s > 7000
            pid_box[0] = ME
            assert not (await first.status()).bound
            assert cards.snapshot()["card"]["kind"] == "running"  # the chat that lost it does not ask by itself


@pytest.mark.parametrize(("name", "button"), [(SERVE, "give_120"), ("3ds-mcp accept-calibration", "let_ask")])
def test_a_takeover_that_fails_leaves_the_first_chats_question_open(isolated_env, world, monkeypatch, name, button):
    engine = engine_in(state_dir())
    first = engine.register_hello(ME, SERVE, "AAAA")
    assert engine.grant_and_bind(120, first)
    second = engine.register_hello(OTHER, name, "BBBB")
    cards = world.cards(engine)
    state = cards.snapshot()
    question = engine.request_confirm(ME, "May chat A write?", "n3ds_t_tool", 60)

    def gone_first(method):
        def call(*args):
            engine.drop_client(second)  # the new chat vanishes between the look-up and the grant
            return method(*args)

        return call

    monkeypatch.setattr(engine, "bind", gone_first(engine.bind))
    result = press_button(cards, state, button)

    assert not result["ok"] and result["text"].startswith("NOT GIVEN.")
    assert not question.done and engine.bound_client() is first and engine.lease_remaining() is not None


async def test_a_helper_may_ask_its_question_and_never_gets_time(live, pid_box, world):
    path = state_dir() / "calibration.toml"
    state_dir().mkdir(parents=True, exist_ok=True)
    path.write_text('[flags.gdb_attach]\non = true\ncleared = "RESULTS.md 2026-10-25"\n')
    calibration = load_calibration()
    assert not calibration.inert, calibration.reason
    cards = world.cards(live.engine)
    codes = []

    async def helper() -> None:
        codes.append(await confirm_and_record(calibration, state_dir(), io.StringIO()))

    async with anyio.create_task_group() as tg:
        tg.start_soon(helper)
        state = await shown(cards, "helper")
        assert state["headline"] == "Claude wants to ask you one question." and buttons(state) == ["let_ask", "not_now"]
        assert press_button(cards, state, "let_ask")["ok"]
        question = await shown(cards, "question")
        assert question["headline"] == "A helper of Claude asks:" and live.engine.lease_remaining() is None
        assert press_button(cards, question, "yes")["text"] == "YES, answered."
    assert codes == [0] and accepted_digest(state_dir()) == calibration.digest
    assert live.engine.lease_remaining() is None


# ---------------------------------------------------------------- row 7: a question
async def test_yes_no_and_ran_out(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live) as guard:
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        answers = []
        for text, button, limit in (("Delete the test file?", "yes", 2), ("Restart it?", "no", 2), ("Install?", None, 0.5)):
            asked = Ask()
            async with anyio.create_task_group() as tg:
                tg.start_soon(asked.run, guard, text, limit)
                state = await shown(cards, "question")
                card = state["card"]
                assert card["body"] == text and card["ring"] and 0 <= card["left_s"] <= 2
                assert "n3ds_t_tool" in card["list"][0] and state["headline"] == "The chat opened at 16:02 asks:"
                if button:
                    assert press_button(cards, state, button)["ok"]
                    assert not press_button(cards, state, "yes")["ok"]  # one click per card
            answers.append(asked.answer)
        assert [a.yes for a in answers] == [True, False, False]
        assert answers[1].reason == "key n" and answers[2].reason == "timeout"
        late = press_button(cards, state, "yes")
        assert not late["ok"]
        ran_out = await shown(cards, "ran_out")
        assert ran_out["headline"] == "Nobody answered. So the answer was no."
        assert ran_out["card"]["body"] == "Install?" and not ran_out["card"]["ring"]
        assert ran_out["card"]["title"].startswith("Nothing was approved.")
        assert buttons(ran_out) == ["again", "leave"]
        assert cards.snapshot()["card"]["id"] == ran_out["card"]["id"]  # stays until clicked
        assert press_button(cards, ran_out, "again")["ok"]
        assert cards.marks()["again"] == 1 and live.engine.active_confirm() is None
        assert cards.snapshot()["card"]["kind"] == "running"


async def test_stop_ends_a_question_without_the_owners_no(live, pid_box, world):
    cards = world.cards(live.engine)
    async with client(pid_box, live) as guard:
        assert press_button(cards, await shown(cards, "ask"), "allow_120")["ok"]
        asked = Ask()
        async with anyio.create_task_group() as tg:
            tg.start_soon(asked.run, guard, "Write it?")
            await shown(cards, "question")
            assert cards.stop()["ok"]
        assert not asked.answer.yes and asked.answer.reason == "stopped"
        assert cards.snapshot()["card"]["kind"] == "bound"  # no ran-out card: nobody let it run out


# ---------------------------------------------------------------- rows 8-9: the lock
def engine_in(path) -> GuardEngine:
    return GuardEngine(lambda _packet: None, state=path)


def history(path) -> str:
    return "".join(each.read_text(errors="replace") for each in path.rglob("*") if each.is_file())


def test_unlock_clears_only_what_was_shown(isolated_env, world, monkeypatch):
    engine = engine_in(state_dir())
    assert engine.set_latch("the link went quiet in a play")

    def disk_full(*_args, **_kwargs):
        raise OSError("no space")

    monkeypatch.setattr(guard_module, "write_pending", disk_full)
    engine.set_latch("a second reason that could not be written")
    ledger = UnknownLedger(state_dir())
    ledger.add("n3ds_t_first", "run-1", at(17, 0))
    cards = world.cards(engine)

    state = cards.snapshot()
    assert state["headline"] == "Locked. Something on the console is not clear." and state["tone"] == "locked"
    assert state["card"]["ring"] and buttons(state) == ["unlock", "not_yet"]
    assert state["card"]["buttons"][0]["place"] == "alone"
    assert state["card"]["list"] == ["the link went quiet in a play", "a second reason that could not be written",
                                     "unclear call: 15 Jan 17:00 n3ds_t_first"]  # fmt: skip
    assert cards.snapshot()["card"]["id"] == state["card"]["id"]
    assert press_button(cards, state, "not_yet")["ok"]
    state = cards.snapshot()
    assert not state["card"]["ring"] and engine.latch_state()[0] and ledger.state().count == 1

    ledger.add("n3ds_t_second", "run-1", at(17, 1))  # arrives after the card was drawn
    result = press_button(cards, state, "unlock")
    assert not result["ok"] and engine.latch_state()[0] and ledger.state().count == 2
    fresh = cards.snapshot()
    assert fresh["card"]["id"] != state["card"]["id"] and "unclear call: 15 Jan 17:01 n3ds_t_second" in fresh["card"]["list"]

    assert press_button(cards, fresh, "unlock") == {"t": "result", "card": fresh["card"]["id"], "button": "unlock",
                                                    "ok": True, "text": "Unlocked."}  # fmt: skip
    assert not engine.latch_state()[0] and not ledger.state().blocks and not engine.owed_reasons()
    assert cards.snapshot()["card"] is None
    text = history(state_dir())
    assert '"ledger_clear"' in text and "latch" in text.replace('"ledger_clear"', "")


def test_a_damaged_list_and_a_long_one_are_said_and_cleared(isolated_env, world):
    state_dir().mkdir(parents=True, exist_ok=True)
    ledger = UnknownLedger(state_dir())
    for number in range(53):
        ledger.add("n3ds_t_many", "run-1", at(17, number))
    cards = world.cards(engine_in(state_dir()))
    state = cards.snapshot()
    assert state["card"]["list"][-1] == "and 3 more, not listed" and len(state["card"]["list"]) == 51
    assert press_button(cards, state, "unlock")["ok"] and not ledger.state().blocks

    ledger.add("n3ds_t_one", "run-1", at(18, 0))
    ledger._path.write_text("{not json")  # noqa: SLF001
    state = cards.snapshot()
    assert state["card"]["list"] == ["The list of unclear calls is damaged."]
    assert press_button(cards, state, "unlock")["ok"] and not ledger.state().blocks
    assert cards.snapshot()["card"] is None


def test_the_same_words_latched_again_are_a_new_thing_to_read(isolated_env, world):
    engine = engine_in(state_dir())
    assert engine.set_latch("the link went quiet in a play")
    cards = world.cards(engine)
    state = cards.snapshot()

    assert engine.set_latch("the link went quiet in a play")  # a second event between the card and the click
    result = press_button(cards, state, "unlock")
    assert not result["ok"] and engine.latch_state()[0]
    fresh = cards.snapshot()
    assert fresh["card"]["id"] != state["card"]["id"]
    assert press_button(cards, fresh, "unlock")["ok"] and not engine.latch_state()[0]


def test_unlock_gives_up_on_a_held_list_so_stop_can_go(isolated_env, world):
    state_dir().mkdir(parents=True, exist_ok=True)
    ledger = UnknownLedger(state_dir())
    ledger.add("n3ds_t_first", "run-1", at(17, 0))
    cards = world.cards(engine_in(state_dir()))
    state = cards.snapshot()

    holder = os.open(state_dir(), os.O_RDONLY | os.O_DIRECTORY)  # as a stopped process that holds the list's lock
    result: dict = {}
    click = threading.Thread(target=lambda: result.update(press_button(cards, state, "unlock")), daemon=True)
    try:
        fcntl.flock(holder, fcntl.LOCK_EX)
        click.start()
        click.join(5)
        waited = click.is_alive()
    finally:
        os.close(holder)
        click.join(5)
    assert not waited, "the click still waited for the lock after 5 s"
    assert not result["ok"] and result["text"].startswith("NOT UNLOCKED.") and ledger.state().count == 1


def test_failed_sends_are_said(isolated_env, world):
    def refused(_packet):
        raise OSError("no route")

    engine = GuardEngine(refused, state=state_dir(), host="192.0.2.1")
    cards = world.cards(engine)
    assert cards.snapshot()["headline"] == "Ready. Nobody has time on the console."
    result = cards.stop()
    assert not result["ok"] and result["text"] == "STOPPED. Neutral could not be sent. Look at the console."
    state = cards.snapshot()
    assert state["headline"] == "Nothing reaches the network." and "Local Network" in state["note"]
    assert "192.0.2.1" not in json.dumps(state)


def test_the_real_process_table_reads_this_process():
    mine = ps_process(os.getpid())
    assert mine is not None and mine.ppid == os.getppid() and 0 <= time.time() - mine.started < 24 * 3600
