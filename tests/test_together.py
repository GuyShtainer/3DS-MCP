"""mc-together: ``n3ds_together`` over two or more slots with the real gate and registry. The consoles and guards are fakes and the step
tools are small stand-ins under the real step names; the whole stdio road is ``tests/test_together_stdio.py``."""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Literal

import anyio
import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import Rig, make_rig
from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import console_state_dir, state_dir, using_console
from threeds_mcp.fence import hook
from threeds_mcp.fence.proof import HookFence
from threeds_mcp.screens import Screens
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.script import Step
from threeds_mcp.server import together
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import ToolBudget, input_budget
from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher
from threeds_mcp.server.gate import TOGETHER_STEP_TOOLS, FenceToken, GateSession, JointCall, MenuProof, ServerIdentity
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio


@dataclass
class Console:
    """One fake console: its rig, what its step tools were asked, and what they should answer."""

    rig: Rig
    slot: ConsoleSlot
    calls: list[tuple[str, dict[str, Any]]]
    delay: float = 0.0
    fail: ResultClass | None = None
    hang: anyio.Event | None = None

    async def answer(self, tool: str, args: dict[str, Any]) -> ToolResult:
        self.calls.append((tool, args))
        if self.hang is not None:
            await self.hang.wait()
        await anyio.sleep(self.delay)
        if self.fail is ResultClass.UNKNOWN:
            return unknown(Reason.LINK_UNSETTLED, "the reply was lost")
        if self.fail is ResultClass.FAILED:
            return failed(Reason.LINK_ERROR, "no")
        return ok(f"{tool} done", **args)


def step_specs(box: list[Console]) -> list[ToolSpec]:
    """Stand-ins under the real names: the dispatcher, the gate and the argument check around them are the real ones."""

    async def n3ds_ls(session: GateSession, path: str) -> ToolResult:
        return await box[0].answer("n3ds_ls", {"path": path})

    async def n3ds_exists(session: GateSession, path: str) -> ToolResult:
        return await box[0].answer("n3ds_exists", {"path": path})

    async def n3ds_press(session: GateSession, buttons: list[str]) -> ToolResult:
        box[0].calls.append(("n3ds_press", {"buttons": buttons}))
        outcome = await session.play([Step(tuple(buttons), 100)])
        return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)

    async def n3ds_screenshot(session: GateSession, which: Literal["top", "bottom", "both"] = "top",
                              route: Literal["auto", "link", "stock"] = "auto") -> ToolResult:
        got = await box[0].answer("n3ds_screenshot", {"route": route})
        return ImageResult(got.cls, got.reason, got.text, {"paths": {"top": "/fake/top.png"}, "route": route}, None, (("top", b"png"),))

    async def n3ds_wait_for_change(session: GateSession, region: list[int], timeout: float = 30.0) -> ToolResult:
        return await box[0].answer("n3ds_wait_for_change", {"timeout": timeout})

    async def n3ds_rm(session: GateSession, path: str) -> ToolResult:
        return await box[0].answer("n3ds_rm", {"path": path})

    budgets = {"n3ds_press": input_budget(100)}
    return [ToolSpec(fn.__name__, fn, Kind.CONSOLE, "stand-in", budgets.get(fn.__name__, ToolBudget.of(20.0)))
            for fn in (n3ds_ls, n3ds_exists, n3ds_press, n3ds_screenshot, n3ds_wait_for_change, n3ds_rm)]


class Linked:
    """The link's proof that this slot talks to its own console (two or more consoles: a press needs it)."""

    async def arm_input(self, session: GateSession, strict: bool = False) -> SimpleNamespace:
        return SimpleNamespace(kind="on", text="")


def console(cid: str, fence: Any = None) -> Console:
    box: list[Console] = []
    with using_console(cid):
        where = console_state_dir(cid)
        where.mkdir(parents=True, exist_ok=True)
        rig = make_rig(loaded(where, ""))
        if fence is not None:
            rig.console.fence = fence
        registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=step_specs(box),
                                  directory=where, console_id=cid)  # fmt: skip
    gate.arm_link = Linked()
    made = Console(rig, ConsoleSlot(cid, SimpleNamespace(console=rig.console, routes=None), registry, gate), [])
    box.append(made)
    return made


@dataclass
class Bench:
    dispatcher: Dispatcher
    consoles: dict[str, Console]

    async def run(self, plans: Any, use_id: str = "u1", **kwargs: Any) -> ToolResult:
        return await self.dispatcher.call(together.together_spec(), {"plans": plans, **kwargs}, None, use_id)

    def nothing_sent(self) -> bool:
        return all(not c.calls and not c.rig.guard.plays for c in self.consoles.values())


def bench(*ids: str, fence: Any = None, configured: list[str] | None = None) -> Bench:
    made = {cid: console(cid, fence) for cid in ids or ("n1", "n2")}
    return Bench(Dispatcher([c.slot for c in made.values()], configured=configured), made)


def ls(path: str = "sdmc:/3ds") -> dict[str, Any]:
    return {"tool": "n3ds_ls", "args": {"path": path}}


def press(button: str = "A") -> dict[str, Any]:
    return {"tool": "n3ds_press", "args": {"buttons": [button]}}


def plan(cid: str, *steps: dict[str, Any]) -> dict[str, Any]:
    return {"console": cid, "steps": list(steps)}


# ---- side by side --------------------------------------------------------------------------------------------------------------------
@pytest.mark.real_time
async def test_two_consoles_run_at_the_same_time():
    b = bench()
    for c in b.consoles.values():
        c.delay = 0.4
    started = anyio.current_time()
    got = await b.run([plan("n1", ls(), ls(), ls()), plan("n2", ls(), ls(), ls())])
    took = anyio.current_time() - started
    assert got.cls is ResultClass.OK, got.text
    assert took < 1.8 and got.data["one_by_one_s"] >= 2.4 and got.data["overlap_s"] > 0.8, (took, got.data)
    lines = got.text.splitlines()
    assert lines[0].startswith("n1: OK 3/3 steps, from +") and lines[1].startswith("n2: OK 3/3 steps") and lines[2].startswith("total ")
    assert got.data["consoles"]["n2"]["results"][0]["data"] == {"path": "sdmc:/3ds", "console": "n2"}


@pytest.mark.real_time
async def test_a_step_queued_behind_another_call_is_not_counted_as_overlap():
    b = bench()
    b.consoles["n1"].delay = 0.3
    mutex = b.consoles["n2"].slot.gate._mutex  # noqa: SLF001 - another call holds n2 while n1 works
    async with anyio.create_task_group() as tasks:
        async def holder(task_status: Any = anyio.TASK_STATUS_IGNORED) -> None:
            async with mutex:
                task_status.started()
                await anyio.sleep(0.5)

        await tasks.start(holder)
        got = await b.run([plan("n1", ls()), plan("n2", ls())])
    assert got.cls is ResultClass.OK and got.data["overlap_s"] == 0, got.data
    assert got.data["consoles"]["n2"]["start_s"] >= 0.45


def test_overlap_is_the_time_two_or_more_are_in_flight():
    assert together.overlap_s([[(0, 2), (3, 4)], [(1, 5)]]) == 2
    assert together.overlap_s([[(0, 1)], [(1, 2)]]) == 0
    assert together.overlap_s([[(0, 3)], [(0, 3)], [(0, 3)]]) == 3


async def test_a_screenshot_step_takes_the_link_and_keeps_its_picture_and_path():
    b = bench()
    shot = {"tool": "n3ds_screenshot"}
    wait = {"tool": "n3ds_wait_for_change", "args": {"region": [0, 0, 8, 8]}}
    got = await b.run([plan("n1", shot, wait), plan("n2", shot)])
    assert got.cls is ResultClass.OK, got.text
    assert b.consoles["n1"].calls == [("n3ds_screenshot", {"route": "link"}), ("n3ds_wait_for_change", {"timeout": 10.0})]
    assert [name for name, _ in got.images] == ["n1 step 1 top", "n2 step 1 top"]  # type: ignore[attr-defined]
    assert got.data["consoles"]["n2"]["results"][0]["data"]["paths"] == {"top": "/fake/top.png"}


# ---- one console's trouble stays its own ---------------------------------------------------------------------------------------------
async def test_a_failed_step_ends_only_its_own_list():
    b = bench()
    b.consoles["n1"].fail = ResultClass.FAILED
    got = await b.run([plan("n1", ls(), ls(), press()), plan("n2", ls(), ls(), press())])
    assert got.cls is ResultClass.FAILED and got.reason is Reason.LINK_ERROR
    assert len(b.consoles["n1"].calls) == 1 and not b.consoles["n1"].rig.guard.plays
    assert len(b.consoles["n2"].calls) == 3 and len(b.consoles["n2"].rig.guard.plays) == 1
    assert got.data["consoles"]["n1"]["first_bad_step"] == 1 and got.data["consoles"]["n2"]["steps_done"] == 3
    assert got.text.splitlines()[0].startswith("n1: FAILED 0/3 steps") and "step 1 (n3ds_ls): FAILED link_error: no" in got.text


async def test_unknown_latches_that_console_only():
    b = bench()
    b.consoles["n1"].fail = ResultClass.UNKNOWN
    got = await b.run([plan("n1", ls(), press()), plan("n2", ls(), press())])
    assert got.cls is ResultClass.UNKNOWN and got.latch
    assert b.consoles["n1"].rig.guard.latch_ids == ["n1"] and b.consoles["n2"].rig.guard.latch_ids == []
    assert len(b.consoles["n1"].calls) == 1 and len(b.consoles["n2"].rig.guard.plays) == 1


async def test_a_latched_console_is_refused_at_its_step_and_the_other_runs():
    b = bench()
    b.consoles["n1"].rig.guard.latch_reason = "an earlier loss"
    got = await b.run([plan("n1", press()), plan("n2", press())])
    assert got.data["consoles"]["n1"]["results"][0]["reason"] == "latch_set" and not b.consoles["n1"].rig.guard.plays
    assert got.data["consoles"]["n2"]["steps_done"] == 1
    assert got.cls is ResultClass.FAILED and got.reason is Reason.LATCH_SET, got.text  # n2 was pressed: not "nothing sent"
    assert "do not send the whole plan again" in got.text


async def test_refused_stays_refused_when_no_step_ran():
    b = bench()
    for c in b.consoles.values():
        c.rig.guard.lease_s = 0
    got = await b.run([plan("n1", press()), plan("n2", press())])
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.LEASE_NONE and b.nothing_sent(), got.text


async def test_the_lease_ending_midway_stops_both_consoles_presses():
    b = bench()

    async def lease_ends(guard: Any, number: int) -> None:
        with anyio.fail_after(5):
            while not b.consoles["n2"].calls:  # n2 is inside its first step when the lease ends
                await anyio.sleep(0.01)
        for c in b.consoles.values():
            c.rig.guard.lease_s = 0

    b.consoles["n1"].rig.guard.on_play = lease_ends
    b.consoles["n2"].delay = 0.3  # n2 comes to its first press after the lease has ended
    got = await b.run([plan("n1", press(), press(), press()), plan("n2", ls(), press(), press())])
    assert got.cls is ResultClass.FAILED and got.reason is Reason.LEASE_NONE, got.text
    assert len(b.consoles["n1"].rig.guard.plays) == 1 and not b.consoles["n2"].rig.guard.plays
    assert got.data["consoles"]["n1"]["first_bad_step"] == 2 and got.data["consoles"]["n2"]["first_bad_step"] == 2


# ---- a stop ends every list ----------------------------------------------------------------------------------------------------------
async def stop(b: Bench, tool: str = "n3ds_stop", console: str | None = None) -> None:
    got = await b.dispatcher.call(b.consoles["n1"].slot.registry.spec(tool), {}, console, f"stop-{tool}-{console}")
    assert got.cls is ResultClass.OK, got.text


async def until(condition: Any) -> None:
    with anyio.fail_after(5):
        while not condition():
            await anyio.sleep(0.01)


def plays(b: Bench) -> list[int]:
    return [len(c.rig.guard.plays) for c in b.consoles.values()]


@pytest.mark.parametrize(("tool", "console"), [("n3ds_stop", None), ("n3ds_neutral", None), ("n3ds_stop", "n2")])
async def test_a_stop_during_a_file_step_presses_nothing_more(tool, console):
    b = bench()
    for c in b.consoles.values():
        c.hang = anyio.Event()
    got: list[ToolResult] = []

    async def joint() -> None:
        got.append(await b.run([plan("n1", ls(), press()), plan("n2", ls(), press())]))

    async with anyio.create_task_group() as tasks:
        tasks.start_soon(joint)
        await until(lambda: all(c.calls for c in b.consoles.values()))
        await stop(b, tool, console)
        for c in b.consoles.values():
            c.hang.set()
    assert plays(b) == [0, 0], got[0].text
    assert got[0].cls is ResultClass.FAILED and got[0].reason is Reason.CANCELLED, got[0].text
    assert [got[0].data["consoles"][cid]["first_bad_step"] for cid in ("n1", "n2")] == [2, 2]


async def test_a_stop_between_two_presses_stops_the_second():
    b = bench()

    async def stop_now(guard: Any, number: int) -> None:
        await stop(b)

    b.consoles["n1"].rig.guard.on_play = stop_now
    b.consoles["n2"].hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(b.run, [plan("n1", press(), press()), plan("n2", ls(), press())])
        await until(lambda: "abort" in b.consoles["n2"].rig.guard.log)
        b.consoles["n2"].hang.set()
    assert plays(b) == [1, 0]


async def test_a_stop_while_one_console_presses_stops_the_one_that_reads():
    b = bench()
    b.consoles["n1"].rig.guard.hang = anyio.Event()
    b.consoles["n2"].hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(b.run, [plan("n1", press(), press()), plan("n2", ls(), press())])
        await until(lambda: b.consoles["n1"].rig.guard.playing and b.consoles["n2"].calls)
        await stop(b, console="n1")
        b.consoles["n2"].hang.set()
        b.consoles["n1"].rig.guard.hang.set()
    assert plays(b) == [1, 0]


async def test_a_key_in_the_guard_window_ends_every_list():
    b = bench()
    for c in b.consoles.values():
        c.hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(b.run, [plan("n1", ls(), press()), plan("n2", ls(), press())])
        await until(lambda: all(c.calls for c in b.consoles.values()))
        for c in b.consoles.values():  # one guard serves every console: n in its window
            c.rig.guard.person_stops += 1
            c.hang.set()
    assert plays(b) == [0, 0]


async def test_a_stop_before_the_call_does_not_touch_it():
    b = bench()
    for c in b.consoles.values():
        c.rig.guard.person_stops = 3
    await stop(b)
    got = await b.run([plan("n1", press()), plan("n2", press())])
    assert got.cls is ResultClass.OK and plays(b) == [1, 1], got.text
    assert all(c.slot.gate._observers == [] for c in b.consoles.values())  # noqa: SLF001 - nothing is left behind


@pytest.mark.parametrize("key", ["e", "n"])
async def test_the_guard_counts_the_keys_that_stop_and_the_server_reads_the_count(key, monkeypatch):
    from threeds_mcp.guard import GuardEngine, KeyHandler
    from threeds_mcp.server.asyncguard import AsyncGuard

    engine = GuardEngine(lambda packet: None, "192.0.2.1")
    KeyHandler(engine).handle(key)
    reply = engine.status()
    assert reply["person_stops"] == 1

    async def exchange(self: Any, request: Any, timeout: float) -> dict[str, Any]:
        return reply

    monkeypatch.setattr(AsyncGuard, "_exchange", exchange)
    assert (await AsyncGuard().status()).person_stops == 1


async def test_a_wait_step_never_shoots_through_the_menu():
    """The real wait tool with no stream: its stock shots go through the Rosalina menu, so a step refuses them."""
    rig = make_screen_rig(state_dir())
    await rig.text("n3ds_context", name="test_app")
    slot = ConsoleSlot("n1", SimpleNamespace(console=rig.rig.console, routes=None), rig.harness.registry, rig.harness.gate)
    wait = {"tool": "n3ds_wait_for_change", "args": {"region": [0, 0, 8, 8], "timeout": 2}}
    try:
        got = await Dispatcher([slot]).call(together.together_spec(), {"plans": [plan("n1", wait)]}, None, "u1")
    finally:
        rig.harness.gate.lock.release()
    assert rig.world.menu_log.count("shot") == 0, got.text
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.NO_STREAM and "stream" in got.text, got.text


async def test_a_cancel_ends_every_console_and_each_pressed_one_gets_neutral():
    b = bench()
    for c in b.consoles.values():
        c.rig.guard.hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(b.run, [plan("n1", press(), press()), plan("n2", press(), press())])
        with anyio.fail_after(5):
            while not all(c.rig.guard.playing for c in b.consoles.values()):
                await anyio.sleep(0.01)
        tasks.cancel_scope.cancel()
    for c in b.consoles.values():
        assert c.rig.guard.aborts == 1 and len(c.rig.guard.plays) == 1 and not c.rig.guard.playing


async def test_the_bound_running_out_is_unknown_on_the_consoles_still_busy(monkeypatch):
    monkeypatch.setattr(together, "BOUND_S", 0.5)
    b = bench()
    b.consoles["n1"].hang = anyio.Event()
    got = await b.run([plan("n1", ls(), press()), plan("n2", ls())])
    assert got.cls is ResultClass.UNKNOWN and got.data["consoles"]["n1"]["results"][-1]["reason"] == "deadline", got.text
    assert got.data["consoles"]["n2"]["results"][0]["class"] == "OK"
    assert b.consoles["n1"].rig.guard.latch_ids and set(b.consoles["n1"].rig.guard.latch_ids) == {"n1"}
    assert b.consoles["n2"].rig.guard.latch_ids == [] and not b.consoles["n1"].rig.guard.plays


# ---- everything is checked before the first packet -----------------------------------------------------------------------------------
GOOD = plan("n1", ls())
BAD_PLANS: dict[str, tuple[Any, Reason]] = {
    "a tool that removes": ([GOOD, plan("n2", {"tool": "n3ds_rm", "args": {"path": "x"}})], Reason.BAD_ARGUMENT),
    "a nested call": ([GOOD, plan("n2", {"tool": "n3ds_together", "args": {}})], Reason.BAD_ARGUMENT),
    "a console twice": ([GOOD, GOOD], Reason.BAD_ARGUMENT),
    "an unknown id": ([GOOD, plan("n9", ls())], Reason.CONSOLE_UNKNOWN),
    "a disabled console": ([GOOD, plan("n3", ls())], Reason.CONSOLE_DISABLED),
    "nine steps": ([GOOD, plan("n2", *[ls()] * 9)], Reason.BAD_ARGUMENT),
    "no steps": ([GOOD, plan("n2")], Reason.BAD_ARGUMENT),
    "no plans": ([], Reason.BAD_ARGUMENT),
    "seven plans": ([GOOD] * 7, Reason.BAD_ARGUMENT),
    "an unknown key": ([GOOD, plan("n2", {"tool": "n3ds_ls", "args": {"path": "x", "deep": True}})], Reason.BAD_ARGUMENT),
    "a console inside args": ([GOOD, plan("n2", {"tool": "n3ds_ls", "args": {"path": "x", "console": "n1"}})], Reason.BAD_ARGUMENT),
    "a missing argument": ([GOOD, plan("n2", {"tool": "n3ds_ls"})], Reason.BAD_ARGUMENT),
    "an unregistered tool": ([GOOD, plan("n2", {"tool": "n3ds_hash", "args": {"path": "x"}})], Reason.NOT_REGISTERED),
    "the menu macro shot": ([GOOD, plan("n2", {"tool": "n3ds_screenshot", "args": {"route": "stock"}})], Reason.BAD_ARGUMENT),
    "the auto shot": ([GOOD, plan("n2", {"tool": "n3ds_screenshot", "args": {"route": "auto"}})], Reason.BAD_ARGUMENT),
    "a long wait": ([GOOD, plan("n2", {"tool": "n3ds_wait_for_change", "args": {"region": [0, 0, 8, 8], "timeout": 11}})], Reason.BAD_ARGUMENT),
}


@pytest.mark.parametrize("name", BAD_PLANS)
async def test_a_bad_plan_is_refused_and_nothing_is_sent(name):
    b = bench(configured=["n1", "n2", "n3"])
    plans, reason = BAD_PLANS[name]
    got = await b.run(plans)
    assert got.cls is ResultClass.REFUSED and got.reason is reason, got.text
    assert b.nothing_sent() and all(c.rig.guard.log == [] for c in b.consoles.values())


async def test_no_hook_record_or_a_sub_agents_call_sends_nothing():
    b = bench(fence=HookFence(state_dir()))
    plans = [plan("n1", ls()), plan("n2", press())]
    got = await b.run(plans, "toolu_nothing")
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.FENCE_NO_RECORD
    payload = {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": "mcp__3ds-mcp__n3ds_together",
               "tool_input": {}, "tool_use_id": "toolu_sub", "agent_id": "a1"}  # fmt: skip
    assert hook.run(io.BytesIO(json.dumps(payload).encode()), io.StringIO()) != 0
    got = await b.run(plans, "toolu_sub")
    assert got.reason is Reason.FENCE_NO_RECORD and b.nothing_sent()


async def test_it_takes_no_console_argument():
    b = bench()
    got = await b.dispatcher.call(together.together_spec(), {"plans": [GOOD]}, "n1", "u1")
    assert got.reason is Reason.BAD_ARGUMENT and b.nothing_sent()
    assert not b.dispatcher.takes_console(together.together_spec())


# ---- the frozen list and the step token ----------------------------------------------------------------------------------------------
def test_the_step_list_is_frozen_and_a_step_token_is_only_for_it():
    assert TOGETHER_STEP_TOOLS == {"n3ds_screenshot", "n3ds_screen", "n3ds_ls", "n3ds_exists", "n3ds_hash", "n3ds_get", "n3ds_put",
                                   "n3ds_title_list", "n3ds_press", "n3ds_circle", "n3ds_cstick", "n3ds_wait_for_change"}  # fmt: skip
    token = FenceToken(together.TOGETHER_TOOL, "u1", by_client=True)
    joint = JointCall()
    step = token.for_together_step("n3ds_press", joint)
    assert (step.tool, step.tool_use_id, step.by_client, token.taken) == ("n3ds_press", "u1", False, 1) and step.joint is joint
    with pytest.raises(ValueError):
        token.for_together_step("n3ds_rm", joint)


# ---- the HOME menu proof in a joint call (review MC-FIX, its test gap) --------------------------------------------------------------
class Proving(Linked):
    """A slot's own link answering the gate's ARM proof; ``hang`` holds the answer back."""

    def __init__(self, kind: str = "closed") -> None:
        self.kind, self.asked, self.hang = kind, 0, None

    async def prove_menu_closed(self, session: GateSession) -> MenuProof:
        self.asked += 1
        if self.hang is not None:
            await self.hang.wait()
        return MenuProof(self.kind, "input was on" if self.kind == "closed" else "the Rosalina menu is open")


def deferred(b: Bench, **kinds: str) -> dict[str, Proving]:
    """Each console gets the real menu tracker, its menu not proven, and its own proving link."""
    links = {}
    for cid, c in b.consoles.items():
        screens = Screens(sleep=anyio.sleep, combo=lambda: ("L", "Y"), menu_initial="deferred")
        screens.bind(c.rig.console)
        c.rig.console.context = screens.context
        links[cid] = c.slot.gate.arm_link = Proving(kinds.get(cid, "closed"))
    return links


def menus(b: Bench) -> list[str]:
    return [c.rig.console.context.menu().state for c in b.consoles.values()]


async def test_each_press_of_a_joint_call_takes_its_own_proof_on_its_own_link():
    b = bench()
    links = deferred(b)
    got = await b.run([plan("n1", press(), press()), plan("n2", press())])
    assert got.cls is ResultClass.OK and plays(b) == [2, 1], got.text
    assert [links["n1"].asked, links["n2"].asked] == [2, 1] and menus(b) == ["deferred", "deferred"]


async def test_one_consoles_open_menu_stops_only_its_own_presses():
    b = bench()
    deferred(b, n2="open_or_busy")
    got = await b.run([plan("n1", press()), plan("n2", press())])
    assert got.cls is ResultClass.FAILED and plays(b) == [1, 0], got.text
    assert got.data["consoles"]["n2"]["results"][0]["reason"] == "menu_unproven", got.text


async def test_a_stop_while_the_proofs_are_in_flight_presses_nothing():
    b = bench()
    links = deferred(b)
    for proving in links.values():
        proving.hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(b.run, [plan("n1", press()), plan("n2", press())])
        await until(lambda: all(p.asked for p in links.values()))
        await stop(b)
        for proving in links.values():
            proving.hang.set()
    assert plays(b) == [0, 0]


async def test_a_guard_that_misses_the_first_read_refuses_before_any_step():
    """Red when the lists start without the key count: a stop key in the window could not end them."""
    b = bench()

    async def silent() -> SimpleNamespace:
        return SimpleNamespace(reachable=False, person_stops=0)

    b.consoles["n2"].rig.guard.status = silent
    got = await b.run([plan("n1", press()), plan("n2", press())])
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.GUARD_UNREACHABLE and b.nothing_sent(), got.text
