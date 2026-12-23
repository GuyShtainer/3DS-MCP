"""B2-FIX-D: each test pins one finding of the B2 re-check C (N1, N2, N4 and the M1 timing test). Each fails on the code before the fix."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests import test_explore_console as tec
from tests.test_explore_console import World, make_backend, run_body
from threeds_mcp.explore import tools as etools
from threeds_mcp.explore.console import ConsoleBackend, ConsoleLatched
from threeds_mcp.explore.model import GEN_VERSION, Action, ExploreLog, Sent
from threeds_mcp.explore.signature import from_hang
from threeds_mcp.server.gate import GateSession

pytestmark = pytest.mark.anyio

EXTRA_WALL_MS = 1000  # every input child takes this much longer than its play (a slow console), so a dropped action must carry it
MARGIN_MS = 2000  # the fault needs action B at its original run time less this


def _press(buttons: list[str], hold_ms: int, gap_ms: int = 500) -> Action:
    return Action("press", {"buttons": buttons, "hold_ms": hold_ms}, gap_ms)


def _actions() -> list[Action]:
    """Eight presses: noise, the needed A (index 2), noise, then B (the last). Each hold is its own id."""
    seq = [["X"], ["Y"], ["A"], ["L"], ["R"], ["UP"], ["DOWN"], ["B"]]
    return [_press(b, 100 + i) for i, b in enumerate(seq)]


def _timed_fault(world: World) -> None:
    """The app breaks when B plays after an A and at run time >= ``world.min_start_ms``; every press's wall varies (the live mean drifts)."""

    def on_press(count: int) -> None:
        call = world.calls[-1][1]
        app = world.app
        start = app._ms - (call["hold_ms"] + 100)  # noqa: SLF001 - the app's own running time when this press began
        if call["buttons"] == ["A"]:
            app.a_seen = True  # type: ignore[attr-defined]
        if call["buttons"] == ["B"] and getattr(app, "a_seen", False) and start >= world.min_start_ms:  # type: ignore[attr-defined]
            world.b_start = start  # type: ignore[attr-defined]
            app._fire("panic")  # noqa: SLF001
        world.advance(EXTRA_WALL_MS + 150 * (count % 4))  # the input child's own wall time, and it varies

    world.on_press = on_press
    world.min_start_ms = 0  # type: ignore[attr-defined]


async def _timing_shrink(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Explore finds the break at B, then the real ``_shrink_finding`` shrinks it. Returns the minimal log and what was replayed."""
    world = World(close_works=True)
    _timed_fault(world)
    seen: dict[str, Any] = {"world": world}
    monkeypatch.setattr(etools, "GAPS", None)  # no compress phase: it replays the same actions with other gaps on purpose

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        run = await be.explore(300, iter(_actions()), seed=1)
        assert run.findings, (run.stopped_by, run.detail, run.actions_sent, [c[0] for c in world.calls][:12])
        assert run.findings[0].kind == "panic", run.findings
        world.min_start_ms = world.b_start - MARGIN_MS  # type: ignore[attr-defined]
        played: list[tuple[tuple[int, ...], tuple[int, ...]]] = []
        real = be.replay

        async def replay(log: ExploreLog, watch_s: float) -> Any:
            played.append((tuple(x.action.args["hold_ms"] for x in log.sent), tuple(x.action.gap_ms for x in log.sent)))
            return await real(log, watch_s)

        be.replay = replay  # type: ignore[method-assign]
        plan = SimpleNamespace(total_s=10**6, t0=0.0, shrink_s=10**6, max_replays=200)
        seen["frozen_ms"] = round(be.input_s * 1000)
        seen["minimal"], seen["row"], seen["confirm"] = await etools._shrink_finding(
            be, run.log, run.findings[0], plan, tmp_path, console=True, clock=lambda: 0.0
        )
        seen["played"], seen["be"], seen["run"] = played, be, run

    await run_body(world, body)
    return seen


def _same_drop_with_two_keys(played: list[tuple[tuple[int, ...], tuple[int, ...]]]) -> int:
    """How many candidates (same actions) were replayed with two different sets of gaps: one drop that got two cache keys."""
    gaps_by_actions: dict[tuple[int, ...], set[tuple[int, ...]]] = {}
    for holds, gaps in played:
        gaps_by_actions.setdefault(holds, set()).add(gaps)
    return sum(1 for gaps in gaps_by_actions.values() if len(gaps) > 1)


# ------------------------------------------------------------------------------------------------------------------ M1 timing test
async def test_m1_a_console_shrink_keeps_the_time_the_fault_needs(isolated_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A fault that needs B at run time T or later: the real shrink drops every noise press and the minimal log still breaks (the carry
    puts each dropped press's gap, hold and input wall into the next gap). N1 in the same run: no single drop is replayed under two keys."""
    seen = await _timing_shrink(tmp_path, monkeypatch)
    holds = [s.action.args["hold_ms"] for s in seen["minimal"].sent]
    assert holds == [102, 107], holds  # A and B only
    assert seen["row"]["stopped_by"] == "done" and seen["confirm"] == etools.CONFIRMED
    assert _same_drop_with_two_keys(seen["played"]) == 0, seen["played"]
    assert max(Counter(seen["played"]).values()) <= 2  # tries=2 at most for a candidate that does not reproduce


async def test_m1_without_the_carry_the_minimal_log_keeps_noise(isolated_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The proof the timing test bites: with ``carry_ms=None`` B arrives too early, so the noise presses cannot all be dropped."""
    real = etools.keep_time
    monkeypatch.setattr(etools, "keep_time", lambda items, drop, carry_ms=None: real(items, drop, None))
    seen = await _timing_shrink(tmp_path, monkeypatch)
    assert len(seen["minimal"].sent) > 2


# ------------------------------------------------------------------------------------------------------------------ N1
async def test_n1_the_live_input_mean_would_give_one_drop_two_keys(isolated_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The proof for N1: with the carry read live (the old code) a drop is replayed under two gaps."""
    real = ConsoleBackend.carry_ms
    monkeypatch.setattr(ConsoleBackend, "carry_ms", lambda self, action, input_ms=None: real(self, action))
    seen = await _timing_shrink(tmp_path, monkeypatch)
    assert _same_drop_with_two_keys(seen["played"]) > 0


async def test_n1_the_frozen_input_is_in_the_checkpoint_and_a_resume_hits_the_cache(isolated_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = await _timing_shrink(tmp_path, monkeypatch)
    data = json.loads((tmp_path / etools.FOLDER / "shrink-1.json").read_text())
    assert data["input_ms"] == seen["frozen_ms"]
    log = seen["run"].log
    state = etools._resume_state(tmp_path, 1, log)
    assert state.input_ms == seen["frozen_ms"]
    state.phase = "onemin"  # the single drops of the last round are in the cache: a resume asks for no replay (max_replays 0)
    be = seen["be"]
    be._input_walls[:] = [9.0]  # noqa: SLF001 - the live mean is now far from the frozen one
    plan = SimpleNamespace(total_s=10**6, t0=0.0, shrink_s=10**6, max_replays=0)
    world = seen["world"]
    tec.WORLD.append(world)
    found = seen["run"].findings[0]

    async def body(r: Any, s: GateSession) -> None:
        resumed = make_backend(world, r, s, tmp_path)
        resumed._input_walls[:] = [9.0]  # noqa: SLF001
        await etools._shrink_finding(resumed, log, found, plan, tmp_path, console=True, clock=lambda: 0.0, resume=state)

    await run_body(world, body)
    assert json.loads((tmp_path / etools.FOLDER / "shrink-1.json").read_text())["phase"] == "done"  # past onemin on cache hits alone (compress is off in these runs)


async def test_n1_an_old_checkpoint_without_input_ms_freezes_from_the_current_mean(isolated_env: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = await _timing_shrink(tmp_path, monkeypatch)
    path = tmp_path / etools.FOLDER / "shrink-1.json"
    data = json.loads(path.read_text())
    del data["input_ms"]
    path.write_text(json.dumps(data))
    assert etools._resume_state(tmp_path, 1, seen["run"].log).input_ms is None


# ------------------------------------------------------------------------------------------------------------------ N2
async def test_n2_a_recorded_hang_is_not_overwritten_by_the_tail_shot(isolated_env: Any, tmp_path: Path) -> None:
    """The hang is recorded by the tail's hang check; the app is at HOME (``left``) so a shot after it would end the run as "left"."""
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    chord = Action("chord", {"buttons": ["ZL", "ZR", "B"], "hold_ms": 100}, 400)  # the chord that hangs the fake app
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (Sent(chord, 500, "OK"),), ())

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, hang_every_s=300, shot_every_s=300)
        await be.explore(1, iter([]), seed=1)
        await be.reset()
        world.app.left = True
        world.calls.clear()
        seen["outcome"] = await be.replay(log, 15.0)

    await run_body(world, body)
    assert seen["outcome"].kind == "hang"
    assert world.names()[-1] == "n3ds_hang_check" and "n3ds_screenshot" not in world.names()  # nothing was sent after the hang


async def test_n2_the_catch_is_read_before_the_tail_shot(isolated_env: Any, tmp_path: Path) -> None:
    """A stop already in the catch ends the run with no shot sent."""
    world = World()
    seen: dict[str, Any] = {}

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        await be.explore(1, iter([]), seed=1)
        run = be._new_run(1)  # noqa: SLF001
        world.app.state, world.app.stop = "fault", SimpleNamespace(pc=0x100123, function="kit_crash", signal=11, r0=0)
        world.calls.clear()
        await be._tail(run, 0.0)  # noqa: SLF001
        seen["end"] = run.end

    await run_body(world, body)
    assert seen["end"] == "fault" and "n3ds_screenshot" not in world.names()


async def test_n2_an_open_run_still_takes_its_one_tail_shot(isolated_env: Any, tmp_path: Path) -> None:
    world = World()

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path)
        await be.explore(1, iter([]), seed=1)
        world.calls.clear()
        run = be._new_run(1)  # noqa: SLF001
        await be._tail(run, 0.0)  # noqa: SLF001
        assert run.shots == 1

    await run_body(world, body)
    assert world.names() == ["n3ds_screenshot"]


# ------------------------------------------------------------------------------------------------------------------ N4
def test_n4_two_deadlocks_that_differ_only_in_lr_do_not_match() -> None:
    first = from_hang([{"id": 1, "pc": 0x1000, "lr": 0x2000}, {"id": 2, "pc": 0x1000, "lr": 0x3000}])
    second = from_hang([{"id": 1, "pc": 0x1000, "lr": 0x2000}, {"id": 2, "pc": 0x1000, "lr": 0x4000}])
    assert first != second and len(first[2]) == 2
    assert first == from_hang([{"id": 2, "pc": 0x1000, "lr": 0x3000}, {"id": 1, "pc": 0x1000, "lr": 0x2000}])  # thread order never matters


def test_n4_rows_with_no_pc_give_no_name() -> None:
    assert from_hang([{"id": 1, "error": "no registers"}, {"id": 2, "pc": 0, "lr": 5}]) == ("hang", "probe", ())


async def test_n4_a_hang_whose_threads_cannot_be_read_latches(isolated_env: Any, tmp_path: Path) -> None:
    """Rows with no pc at all are unclear: UNKNOWN (latched), not a quiet "suspected_hang"."""
    world = World(close_works=True)
    seen: dict[str, Any] = {}
    chord = Action("chord", {"buttons": ["ZL", "ZR", "B"], "hold_ms": 100}, 400)
    log = ExploreLog(1, GEN_VERSION, "cold_launch_catch", (Sent(chord, 500, "OK"),), ())

    async def body(r: Any, s: GateSession) -> None:
        be = make_backend(world, r, s, tmp_path, hang_every_s=300)
        await be.explore(1, iter([]), seed=1)
        be.catch.hang_rows = lambda file: [{"id": 1, "error": "no registers"}]
        await be.reset()
        try:
            await be.replay(log, 15.0)
        except ConsoleLatched as exc:
            seen["exc"] = exc

    await run_body(world, body)
    assert "could not be read" in seen["exc"].detail
