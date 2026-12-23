"""``n3ds_explore`` and ``n3ds_explore_emu`` end to end through the registered tools (B2 plan section 8, lane X5b).

The real gate, the real registry (group ``all``), a real ``RunStore`` and the real recipe tools run around the fake console tools of
``tests/test_explore_console.py`` (one fake world, ``MonkeyApp`` inside, time faked). Every call goes through the MCP server object
(``registry.build_mcp().call_tool``), so the registered tool, its gate checks and its transcript lines are what is under test; nothing
calls ``explore.tools`` directly. The saved recipe is then checked and run with ``n3ds_recipe_check`` / ``start`` / ``next`` / ``end``
against the same fake world. No socket, no console, no emulator.
"""

from __future__ import annotations

import dataclasses
import json
import stat
import types
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from threeds_mcp.config import ConsoleConfig, write_console_config
from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.e2e import FLAGS, calibration_toml, data_of
from tests.fakes.manifests import FakeManifests
from tests.recipe_rf_support import make_manifest
from tests import test_explore_console as tec
from threeds_mcp.config import state_dir
from threeds_mcp.explore.console import ConsoleBackend
from tests.fakes.monkey_app import MonkeyApp
from threeds_mcp.explore.model import ExploreLog, Outcome
from threeds_mcp.gdb.catch import STOPPED_EXITS
from threeds_mcp.script import Step
from threeds_mcp.explore.tools import ExploreServices, build_explore_tools
from threeds_mcp.recipes.session import RecipeServices
from threeds_mcp.recipes.tools import build_recipe_tools
from threeds_mcp.run import RunStore
from threeds_mcp.server.app import assemble
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import ResultClass, ok
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio

APP = "testapp"
CHORDY = {"press": 1, "chord": 6, "touch": 0, "swipe": 0, "stick": 0}
HANG_ARGS: dict[str, Any] = {"app": APP, "seconds": 60, "seed": 5, "weights": CHORDY, "chords": ["ZL+ZR+B"], "ban": ["START", "SELECT"],
                             "hang_every_s": 10, "shot_every_s": 10, "max_replays": 60, "shrink_s": 900}  # fmt: skip
FAULT_ARGS: dict[str, Any] = {"app": APP, "seconds": 60, "seed": 3, "weights": CHORDY, "chords": ["ZL+ZR+A"], "ban": ["START", "SELECT"],
                              "hang_every_s": 10, "shot_every_s": 10}  # fmt: skip


async def n3ds_catch_end(session: Any, kill_if_stopped: bool = False) -> Any:
    tec.w().calls.append(("n3ds_catch_end", {"kill_if_stopped": kill_if_stopped}))
    tec.w().app.state = "closed"  # the end of the catch: the explore's run is over, no catch is live
    return ok("catch ended")


async def n3ds_catch_log(session: Any, kind: str = "all", tail: int = 200, since: int = 0) -> Any:
    """The real tool's signature (``since``), and a stop row in its text when the app is stopped on a fault."""
    tec.w().calls.append(("n3ds_catch_log", {"kind": kind, "tail": tail, "since": since}))
    app = tec.w().app
    stop = app.stop if app.state == "fault" else None
    return ok(f"1 stop: fault: {getattr(stop, 'function', 'unknown')}" if stop is not None else "log")


async def n3ds_errf_check(session: Any) -> Any:
    tec.w().calls.append(("n3ds_errf_check", {}))
    return ok("no error screen")


class Manifests(FakeManifests):
    """The one app, with the two digests the plan reads."""

    def digest(self, name: str) -> str:
        return "d-1"

    def widening_digest(self, name: str) -> str:
        return "w-1"


class Client:
    """What the recipe runner reads for the catch: the world's current app, as ``FakeCatch`` shows it."""

    def __init__(self, world: tec.World) -> None:
        self.world = world

    @property
    def catch_session(self) -> Any:
        view = tec.FakeCatch(self.world)
        view.name = APP  # type: ignore[attr-defined]
        return view


class EmuFake:
    """The emulator backend on the fake app: one replay boots a fresh ``MonkeyApp``, plays the log and reports how it ended, as a batch job."""

    name = "emulator"

    async def reset(self) -> None:
        return None

    async def replay(self, log: ExploreLog, watch_s: float) -> Outcome:
        app = MonkeyApp()
        last = 0
        for sent in log.sent:
            args = sent.action.args
            if sent.action.kind in ("press", "chord"):
                app.feed(Step(tuple(args["buttons"]), int(args["hold_ms"])))
                app.feed(Step((), 100))
            last = sent.t_ms
        if app.state == "fault" and app.stop is not None:
            return Outcome(("fault", app.stop.function), last, "fault", {"pc": app.stop.pc}, "none")
        return Outcome(None, last, "none", {}, "none")


class Stack:
    """The server as the explore tools see it, and the fake world under it."""

    def __init__(self, world: tec.World, registry: Any, gate: Any, services: ExploreServices, rig: Any, state: Path) -> None:
        self.world, self.registry, self.gate, self.services, self.rig, self.state = world, registry, gate, services, rig, state
        self.mcp = registry.build_mcp()

    async def call(self, tool: str, **arguments: Any) -> tuple[str, dict[str, Any]]:
        result = await self.mcp.call_tool(tool, arguments)
        text = result.content[0].text  # type: ignore[union-attr]
        return text, data_of(text)

    def lines(self) -> list[dict[str, Any]]:
        run = self.rig.console.run
        return [dict(e) for e in getattr(run, "entries", [])]


def build_stack(triggers: dict[str, str] | None = None, by_hand: bool = False) -> Stack:
    """Build the server around a fresh fake world, in the test's isolated state folder."""
    state = state_dir()
    world = tec.World(triggers, close_works=not by_hand)  # by_hand: the real link route, where n3ds_kill is REFUSED close_from_home
    tec.WORLD.append(world)
    write_console_config(ConsoleConfig("192.0.2.7"))
    calibration = loaded(state, calibration_toml(flags=FLAGS))
    rig = make_rig(calibration)
    rig.files.cap_bytes = 4096  # the real Files service has it; the byte-level fake does not (no save is declared here)
    rig.console.manifests = Manifests(make_manifest(name=APP, kill_safe=True))
    holder: list[Any] = []
    rig.console.run = RunStore(state, rig.clock, inflight=lambda: holder[0].in_flight)
    extra = (n3ds_catch_end, n3ds_catch_log, n3ds_errf_check)
    fakes = [*(f for f in tec.fake_specs() if f.name != "n3ds_catch_log"), *(tec.sp(fn.__name__, fn, Kind.CONSOLE, tec.ToolBudget.of(20.0)) for fn in extra)]
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=fakes, directory=state)
    holder.append(gate)
    gate.bind_validator(registry.validate_args)
    tec.make_store(state)  # the home_menu template, in <state>/templates
    recipes = RecipeServices(rig.console, gate, registry, None, types.SimpleNamespace(left_on=False), Client(world), lambda: [],
                             lambda: state / "templates")

    def console_backend(session: Any, manifest: Any, store: Any, cfg: Any) -> ConsoleBackend:
        cfg = dataclasses.replace(cfg, clock=world.clock, sleep=world.sleep)  # a ten-minute explore takes no time
        specs = {spec.name: spec for spec in registry.active()}
        backend = ConsoleBackend(gate, session, specs, tec.FakeCatch(world), manifest, store, cfg)
        backend.cold_start_by_hand = by_hand
        return backend

    async def not_running(session: Any, manifest: Any) -> bool:
        return False

    services = ExploreServices(rig.console, gate, registry, lambda: tec.FakeCatch(world), lambda: state / "templates", lambda: state,
                               console_backend=console_backend, app_running=not_running,
                               emulator_backend=lambda manifest, start: EmuFake())
    registry.add(*build_recipe_tools(lambda: recipes), *build_explore_tools(lambda: services))
    return Stack(world, registry, gate, services, rig, state)


@pytest.fixture
def make_stack(isolated_env: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[..., Stack]]:
    monkeypatch.setenv("THREEDS_MCP_TOOLS", "all")
    built: list[Stack] = []

    def make(triggers: dict[str, str] | None = None, by_hand: bool = False) -> Stack:
        built.append(build_stack(triggers, by_hand))
        return built[-1]

    yield make
    for stack in built:
        stack.gate.lock.release()


# ------------------------------------------------------------------------------------------------------------------------ the hang
async def test_explore_finds_hang_shrinks_to_the_chord_and_saves_recipe(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack()
    text, data = await stack.call("n3ds_explore", **HANG_ARGS)
    assert text.startswith("OK"), text
    row = data["findings"][0]
    assert row["kind"] == "hang" and row["signature"][:2] == ["hang", "probe"] and "kit_deadlock_a" in json.dumps(row["signature"])
    assert row["shrink"]["stopped_by"] == "done" and row["shrink"]["to"] == 1 and row["shrink"]["paced"] == "reproduced"
    assert row["recipe"].startswith(f"{APP}/x")
    saved = stack.state / "recipes" / APP / f"{row['recipe'].split('/')[1]}.toml"
    steps = saved.read_text(encoding="ascii")
    assert '"ZL", "ZR", "B"' in steps and 'do = "hang"' in steps and steps.count("[[step]]") <= 6


# ------------------------------------------------------------------------------------------------------------------------ the recipe
async def run_recipe(stack: Stack, recipe: str) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    """check, start, next until done (or a step fails), end. Returns every ``next`` reply and the end data."""
    text, _ = await stack.call("n3ds_catch_end")  # the explore left its catch live; the recipe wants none
    assert text.startswith("OK"), text
    text, _ = await stack.call("n3ds_recipe_check", recipe=recipe)
    assert text.startswith("OK"), text
    text, _ = await stack.call("n3ds_recipe_start", recipe=recipe)
    assert text.startswith("OK"), text
    nexts: list[tuple[str, dict[str, Any]]] = []
    for _ in range(60):
        reply = await stack.call("n3ds_recipe_next")
        nexts.append(reply)
        if not reply[0].startswith("OK") or reply[1].get("done"):
            break
    text, end = await stack.call("n3ds_recipe_end", note="e2e")
    assert text.startswith("OK"), text
    return nexts, end


def failed_step(nexts: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """The one step record a ``n3ds_recipe_next`` reply carries as FAILED."""
    rows = [r for _, d in nexts for r in d.get("records", []) if r.get("class") == "FAILED"]
    assert len(rows) == 1, nexts
    return rows[0]


async def test_recipe_check_passes_and_run_ends_fail_at_hang(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack()
    _, data = await stack.call("n3ds_explore", **HANG_ARGS)
    recipe = data["findings"][0]["recipe"]
    # The hang step is `expect = "alive"`: with the bug in, the app is hung and the run ends FAIL at the hang step (EXPECT_FAILED).
    nexts, end = await run_recipe(stack, recipe)
    row = failed_step(nexts)
    assert end["verdict"] == "FAIL" and row["do"] == "hang" and row["reason"] == "expect_failed" and "hung" in row["text"], (row, end)
    # The same recipe on a fake with the bug gone: the check passes and the run ends PASS (a PASS reads "fixed").
    stack.world.triggers = {}
    nexts, end = await run_recipe(stack, recipe)
    assert end["verdict"] == "PASS" and any(r["do"] == "hang" and r["class"] == "OK" for _, d in nexts for r in d["records"]), (nexts, end)


async def test_emu_fault_shrinks_and_recipe_ends_fail_at_crash_check(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack()
    text, data = await stack.call("n3ds_explore_emu", **FAULT_ARGS)
    assert text.startswith("OK"), text
    row = data["findings"][0]
    assert row["kind"] == "fault" and row["shrink"]["to"] == 1 and row["shrink"]["stopped_by"] == "done"
    assert stack.world.calls == []  # the emulator explore touched no console tool
    nexts, end = await run_recipe(stack, row["recipe"])
    row = failed_step(nexts)
    assert end["verdict"] == "FAIL" and row["do"] == "crash_check" and "kit_crash_here" in row["text"], (row, end)


# ------------------------------------------------------------------------------------------------------------------------ evidence
async def test_evidence_under_run_folder_0700(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack()
    _, data = await stack.call("n3ds_explore", **HANG_ARGS)
    folder = stack.rig.console.run.runs_root / data["run"]
    names = {p.name for p in (folder / "explore").iterdir()}
    assert {"session.json", "log.json", "finding-1.json", "shrink-1.json", "min-1.json"} <= names
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700 and stat.S_IMODE((folder / "explore").stat().st_mode) == 0o700
    assert {stat.S_IMODE(p.stat().st_mode) for p in (folder / "explore").iterdir()} == {0o600}
    assert str(stack.state) not in json.dumps(data)  # the reply names the run, never a path


# ------------------------------------------------------------------------------------------------------------------------ the latch
async def test_latch_set_refused(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack()
    stack.rig.guard.latch_reason = "kept"
    for tool, args in (("n3ds_explore", HANG_ARGS), ("n3ds_explore", {**HANG_ARGS, "resume_run": "any-run"})):
        text, _ = await stack.call(tool, **args)
        assert "REFUSED latch_set" in text, text
    assert stack.world.calls == [] and stack.world.presses == 0  # nothing reached the console


# ------------------------------------------------------------------------------------------------------------------------ resume
async def test_resume_run_continues_a_stopped_shrink(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack()
    text, first = await stack.call("n3ds_explore", **{**HANG_ARGS, "max_replays": 4})
    row = first["findings"][0]
    assert row["shrink"]["stopped_by"] == "budget" and row["shrink"]["to"] > 1, row
    done = row["shrink"]["replays"]
    assert row["shrink"]["detail"].startswith("max_replays"), row  # the stop names the knob to raise
    text, second = await stack.call("n3ds_explore", **{**HANG_ARGS, "resume_run": first["run"], "max_replays": 60})
    assert text.startswith("OK"), text
    again = second["findings"][0]
    assert again["shrink"]["stopped_by"] == "done" and again["shrink"]["to"] == 1 and again.get("recipe", "").startswith(f"{APP}/x"), again
    assert again["shrink"]["from"] == row["shrink"]["to"]  # it starts from the checkpoint's items, not from the whole log
    assert again["shrink"]["replays"] > done  # the checkpoint's count carries on, the cache keeps tested candidates from replaying
    assert second["run"] != first["run"] and second["actions_sent"] == first["actions_sent"]


# ------------------------------------------------------------------------------------------------------------------------ a fault on the console
async def test_fault_on_console_reply_carries_stopped_exits(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack()
    text, data = await stack.call("n3ds_explore", **FAULT_ARGS)
    assert text.startswith("OK") and STOPPED_EXITS in text, text
    row = data["findings"][0]
    assert row["kind"] == "fault" and row["shrink"]["stopped_by"] == "fault_on_console" and row["shrink"]["replays"] == 0
    assert stack.world.app.inputs_after_stop == 0 and "n3ds_kill" not in stack.world.names()  # input stopped at once; never closed or reset


# ------------------------------------------------------------------------------------------------------------------------ a cold start by hand
async def test_console_hang_on_the_link_route_keeps_the_finding_and_skips_the_shrink(make_stack: Callable[..., Stack]) -> None:
    """The real link route: n3ds_kill is REFUSED close_from_home, so no shrink test or paced replay can start; the run keeps its finding."""
    stack = make_stack(by_hand=True)
    text, data = await stack.call("n3ds_explore", **HANG_ARGS)
    assert text.startswith("OK") and "n3ds_explore_emu" in text and "only a person closes it" in text, text
    row = data["findings"][0]
    assert row["kind"] == "hang" and row["shrink"]["stopped_by"] == "cold_start_by_hand" and row["shrink"]["replays"] == 0
    assert row["shrink"]["paced"].startswith("not_run") and "recipe" not in row and "n3ds_explore_emu" in row["shrink"]["detail"]
    assert not {"n3ds_kill", "n3ds_launch"} & set(stack.world.names()[1:])  # only the first launch; nothing to close or restart


async def test_console_fault_on_the_link_route_names_the_exits_and_the_emulator(make_stack: Callable[..., Stack]) -> None:
    stack = make_stack(by_hand=True)
    text, data = await stack.call("n3ds_explore", **FAULT_ARGS)
    assert text.startswith("OK") and STOPPED_EXITS in text and "n3ds_explore_emu" in text, text
    assert data["findings"][0]["shrink"]["stopped_by"] == "cold_start_by_hand" and "n3ds_kill" not in stack.world.names()


def test_the_explore_tool_text_says_the_shrink_needs_a_hand_before_the_first_input(make_stack: Callable[..., Stack]) -> None:
    text = next(s.description for s in make_stack().registry.active() if s.name == "n3ds_explore")
    assert "cold start" in text and "n3ds_explore_emu" in text and "skipped" in text
