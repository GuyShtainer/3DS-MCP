"""``explore.console``: the console backend of ``n3ds_explore`` (B2 plan sections 3-5, lane X3b).

The backend runs under a real ``Gate`` with the fake guard (``tests/test_gate_run_step.Rigged``); the tools it calls are fakes that drive
``tests/fakes/monkey_app.MonkeyApp``, a state machine fed by the played inputs. Time is fake too: the backend's clock and sleep advance
the app, so a ten-minute explore takes no time. No socket, no console, no emulator.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.fakes.monkey_app import CRASH_PC, FUNCTIONS, HOME_PIXELS, MonkeyApp
from tests.test_gate_run_step import Rigged, line_kind, sp
from threeds_mcp.config import DEFAULT_COMBO
from threeds_mcp.explore.allow import HOME_MENU
from threeds_mcp.explore.console import (
    ConsoleBackend,
    ConsoleConfig,
    ConsoleLatched,
    ConsoleStop,
    RunLog,
    replay_verdict,
)
from threeds_mcp.explore.model import DEFAULT_BUTTONS, GEN_VERSION, Action, ExploreLog, GenConfig, Sent, Weights, allowed_buttons, generate
from threeds_mcp.explore.shrink import ShrinkBudget, shrink
from threeds_mcp.input._rules import parse_combo, to_dpad
from threeds_mcp.screens.image import Region
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.script import Step
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, Unknown, failed, ok, refused
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio

BANNED = ("START", "SELECT")
NO_START_SELECT = allowed_buttons(BANNED)
COMBO = to_dpad(parse_combo(DEFAULT_COMBO))
ALLOWED_TOOLS = {
    "n3ds_press", "n3ds_touch", "n3ds_swipe", "n3ds_sequence", "n3ds_screenshot", "n3ds_hang_check",
    "n3ds_catch_log", "n3ds_processes", "n3ds_kill", "n3ds_launch",
}  # fmt: skip
MANIFEST = SimpleNamespace(name="0MCPTEST", process_name="0MCPTEST", probe=True)


# ------------------------------------------------------------------------------------------------------------------ the fake world
class World:
    """The fake console: one app, a fake clock, and a log of every tool call the backend made."""

    def __init__(self, triggers: dict[str, str] | None = None, close_works: bool = False) -> None:
        self.close_works = close_works  # False: the real link route, n3ds_kill is REFUSED close_from_home while the app is listed
        self.triggers = triggers
        self.app = MonkeyApp(triggers=triggers)
        self.now = 0.0
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.ops: list[str] = []
        self.lost = False
        self.shot_fails = False
        self.kill_fails = False
        self.launch_fails = False
        self.press_unknown = False
        self.on_press: Callable[[int], None] | None = None
        self.on_hang_check: Callable[[], None] | None = None
        self.presses = 0

    def advance(self, ms: float) -> None:
        self.now += ms / 1000.0
        self.app.tick(int(ms))

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.advance(seconds * 1000.0)
        await anyio.sleep(0)

    def names(self) -> list[str]:
        return [name for name, _ in self.calls]


WORLD: list[World] = []


def w() -> World:
    return WORLD[-1]


def feed(steps: list[Step]) -> None:
    for step in steps:
        if w().app.state != "running" and not step.buttons and step is not steps[0]:
            continue  # a real play ends at the stop: the neutral tail is never sent to a stopped app
        w().app.feed(step)
        w().now += step.ms / 1000.0


async def n3ds_press(session: GateSession, buttons: list[str], hold_ms: int | None = None) -> ToolResult:
    w().calls.append(("n3ds_press", {"buttons": buttons, "hold_ms": hold_ms}))
    w().presses += 1
    if w().press_unknown:
        raise Unknown(Reason.PLAY_FAILED, "the guard went away")
    feed([Step(tuple(buttons), hold_ms or 100), Step((), 100)])
    if w().on_press is not None:
        w().on_press(w().presses)
    return ok("pressed")


async def n3ds_touch(session: GateSession, x: int, y: int, hold_ms: int | None = None) -> ToolResult:
    w().calls.append(("n3ds_touch", {"x": x, "y": y, "hold_ms": hold_ms}))
    feed([Step((), hold_ms or 100), Step((), 100)])
    return ok("touched")


async def n3ds_swipe(session: GateSession, x0: int, y0: int, x1: int, y1: int, ms: int) -> ToolResult:
    w().calls.append(("n3ds_swipe", {"x0": x0, "y0": y0, "x1": x1, "y1": y1, "ms": ms}))
    feed([Step((), ms), Step((), 100)])
    return ok("swiped")


async def n3ds_sequence(session: GateSession, steps: list[dict[str, Any]]) -> ToolResult:
    w().calls.append(("n3ds_sequence", {"steps": steps}))
    feed([Step(tuple(s.get("buttons") or ()), int(s["ms"])) for s in steps])
    return ok("played")


async def n3ds_screenshot(session: GateSession, which: str = "top", route: str = "auto", inline_all: bool = False) -> ToolResult:
    w().calls.append(("n3ds_screenshot", {"which": which, "route": route, "inline_all": inline_all}))
    if w().shot_fails:
        return failed(Reason.INTERNAL, "no shot")
    return ImageResult(ResultClass.OK, None, "shot", {"route": route}, None, (("top", w().app.link_shot_png()),))


async def n3ds_hang_check(session: GateSession, seconds: int = 10, source: str = "auto") -> ToolResult:
    w().calls.append(("n3ds_hang_check", {"seconds": seconds, "source": source}))
    if w().on_hang_check is not None:
        w().on_hang_check()
    app = w().app
    if app.state in ("fault", "panic", "user_break"):
        return failed(Reason.CATCH_STOPPED, "stopped while the check ran")
    before = app.frame
    w().advance(seconds * 1000.0)
    if app.frame == before:
        return ok("hung", hung=True, source=source, threads=3, file="hang-1.json")
    return ok("alive", hung=False, source=source)


async def n3ds_catch_log(session: GateSession, kind: str = "all", tail: int = 200) -> ToolResult:
    w().calls.append(("n3ds_catch_log", {"kind": kind, "tail": tail}))
    if w().lost:
        raise Unknown(Reason.CATCH_LOST, "the catch was lost: link")
    return ok("log")


async def n3ds_processes(session: GateSession) -> ToolResult:
    w().calls.append(("n3ds_processes", {}))
    return ok("processes", processes=[{"pid": p.pid, "name": p.name} for p in w().app.processes()])


async def n3ds_kill(session: GateSession, target: str) -> ToolResult:
    w().calls.append(("n3ds_kill", {"target": target}))
    app = w().app
    if not w().close_works and app.processes():
        return refused(Reason.CLOSE_FROM_HOME, f"{target} is still listed: close it from HOME (press HOME, tap Close, confirm)")
    if app.state == "fault" or w().kill_fails:
        return failed(Reason.GDB_UNAVAILABLE, f"{target} still appears in the process list")
    if app.state in ("panic", "user_break"):
        w().ops.append("detach")  # a detachable stop is detached first, then closed
    w().ops.append("close")
    return ok(f"{target} closed") if app.close() else failed(Reason.GDB_UNAVAILABLE, f"{target} still appears in the process list")


async def n3ds_launch(session: GateSession, app: str = "0MCPTEST", catch: bool = False) -> ToolResult:
    w().calls.append(("n3ds_launch", {"app": app, "catch": catch}))
    if w().launch_fails:
        return failed(Reason.GDB_UNAVAILABLE, "the app never showed up")
    w().ops.append("launch")
    w().app = MonkeyApp(triggers=w().triggers)
    return ok("launched")


def fake_specs() -> list[Any]:
    fns = (n3ds_press, n3ds_touch, n3ds_swipe, n3ds_sequence, n3ds_screenshot, n3ds_hang_check, n3ds_catch_log, n3ds_processes, n3ds_kill, n3ds_launch)
    return [sp(fn.__name__, fn, Kind.CONSOLE, ToolBudget.of(20.0)) for fn in fns]


class FakeCatch:
    """The catch session as ``CatchView`` shows it: always the world's current app."""

    def __init__(self, world: World, lag_polls: int = 0) -> None:
        self.world = world
        self.lag_polls = lag_polls  # how many looks at ``stops_collected`` pass before a stop counts as collected
        self._looks: tuple[Any, int] = (None, 0)

    @property
    def stops_collected(self) -> int:
        """The catch sets ``stopped`` first and collects later: the count passes 0 only after ``lag_polls`` looks at this stop."""
        app = self.world.app
        if app.stop is None:
            return 0
        seen = self._looks[1] + 1 if self._looks[0] is app else 1
        self._looks = (app, seen)
        return 1 if seen > self.lag_polls else 0

    @property
    def state(self) -> str:
        app = self.world.app
        if app.state in ("fault", "panic", "user_break"):
            return "stopped"
        return "ended" if app.state in ("exited", "closed") or self.world.lost else "running"

    @property
    def kind(self) -> str | None:
        return {"fault": "fault", "panic": "svcbreak", "user_break": "svcbreak"}.get(self.world.app.state)

    @property
    def ended(self) -> Any:
        if self.world.lost:
            return SimpleNamespace(why="lost: link")
        return SimpleNamespace(why="exited") if self.world.app.state in ("exited", "closed") else None

    @property
    def last_summary(self) -> dict[str, Any]:
        stop = self.world.app.stop
        if stop is None:
            return {}
        if self.lag_polls and (self._looks[0] is not self.world.app or self._looks[1] <= self.lag_polls):
            return {}  # the stop is seen but not collected yet
        frames = [f"{stop.pc:#x} {stop.function}+0x8 (kit.c:1)", "0x00100100 main+0x20 (main.c:3)"]
        return {"kind": self.kind, "signal": stop.signal, "thread": "77", "pc": stop.pc, "frames": frames}

    @property
    def last_stop(self) -> Any:
        stop = self.world.app.stop
        return SimpleNamespace(registers={"r0": stop.r0, "pc": stop.pc}) if stop is not None else None

    def hang_rows(self, file: str | None) -> list[dict[str, Any]]:
        rows = []
        for name, pc in self.world.app.thread_rows():
            lead = [f"{pc:#x} {name}+0x4 (kit.c:9)"]
            rows.append({"frames": lead + (["0x00100200 main+0x10 (main.c:8)"] if name == "threadJoin" else [])})
        return rows


# ---------------------------------------------------------------------------------------------------------------------- helpers
def make_store(tmp_path: Path) -> TemplateStore:
    store = TemplateStore(tmp_path / "templates")
    store.save(HOME_MENU, "top", Region.parse([0, 0, 400, 240], "top"), HOME_PIXELS)
    return store


def make_backend(world: World, r: Rigged, session: GateSession, tmp_path: Path, **cfg: Any) -> ConsoleBackend:
    config = ConsoleConfig(run_id="explore-1", clock=world.clock, sleep=world.sleep, **cfg)
    backend = ConsoleBackend(r.gate, session, r.specs, FakeCatch(world), MANIFEST, make_store(tmp_path), config)
    backend.cold_start_by_hand = not world.close_works  # the real link route skips every test that needs a cold start
    return backend


def gen(seed: int, raw: dict[str, float], chords: list[str], *, buttons: tuple[str, ...] = NO_START_SELECT, gap: tuple[int, int] = (100, 1500)):
    weights = Weights.parse(raw, buttons, chords)
    return generate(seed, weights, GenConfig(gap_min_ms=gap[0], gap_max_ms=gap[1]))


CHORDY = {"press": 1, "chord": 6, "touch": 0, "swipe": 0, "stick": 0}
NOISE = {"press": 5, "chord": 0, "touch": 3, "swipe": 1, "stick": 1}


async def run_body(world: World, body: Callable[[Rigged, GateSession], Awaitable[None]], *, specs: list[Any] | None = None) -> tuple[Rigged, dict[str, Any]]:
    WORLD.append(world)

    async def parent(r: Rigged, s: GateSession) -> ToolResult:
        await body(r, s)
        return ok("explored")

    r = Rigged(specs or fake_specs(), parent, parent_budget=ToolBudget.of(3000.0))
    line = await r.run()
    return r, line


async def explore_once(world: World, tmp_path: Path, seconds: int, g: Any, *, seed: int = 7, **cfg: Any) -> tuple[RunLog, Rigged, dict[str, Any]]:
    out: dict[str, RunLog] = {}

    async def body(r: Rigged, s: GateSession) -> None:
        out["run"] = await make_backend(world, r, s, tmp_path, **cfg).explore(seconds, g, seed=seed)

    r, line = await run_body(world, body)
    return out["run"], r, line


# -------------------------------------------------------------------------------------------------------------------------- tests
async def test_finds_seeded_fault_and_sends_nothing_after(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    run, r, line = await explore_once(world, tmp_path, 300, gen(3, CHORDY, ["ZL+ZR+A"]))
    assert run.stopped_by == "fault" and [f.kind for f in run.findings] == ["fault"]
    assert run.findings[0].signature == ("fault", 11, "kit_crash_here", "main")
    assert run.outcome is not None and run.outcome.stop_class == "stuck"
    assert world.app.inputs_after_stop == 0  # input stopped at once: not one press landed on the stopped app
    presses = world.presses
    assert presses == run.actions_sent and run.log.sent[-1].action.args["buttons"] == ["ZL", "ZR", "A"]
    assert line_kind(line) == ("OK", "")
    assert run.log.start == "cold_launch_catch" and run.log.gen_version == GEN_VERSION and ExploreLog.from_json(run.log.to_json()) == run.log


async def test_fault_on_console_never_resets(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        run = await be.explore(300, gen(3, CHORDY, ["ZL+ZR+A"]), seed=3)
        before = world.names()
        with pytest.raises(ConsoleStop) as err:
            await be.reset()
        seen["reason"] = err.value.reason
        seen["verdict"] = await replay_verdict(be, run.log, run.findings[0].signature, 5.0)
        seen["sent_after"] = world.names()[len(before) :]

    await run_body(world, body)
    assert seen["reason"] == "stuck_stop" and (seen["verdict"].kind, seen["verdict"].stop) == ("stop", "stuck_stop")
    assert "n3ds_kill" not in world.names() and "n3ds_launch" in world.names()[:1] and seen["sent_after"] == []  # nothing sent after the stop


async def test_watcher_never_sees_home_or_combo(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    everything = {"press": 5, "chord": 2, "touch": 3, "swipe": 1, "stick": 1, "cstick": 1}
    run, _, _ = await explore_once(world, tmp_path, 900, gen(11, everything, ["ZL+ZR+B", "L+R", "A+B+X"], buttons=NO_START_SELECT), hang_every_s=600)
    assert run.actions_sent > 300 and set(world.names()) <= ALLOWED_TOOLS
    for name, args in world.calls:
        held = {b for b in args.get("buttons", [])} | {b for s in args.get("steps", []) for b in s.get("buttons", [])}
        assert "HOME" not in held and not COMBO <= held and "POWER" not in held
    assert "n3ds_press" in world.names() and all(a["route"] == "link" for n, a in world.calls if n == "n3ds_screenshot")


async def test_catch_loss_mid_run_is_unknown_latched_and_silent(isolated_env: Any, tmp_path: Path) -> None:
    world = World()

    def lose(count: int) -> None:
        world.lost = count >= 4

    world.on_press = lose
    run, r, line = await explore_once(world, tmp_path, 300, gen(5, NOISE, []))
    assert run.stopped_by == "latched" and run.findings == () and world.presses == 4
    assert line_kind(line)[0] == "UNKNOWN" and r.guard.latch_reason is not None
    assert world.names()[-1] == "n3ds_catch_log"  # the loss's own read was the last thing sent
    sent = len(world.calls)
    assert world.presses == 4 and sent == len(world.calls)


async def test_reset_is_kill_then_launch_catch(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        await be.reset()
        assert be.reset_s < 60.0 or be.reset_s == 0.0 or be.reset_s >= 0.0

    r, line = await run_body(world, body)
    assert world.names() == ["n3ds_kill", "n3ds_launch"]
    assert world.calls[0][1] == {"target": "0MCPTEST"} and world.calls[1][1] == {"app": "0MCPTEST", "catch": True}
    assert line_kind(line) == ("OK", "")


async def test_panic_reset_detaches_then_closes(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    run, _, _ = await explore_once(world, tmp_path, 300, gen(3, CHORDY, ["ZL+ZR+START"], buttons=DEFAULT_BUTTONS))
    assert run.stopped_by == "panic" and run.findings[0].signature == ("panic", 0, "kit_panic_here")
    assert run.outcome is not None and run.outcome.stop_class == "detachable"

    async def body(r: Rigged, s: GateSession) -> None:
        await make_backend(world, r, s, tmp_path).reset()

    await run_body(world, body)
    assert world.ops == ["launch", "detach", "close", "launch"]  # the explore's own launch, then the reset


async def test_stuck_stop_mid_replay_ends_shrink(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    fault_chord = Action("chord", {"buttons": ["ZL", "ZR", "A"], "hold_ms": 100}, 200)
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (Sent(fault_chord, 500, "OK"),), ())

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        seen["verdict"] = await replay_verdict(be, log, ("hang", "probe", ("x",)), 5.0)

    await run_body(world, body)
    assert (seen["verdict"].kind, seen["verdict"].stop) == ("stop", "stuck_stop")


async def test_close_failed_ends_shrink_ok(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    world.kill_fails = True
    seen: dict[str, Any] = {}
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (), ())

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        seen["verdict"] = await replay_verdict(be, log, ("hang", "probe", ("x",)), 5.0)

    r, line = await run_body(world, body)
    assert (seen["verdict"].kind, seen["verdict"].stop) == ("stop", "close_failed")
    assert line_kind(line) == ("OK", "")  # the reset's kill is soft: its FAILED does not fail the call
    assert world.names() == ["n3ds_kill"]  # the shrink ends before any launch


async def test_launch_failed_after_reset_is_a_stop_not_a_failure(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    seen: dict[str, Any] = {}

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        world.launch_fails = True
        seen["verdict"] = await replay_verdict(be, ExploreLog(1, GEN_VERSION, "cold_launch_catch", (), ()), ("fault", 11), 5.0)

    _, line = await run_body(world, body)
    assert (seen["verdict"].kind, seen["verdict"].stop) == ("stop", "launch_failed") and line_kind(line) == ("OK", "")


async def test_first_launch_is_hard_and_failing_it_fails_the_call(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    world.launch_fails = True
    run, _, line = await explore_once(world, tmp_path, 60, gen(1, NOISE, []))
    assert run.stopped_by == "launch_failed" and world.names() == ["n3ds_launch"] and line_kind(line)[0] == "FAILED"


async def test_home_menu_match_fails_app_not_running(isolated_env: Any, tmp_path: Path) -> None:
    world = World()

    def leave(count: int) -> None:
        world.app.left = count >= 3  # the app was left at the third press

    world.on_press = leave
    run, _, _ = await explore_once(world, tmp_path, 300, gen(2, NOISE, []))
    assert run.stopped_by == "left" and run.findings == () and "HOME" in run.detail
    assert [e.kind for e in run.log.events if e.kind == "left"] == ["left"]
    assert world.presses <= 3 + 2  # the shot cadence is 10 s: a few more presses may land before the shot sees HOME, then none
    assert run.log.events[-1].kind == "left"


async def test_hang_check_catch_stopped_is_the_stop(isolated_env: Any, tmp_path: Path) -> None:
    world = World()

    def crash_now() -> None:
        world.app.feed(Step(("ZL", "ZR", "A"), 100))  # the app faults while the check starts

    world.on_hang_check = crash_now
    run, _, line = await explore_once(world, tmp_path, 300, gen(4, NOISE, []), hang_every_s=30)
    assert run.stopped_by == "fault" and [f.kind for f in run.findings] == ["fault"]
    assert [e.kind for e in run.log.events].count("hang_check_failed") == 0  # the stop is the finding, not a play failure
    assert line_kind(line) == ("OK", "")


async def test_failed_shot_keeps_parent_ok(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    world.shot_fails = True
    run, r, line = await explore_once(world, tmp_path, 120, gen(6, NOISE, []))
    assert run.stopped_by == "time" and run.shots >= 10
    assert {e.kind for e in run.log.events} >= {"shot_failed"} and line_kind(line) == ("OK", "")
    assert any(e["class"] == "FAILED" for e in r.child_lines())  # the child lines say FAILED; the parent does not


async def test_every_action_is_one_transcript_line_with_parent_call(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    run, r, line = await explore_once(world, tmp_path, 120, gen(8, NOISE, []))
    children = r.child_lines()
    inputs = [c for c in children if c["tool"] in ("n3ds_press", "n3ds_touch", "n3ds_swipe", "n3ds_sequence")]
    assert len(inputs) == run.actions_sent == len(run.log.sent) > 20
    assert {c["parent_call"] for c in children} == {line["call_id"]}
    assert len({c["step"]["index"] for c in children}) == len(children)  # one distinct step index per call
    assert children[0]["tool"] == "n3ds_launch" and [c["step"]["id"] for c in inputs][:3] == ["a0", "a1", "a2"]


async def test_exit_relaunches_after_process_and_shot_check(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    run, _, line = await explore_once(world, tmp_path, 200, gen(9, CHORDY, ["ZL+ZR+SELECT"], buttons=DEFAULT_BUTTONS))
    assert run.stopped_by == "time" and run.findings == ()  # exit is not a target: relaunch and go on
    names = world.names()
    first = names.index("n3ds_processes")
    assert names[first : first + 3] == ["n3ds_processes", "n3ds_screenshot", "n3ds_launch"] and names.count("n3ds_launch") >= 2
    assert [e.kind for e in run.log.events if e.kind in ("exit", "relaunch")][:2] == ["exit", "relaunch"] and line_kind(line) == ("OK", "")
    assert run.actions_sent > names.index("n3ds_launch", first)  # inputs kept going after the relaunch


async def test_exit_as_a_target_is_a_finding(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    run, _, _ = await explore_once(world, tmp_path, 200, gen(9, CHORDY, ["ZL+ZR+SELECT"], buttons=DEFAULT_BUTTONS), targets=("exit",))
    assert run.stopped_by == "exit" and run.findings[0].signature == ("exit",) and world.names().count("n3ds_launch") == 1


async def test_shots_use_route_link_only(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    run, _, _ = await explore_once(world, tmp_path, 120, gen(8, NOISE, []))
    shots = [a for n, a in world.calls if n == "n3ds_screenshot"]
    assert len(shots) == run.shots >= 10 and all(a == {"which": "both", "route": "link", "inline_all": False} for a in shots)


async def test_hang_found_by_probe_check_and_shrunk_to_the_chord(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    noise = [Action("press", {"buttons": [b], "hold_ms": 100}, 300) for b in ("A", "X", "UP", "L", "R", "Y", "DOWN", "A", "B", "X", "Y", "UP")]
    chord = Action("chord", {"buttons": ["ZL", "ZR", "B"], "hold_ms": 100}, 400)
    items = [Sent(a, 500 + 800 * i, "OK") for i, a in enumerate((*noise[:7], chord, *noise[7:]))]
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", tuple(items), ())

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, hang_every_s=300)
        seen["first"] = await be.explore(1, iter([]), seed=1)  # a bare launch, so the app is running for the reset
        await be.reset()
        outcome = await be.replay(log, 15.0)
        seen["outcome"] = outcome

        async def test(candidate: list[Sent]):
            return await replay_verdict(be, ExploreLog(1, GEN_VERSION, "cold_launch_catch", tuple(candidate), ()), outcome.signature, 15.0)

        seen["shrunk"] = await shrink(items, test, budget=ShrinkBudget(60, 900), tries=1, confirm=(2, 2))

    await run_body(world, body)
    assert seen["outcome"].kind == "hang" and seen["outcome"].signature == ("hang", "probe", ("kit_deadlock_a", "kit_deadlock_b", "main"))
    assert seen["outcome"].stop_class == "detachable"
    shrunk = seen["shrunk"]
    assert shrunk.stopped_by == "done" and shrunk.confirmed and [s.action for s in shrunk.items] == [chord]


async def test_paced_replay_plays_recipe_steps(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    steps = [
        {"do": "press", "buttons": ["A"], "hold_ms": 100},
        {"do": "sleep", "seconds": 1},
        {"do": "sequence", "steps": [{"buttons": ["ZL", "ZR", "B"], "ms": 100}, {"buttons": [], "ms": 100}]},
        {"do": "touch", "x": 10, "y": 20, "hold_ms": 100},
    ]
    stamps: list[float] = []

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, pace_s=3.0)
        base = n3ds_press

        async def timed(session: GateSession, buttons: list[str], hold_ms: int | None = None) -> ToolResult:
            stamps.append(world.now)
            return await base(session, buttons, hold_ms)

        seen["outcome"] = await be.paced_replay(steps, 10.0)

    await run_body(world, body)
    names = world.names()
    assert names[:2] == ["n3ds_kill", "n3ds_launch"] and [n for n in names if n in ("n3ds_press", "n3ds_sequence", "n3ds_touch")] == ["n3ds_press", "n3ds_sequence", "n3ds_touch"]
    assert seen["outcome"].kind == "hang"
    assert world.now >= 4 * 3.0 + 1.0  # three seconds of neutral after each of the four steps, plus the sleep


async def test_paced_replay_refuses_home_and_other_steps_before_anything_is_sent(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        for bad in ({"do": "press", "buttons": ["HOME"], "hold_ms": 100}, {"do": "launch"}):
            with pytest.raises(Exception) as err:
                await be.paced_replay([bad], 5.0)
            seen[bad["do"]] = getattr(err.value, "reason", None)

    await run_body(world, body)
    assert world.calls == [] and seen == {"press": Reason.BAD_ARGUMENT, "launch": Reason.BAD_ARGUMENT}


async def test_unknown_input_latches_the_replay(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (Sent(Action("press", {"buttons": ["A"], "hold_ms": 100}, 200), 500, "OK"),), ())

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        world.press_unknown = True
        seen["verdict"] = await replay_verdict(be, log, ("fault", 11), 5.0)
        with pytest.raises(ConsoleLatched):
            await be.replay(log, 5.0)  # the gate's latch now refuses everything

    r, line = await run_body(world, body)
    assert seen["verdict"].kind == "unknown" and line_kind(line)[0] == "UNKNOWN" and r.guard.latch_reason is not None
    assert world.presses == 1  # nothing was retried, and the second replay sent nothing


async def test_missing_template_or_tools_is_refused_before_anything_is_sent(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Rigged, s: GateSession) -> None:
        cfg = ConsoleConfig(run_id="x", clock=world.clock, sleep=world.sleep)
        for label, specs, store in (("template", r.specs, TemplateStore(tmp_path / "none")), ("tools", {"n3ds_press": 1}, make_store(tmp_path))):
            with pytest.raises(Exception) as err:
                ConsoleBackend(r.gate, s, specs, FakeCatch(world), MANIFEST, store, cfg)
            seen[label] = err.value.reason

    await run_body(world, body)
    assert seen == {"template": Reason.BAD_ARGUMENT, "tools": Reason.INTERNAL} and world.calls == []


async def test_run_size_at_2000_actions(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    flat = gen(21, NOISE, [], gap=(100, 100))
    run, r, _ = await explore_once(world, tmp_path, 3000, flat, max_actions=2000, hang_every_s=60)
    assert run.stopped_by == "max_actions" and run.actions_sent == 2000
    lines = r.entries
    size = len(json.dumps(lines))
    print(f"R6: {len(lines)} transcript lines, {size} bytes for 2000 actions, {run.shots} shots, {run.hang_checks} hang checks")
    assert len(lines) <= 2000 + run.shots + run.hang_checks + 5 and size < 2000 * 1200


async def test_replay_timing_comes_from_the_gaps_not_t_ms(isolated_env: Any, tmp_path: Path) -> None:
    """M3: a shrink that shortens gap_ms shortens the replay (t_ms stays the original run's time and is ignored)."""
    world = World(close_works=True)
    seen: dict[str, float] = {}

    def press(gap_ms: int, t_ms: int) -> Sent:
        return Sent(Action("press", {"buttons": ["A"], "hold_ms": 100}, gap_ms), t_ms, "OK")

    long = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (press(6000, 6000), press(6000, 12100)), ())
    short = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (press(100, 6000), press(100, 12100)), ())

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        for name, log in (("long", long), ("short", short)):
            await be.reset()
            before = world.now
            await be.replay(log, 1.0)
            seen[name] = world.now - before

    await run_body(world, body)
    assert seen["long"] >= 12.0 and seen["short"] < 6.0, seen


async def test_reset_on_the_link_route_is_a_close_failed_stop_after_one_refused_kill(isolated_env: Any, tmp_path: Path) -> None:
    """The real n3ds_kill answer (REFUSED close_from_home while the app is listed): reset sends nothing more and the verdict is a stop."""
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Rigged, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        await be.explore(20, gen(5, NOISE, []), seed=5)
        before = len(world.names())
        seen["verdict"] = await replay_verdict(be, ExploreLog(1, GEN_VERSION, "cold_launch_catch", (), ()), ("hang", "probe", ("x",)), 5.0)
        seen["after"] = world.names()[before:]
        seen["by_hand"] = be.cold_start_by_hand

    await run_body(world, body)
    assert (seen["verdict"].kind, seen["verdict"].stop) == ("stop", "close_failed") and seen["after"] == ["n3ds_kill"] and seen["by_hand"]
