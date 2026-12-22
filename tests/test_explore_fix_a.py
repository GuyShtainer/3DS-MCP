"""B2-FIX-A: each test pins one finding of the B2 as-built review (B1, M1, M2, M4, M5, m1-m4, m6). Each fails on the code before the fix."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import test_explore_console as tec
from tests import test_explore_e2e as e2e
from tests.test_explore_e2e import make_stack  # noqa: F401 - the fixture
from tests.test_explore_console import World, explore_once, gen, make_backend, make_store, run_body
from threeds_mcp.explore import tools as etools
from threeds_mcp.explore.console import ConsoleBackend, ConsoleConfig, ConsoleLatched, ConsoleStop, Finding, replay_verdict
from threeds_mcp.explore.emulator import REPLAY_S_DEFAULT, EmulatorBackend
from threeds_mcp.explore.model import GEN_VERSION, Action, ExploreLog, Outcome, Sent
from threeds_mcp.explore.recipe_out import Finding as RecipeFinding
from threeds_mcp.explore.recipe_out import render
from threeds_mcp.explore.signature import from_hang
from threeds_mcp.explore.tools import ExploreServices, SessionView, _check_resume, _paced, _save_recipe, _soft_left_s
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

CHORDY = tec.CHORDY


# ------------------------------------------------------------------------------------------------------------------------ B1
async def test_b1_a_stop_whose_collect_lags_is_waited_for(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Any, s: GateSession) -> None:
        config = ConsoleConfig(run_id="explore-1", clock=world.clock, sleep=world.sleep)
        be = ConsoleBackend(r.gate, s, r.specs, tec.FakeCatch(world, lag_polls=4), tec.MANIFEST, make_store(tmp_path), config)
        seen["run"] = await be.explore(300, gen(3, CHORDY, ["ZL+ZR+A"]), seed=3)

    await run_body(world, body)
    run = seen["run"]
    assert run.stopped_by == "fault" and [f.kind for f in run.findings] == ["fault"]
    assert run.findings[0].signature == ("fault", 11, "kit_crash_here", "main")  # not ("stop", "None", ...) from an empty summary


async def test_b1_a_stop_never_collected_is_unknown_latched(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Any, s: GateSession) -> None:
        config = ConsoleConfig(run_id="explore-1", clock=world.clock, sleep=world.sleep, collect_wait_s=5.0)
        be = ConsoleBackend(r.gate, s, r.specs, tec.FakeCatch(world, lag_polls=10_000), tec.MANIFEST, make_store(tmp_path), config)
        seen["run"] = await be.explore(300, gen(3, CHORDY, ["ZL+ZR+A"]), seed=3)

    await run_body(world, body)
    assert seen["run"].stopped_by == "latched" and seen["run"].findings == () and "collecting" in seen["run"].detail


# ------------------------------------------------------------------------------------------------------------------------ M1
def _session_with_hangs(folder: Path, names: list[str]) -> Any:
    (folder / "catch").mkdir(parents=True)
    for number, name in enumerate(names, 1):
        report = [{"id": 1, "pc": 1, "frames": [f"0x00100010 {name}+0x4 (kit.c:9)"]}]
        (folder / "catch" / f"hang-{number}.json").write_text(json.dumps({"report": report}), encoding="utf-8")
    return SimpleNamespace(catch_session=SimpleNamespace(run_dir=folder, hangs=len(names), state="running", stops_collected=0))


def test_m1_real_session_view_gives_two_hangs_two_signatures(tmp_path: Path) -> None:
    client = _session_with_hangs(tmp_path, ["kit_deadlock_a", "kit_deadlock_b"])
    view = SessionView(client)
    second = from_hang(view.hang_rows("hang-2.json"))
    first = from_hang(view.hang_rows("hang-1.json"))
    assert first == ("hang", "probe", ("kit_deadlock_a",)) and second == ("hang", "probe", ("kit_deadlock_b",)) and first != second


def test_m1_no_report_is_not_an_empty_signature(tmp_path: Path) -> None:
    for session, file in ((None, "hang-1.json"), (SimpleNamespace(run_dir=None), "hang-1.json"), (SimpleNamespace(run_dir=tmp_path), None),
                          (SimpleNamespace(run_dir=tmp_path), "hang-2.json"), (SimpleNamespace(run_dir=tmp_path), "../hang-1.json")):
        with pytest.raises(LookupError):
            SessionView(SimpleNamespace(catch_session=session)).hang_rows(file)


def test_m2_a_reply_without_a_file_never_reads_an_older_replays_report(tmp_path: Path) -> None:
    """B2 fix C m2: two replays each write a first hang (``hang-1.json``, one run folder). The second's save failed, so its reply names no
    file: the first one's report is on disk but must not be read (before: the per-session counter picked it and it scored REPRODUCED)."""
    client = _session_with_hangs(tmp_path, ["kit_deadlock_a"])  # the first replay's report
    view = SessionView(client)
    assert from_hang(view.hang_rows("hang-1.json")) == ("hang", "probe", ("kit_deadlock_a",))
    with pytest.raises(LookupError):
        view.hang_rows(None)  # the second replay: hangs == 1 again, but the reply named no file


# ------------------------------------------------------------------------------------------------------------------------ M2
async def test_m2_console_fault_recipe_is_marked_unconfirmed(make_stack: Any) -> None:
    stack = make_stack()
    text, data = await stack.call("n3ds_explore", **e2e.FAULT_ARGS)
    row = data["findings"][0]
    assert row["shrink"]["paced"].startswith("not_run") and row["shrink"]["replays"] == 0
    assert row["recipe_unconfirmed"] is True and "unconfirmed" in row["recipe_note"]
    saved = (stack.state / "recipes" / e2e.APP / f"{row['recipe'].split('/')[1]}.toml").read_text(encoding="ascii")
    assert "# UNCONFIRMED" in saved and "(unconfirmed)" in saved


def test_m2_a_confirmed_recipe_carries_no_mark() -> None:
    manifest = SimpleNamespace(name="a", title_id="0004000000000001")
    plain = render("x", manifest, RecipeFinding(1, "fault", ("fault", 1)), [])
    marked = render("x", manifest, RecipeFinding(1, "fault", ("fault", 1), unconfirmed=True), [])
    assert "UNCONFIRMED" not in plain and "UNCONFIRMED" in marked


# ------------------------------------------------------------------------------------------------------------------------ M4
class PacedStub:
    reset_s, input_s = 60.0, 1.0

    def __init__(self, error: Exception | None = None) -> None:
        self.called, self.error = False, error

    async def paced_replay(self, steps: Any, watch_s: float) -> Outcome:
        self.called = True
        if self.error is not None:
            raise self.error
        return Outcome(("hang", "probe", ()), 0, "hang", {}, "detachable")


FOUND = Finding(1, "hang", ("hang", "probe", ()), 0, Outcome(("hang", "probe", ()), 0, "hang", {}, "detachable"))
LOG = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (Sent(Action("press", {"buttons": ["A"], "hold_ms": 100}, 200), 500, "OK"),), ())


async def test_m4_the_paced_confirm_waits_for_budget() -> None:
    short, roomy = PacedStub(), PacedStub()
    assert await _paced(short, LOG, FOUND, 15.0, 30.0) == "not_run (budget)" and not short.called
    assert await _paced(roomy, LOG, FOUND, 15.0, 600.0) == "reproduced" and roomy.called


def test_m4_launch_and_backup_time_count_in_the_total() -> None:
    plan = SimpleNamespace(total_s=1000, t0=100.0)
    assert _soft_left_s(plan, lambda: 100.0) == 1000 - etools.END_SLACK_S
    assert _soft_left_s(plan, lambda: 400.0) == 1000 - etools.END_SLACK_S - 300.0  # 300 s went on the launch and the backup


# ------------------------------------------------------------------------------------------------------------------------ M5
async def test_m5_a_replay_that_leaves_the_app_stops_the_shrink(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", tuple(Sent(Action("press", {"buttons": ["A"], "hold_ms": 100}, 200), 500 + 2000 * i, "OK") for i in range(6)), ())

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, shot_every_s=5.0)
        await be.explore(1, iter([]), seed=1)
        world.on_press = lambda count: setattr(world.app, "left", count >= 2)
        seen["verdict"] = await replay_verdict(be, log, ("fault", 11), 5.0)

    await run_body(world, body)
    assert (seen["verdict"].kind, seen["verdict"].stop) == ("stop", "left")


async def test_b1_a_replay_shorter_than_shot_every_s_still_looks_for_home(isolated_env: Any, tmp_path: Path) -> None:
    """B2 fix C B1: the app is at HOME from the first press and the replay ends long before the first due shot (50 s)."""
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", tuple(Sent(Action("press", {"buttons": ["A"], "hold_ms": 100}, 200), 500 + 300 * i, "OK") for i in range(2)), ())

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, shot_every_s=50.0)
        await be.explore(1, iter([]), seed=1)
        world.on_press = lambda count: setattr(world.app, "left", count >= 1)
        seen["verdict"] = await replay_verdict(be, log, ("fault", 11), 1.0)

    await run_body(world, body)
    assert (seen["verdict"].kind, seen["verdict"].stop) == ("stop", "left")


async def test_m5_the_reply_of_a_left_shrink_is_failed_app_not_running() -> None:
    run = SimpleNamespace(stopped_by="done", actions_sent=1, detail="")
    rows = [{"shrink": {"stopped_by": "left"}}]
    result = etools._verdict_result(run, rows, {"seed": 1})
    assert result.cls.value == "FAILED" and result.reason is Reason.APP_NOT_RUNNING


# ------------------------------------------------------------------------------------------------------------------------ m1, m2
async def test_m1_a_latched_paced_confirm_is_a_latched_row_not_an_exception() -> None:
    assert await _paced(PacedStub(ConsoleLatched("x")), LOG, FOUND, 15.0, 600.0) == "latched"
    assert (await _paced(PacedStub(ConsoleStop("stuck_stop")), LOG, FOUND, 15.0, 600.0)) == "not_run (stuck_stop)"


def test_m2_no_recipe_after_a_latched_shrink() -> None:
    row = _save_recipe(None, None, LOG, FOUND, "confirmed", "latched")  # type: ignore[arg-type]  # a recipe write would touch ``None``
    assert "recipe" not in row and "UNKNOWN" in row["recipe_note"]


# ------------------------------------------------------------------------------------------------------------------------ m3
async def test_m3_running_compares_by_process_key() -> None:
    listed = SimpleNamespace(result=SimpleNamespace(cls=etools.ResultClass.OK, data={"processes": [{"name": "3ds-mcp"}]}))

    class Gate:
        async def run_step(self, session: Any, spec: Any, args: Any, tag: Any) -> Any:
            return listed

    registry = SimpleNamespace(active=lambda: [SimpleNamespace(name="n3ds_processes")])
    services = ExploreServices(None, Gate(), registry, lambda: None, lambda: Path("."), lambda: Path("."))
    assert await services.running(SimpleNamespace(), SimpleNamespace(process_name="3DS-MCP kit")) is True
    assert await services.running(SimpleNamespace(), SimpleNamespace(process_name="other")) is False


# ------------------------------------------------------------------------------------------------------------------------ m4
def test_m4_resume_refuses_another_tools_run(tmp_path: Path) -> None:
    folder = tmp_path / "run-1" / "explore"
    folder.mkdir(parents=True)
    (folder / "session.json").write_text(json.dumps({"tool": "n3ds_explore_emu", "app": "a"}), encoding="ascii")
    services = SimpleNamespace(runs_root=lambda: tmp_path)
    manifest = SimpleNamespace(name="a")
    with pytest.raises(Refused) as err:
        _check_resume(services, "run-1", manifest, "n3ds_explore")  # type: ignore[arg-type]
    assert err.value.reason is Reason.BAD_ARGUMENT
    assert _check_resume(services, "run-1", manifest, "n3ds_explore_emu")[1]["tool"] == "n3ds_explore_emu"  # type: ignore[arg-type]


async def test_m4_resume_checks_the_running_app_before_the_backup(make_stack: Any) -> None:
    stack = make_stack()
    _, first = await stack.call("n3ds_explore", **{**e2e.HANG_ARGS, "max_replays": 4})

    async def running(session: Any, manifest: Any) -> bool:
        return True

    stack.services.app_running = running
    text, _ = await stack.call("n3ds_explore", **{**e2e.HANG_ARGS, "resume_run": first["run"]})
    assert "REFUSED app_running" in text, text


# ------------------------------------------------------------------------------------------------------------------------ m6
def test_m6_the_emulator_shrink_has_an_estimate() -> None:
    backend = EmulatorBackend(lambda *a: None, {}, None, lambda pc: None)  # type: ignore[arg-type,return-value]
    assert backend.estimate_s(0, 3, 2.0) == REPLAY_S_DEFAULT
    backend._walls.append(90.0)
    assert backend.estimate_s(0, 3, 2.0) == 90.0


async def test_m6_an_emulator_that_goes_away_mid_shrink_keeps_the_finding(make_stack: Any) -> None:
    stack = make_stack()
    base = e2e.EmuFake()
    calls: list[int] = []
    real = base.replay

    async def replay(log: Any, watch_s: float) -> Outcome:
        calls.append(1)
        if len(calls) > 1:
            raise etools.EmulatorUnavailable("the PC went away")
        return await real(log, watch_s)

    base.replay = replay  # type: ignore[method-assign]
    stack.services.emulator_backend = lambda manifest, start: base
    text, data = await stack.call("n3ds_explore_emu", **e2e.FAULT_ARGS)
    assert data["findings"][0]["kind"] == "fault" and data["findings"][0]["shrink"]["stopped_by"] == "emulator_unavailable", text


# ------------------------------------------------------------------------------------------------------------------------ B2 fix C
async def test_m1_a_dropped_console_input_carries_its_call_time(isolated_env: Any, tmp_path: Path) -> None:
    """B2 fix C M1: a dropped console action took its gap, its hold and the input child's wall time; the next survivor's gap takes all three."""
    world = World()
    items = [Sent(Action("press", {"buttons": ["A"], "hold_ms": 100}, gap), 0, "OK") for gap in (200, 300, 400)]
    seen: dict[str, Any] = {}

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        seen["carry"] = be.carry_ms
        seen["input_s"] = be.input_s

    await run_body(world, body)
    carry = seen["carry"]
    kept = etools.keep_time(items, [1], carry)
    assert seen["input_s"] == 1.0 and carry(items[1].action) == 300 + 100 + 1000
    assert [s.action.gap_ms for s in kept] == [200, 400 + 1400]
    assert etools.keep_time(items, [1])[1].action.gap_ms == 400 + 400  # no backend carry: gap + hold only


class ShrinkStub(PacedStub):
    """A console backend whose every replay reproduces and whose paced replay finds the app at HOME."""

    estimate_s = lambda self, *a: 1.0  # noqa: E731

    async def reset(self) -> None:
        return None

    async def replay(self, log: Any, watch_s: float) -> Outcome:
        return FOUND.outcome


@pytest.mark.parametrize("kind", ["fault", "hang"])
async def test_m4_a_paced_replay_that_leaves_the_app_is_a_left_stop_not_a_confirmed_recipe(tmp_path: Path, kind: str) -> None:
    """B2 fix C m4: ``not_run (left)`` used to leave ``stopped_by`` done, the recipe confirmed and the reply OK."""
    plan = SimpleNamespace(total_s=100000, t0=0.0, shrink_s=1000, max_replays=5)
    found = Finding(1, kind, ("hang", "probe", ()), 0, Outcome(("hang", "probe", ()), 0, kind, {}, "detachable"))
    stub = ShrinkStub(ConsoleStop("left", "a link shot matched the HOME menu"))
    _, row, confirm = await etools._shrink_finding(stub, LOG, found, plan, tmp_path, console=True, clock=lambda: 0.0)
    assert row["stopped_by"] == "left" and confirm == etools.NOT_CONFIRMED and row["paced"] == "not_run (left)"


def test_m1_a_symbol_less_hang_is_named_by_its_pcs() -> None:
    """B2 fix C m1: rows with no frames used to give an empty name set that matched any other hang."""
    first = from_hang([{"id": 1, "pc": 0x100010}, {"id": 2, "pc": 0x100020, "frames": []}])
    second = from_hang([{"id": 1, "pc": 0x100030}])
    assert first == ("hang", "probe", ("pc:0x100010/lr:0x0", "pc:0x100020/lr:0x0")) and first != second
    assert from_hang([{"id": 1, "error": "no registers"}]) == ("hang", "probe", ())  # no pcs either: no name at all


async def test_m1_a_hang_with_no_name_is_not_a_finding(isolated_env: Any, tmp_path: Path) -> None:
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    chord = Action("chord", {"buttons": ["ZL", "ZR", "B"], "hold_ms": 100}, 400)  # the chord that hangs the fake app
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (Sent(chord, 500, "OK"),), ())

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, hang_every_s=300)
        await be.explore(1, iter([]), seed=1)
        be.catch.hang_rows = lambda file: [{"id": 1, "pc": 0x100010, "frames": ["0x100010 svcWaitSynchronization+0x4 (svc.s:1)"]}]  # only waits
        await be.reset()
        seen["outcome"] = await be.replay(log, 15.0)
        seen["events"] = [e.kind for e in be.last_run.events]

    await run_body(world, body)
    assert seen["outcome"].signature is None and "suspected_hang" in seen["events"]


async def test_m3_a_fault_collected_before_the_run_is_armed_is_still_recorded(isolated_env: Any, tmp_path: Path) -> None:
    """B2 fix C m3: the baseline is 0 (a fresh launch), not the count read after the launch."""
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        run = be._new_run(1)  # noqa: SLF001
        assert run.collected0 == 0
        world.app.state, world.app.stop = "fault", SimpleNamespace(pc=0x100123, function="kit_crash", signal=11, r0=0)
        be._arm(run)  # noqa: SLF001 - the stop was already collected when the run is armed (the old baseline read 1 here)
        await be._stopped(run)  # noqa: SLF001 - must not wait on the full bound
        seen["end"] = run.end

    await run_body(world, body)
    assert seen["end"] == "fault"


async def test_m3_a_catch_lost_during_the_collect_ends_the_wait_at_once(isolated_env: Any, tmp_path: Path) -> None:
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, collect_wait_s=600.0)
        await be.explore(1, iter([]), seed=1)
        run = be._new_run(1)  # noqa: SLF001
        world.app.state = "fault"
        world.lost = True
        seen["t0"] = world.now
        try:
            await be._await_collected(run)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            seen["exc"] = exc
        seen["waited"] = world.now - seen["t0"]

    await run_body(world, body)
    assert "catch ended" in seen["exc"].detail and seen["exc"].how == "latched" and seen["waited"] < 5.0
