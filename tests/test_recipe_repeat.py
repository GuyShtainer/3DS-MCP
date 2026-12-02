"""K23 (A6): the ``[[repeat]]`` block of recipe format 1: its schema and plan rules, one pass per ``n3ds_recipe_next``, the sleep to
each pass's mark, the late count, the catch touch (rev2 B1: 40 passes of 90 s keep the catch, a runner without the touch loses it),
the one repeat entry in results.json, and the finally's soak summary after a stop. Fake parent, fake executor, fake clock."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.catch_support import catch_rig, run_session
from tests.recipe_rf_support import MINI
from tests.recipe_runner_kw import bound
from tests.test_recipe_plan import run_plan
from tests.test_recipe_runner import FakeExec, FakeParent, Counters
from threeds_mcp.recipes.runner import Runner, TaintWatch
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.recipes.soak import soak_summary
from threeds_mcp.run.results import read_results
from threeds_mcp.server.deadlines import LOCK_IDLE_RELEASE_S
from threeds_mcp.server.gate import StepOutcome
from threeds_mcp.server.results import Reason, ResultClass, ok, refused

pytestmark = pytest.mark.anyio

HEAD = MINI.replace("format = 1", 'format = 1\nneeds = ["repeat"]\nmax_run_s = 10800', 1)
CATCH = '[[step]]\ndo = "catch"\n'
FINAL = '[[finally]]\ndo = "soak_summary"\n[[finally]]\ndo = "catch_end"\n'
BODY = '[[repeat.step]]\ndo = "preflight"\n[[repeat.step]]\ndo = "expect_probe"\nwhat = "counters"\n[[repeat.step]]\ndo = "hang"\n'


def recipe(times: int = 40, every_s: int = 90, body: str = BODY, main: str = CATCH, final: str = FINAL, head: str = HEAD) -> str:
    return f"{head}{main}\n[[repeat]]\ntimes = {times}\nevery_s = {every_s}\n{body}\n{final}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


# ---- schema and plan -----------------------------------------------------------------------------------------------
def invalid(text: str, match: str, code: str = "invalid") -> None:
    with pytest.raises(RecipeError, match=match) as info:
        run_plan(text, "mini")
    assert info.value.code == code


def test_a_wait_global_step_is_allowed_in_a_repeat_body():
    body = BODY + '[[repeat.step]]\ndo = "wait_global"\nname = "g_frame"\nvalue = 1\ntimeout_s = 5\n'
    assert run_plan(recipe(body=body), "mini").repeat is not None
    invalid(recipe(body=body.replace('name = "g_frame"', 'name = "0x1"')), "symbol|name")


def test_a_valid_block_plans_one_segment_per_pass_with_the_lease_note():
    plan = run_plan(recipe(), "mini")
    assert plan.repeat is not None and plan.repeat.times == 40 and plan.segments == plan.repeat.first_segment + 40
    assert plan.repeat.first_segment == 4  # MINI's launch, context and press, then the catch
    assert any(n.startswith("repeat: 40 passes, one every 90 s") for n in plan.notes)
    assert plan.lease_required_s <= 120 * 60


@pytest.mark.parametrize(("what", "text", "match"), [
    ("121 passes", recipe(times=121), "times"),
    ("0 passes", recipe(times=0), "times"),
    ("every_s 9", recipe(every_s=9), "every_s"),
    ("every_s 601", recipe(every_s=601), "every_s"),
    ("nine steps", recipe(body='[[repeat.step]]\ndo = "preflight"\n' * 9), "1 to 8 steps"),
    ("an input kind", recipe(body='[[repeat.step]]\ndo = "press"\nbuttons = ["A"]\n'), "not allowed in"),
    ("an unknown kind", recipe(body='[[repeat.step]]\ndo = "shot"\n'), "no such step type"),
    ("ask_human", recipe(body='[[repeat.step]]\ndo = "ask_human"\nsay = "x"\n'), "not allowed in"),
    ("wait_global (K22 is not here)", recipe(body='[[repeat.step]]\ndo = "wait_global"\n'), "wait_global|not allowed|no such step"),
    ("a nested repeat", recipe(body='[[repeat.step]]\ndo = "preflight"\n[[repeat.repeat]]\ntimes = 2\n'), "repeat"),
    ("every 0", recipe(body='[[repeat.step]]\ndo = "preflight"\nevery = 0\n'), "every"),
    ("every 61", recipe(body='[[repeat.step]]\ndo = "preflight"\nevery = 61\n'), "every"),
    ("every as text", recipe(body='[[repeat.step]]\ndo = "preflight"\nevery = "2"\n'), "every"),
    ("no step every pass", recipe(body='[[repeat.step]]\ndo = "preflight"\nevery = 2\n'), "every = 1"),
    ("a second block", recipe() + "\n[[repeat]]\ntimes = 1\nevery_s = 30\n[[repeat.step]]\ndo = \"preflight\"\n", "repeat"),
    ("no needs", recipe(head=MINI), "declares needs"),
])
def test_each_bad_block_is_recipe_invalid(what, text, match):
    invalid(text, match)


def test_an_unknown_needs_name_is_hidden():
    invalid(recipe(head=MINI.replace("format = 1", 'format = 1\nneeds = ["repeat", "nope"]', 1)), "does not have", code="hidden")


def test_every_5_runs_on_passes_0_5_10():
    body = '[[repeat.step]]\ndo = "preflight"\n[[repeat.step]]\ndo = "screenshot"\nwhich = "top"\nevery = 5\n'
    plan = run_plan(recipe(times=12, body=body, main="", final=""), "mini")
    shots = [p.repeat_pass for p in plan.steps if p.step.do == "screenshot"]
    pre = [p.repeat_pass for p in plan.steps if p.step.do == "preflight"]
    assert shots == [0, 5, 10] and pre == list(range(12))
    assert {p.step.id for p in plan.steps if p.step.do == "screenshot"} == {"r4-p0", "r4-p5", "r4-p10"}


def test_a_pass_call_over_600_s_is_invalid():
    big = '[[repeat.step]]\ndo = "hang"\n[[repeat.step]]\ndo = "screenshot"\nwhich = "both"\n'
    invalid(recipe(every_s=560, body=big), "a call holds 600 s")


def test_with_the_FAKE_test_budgets_the_shield_overrun_still_makes_a_light_pass_late():
    """These are tests/recipe_rf_support's fake budgets, not the real tools': the real figures are pinned in test_testapp_recipes."""
    plan = run_plan(recipe(times=3, every_s=90), "mini")
    assert plan.repeat.pass_worst_s[0] > 90 and plan.repeat.late_risk == (0, 1, 2)
    assert "may be late" in plan.notes[-1]
    first = plan.repeat.first_segment
    assert plan.segment_budget_s(first) > plan.segment_budget_s(first - 1) + 90  # the sleep is in the call's own deadline


# ---- the runner ----------------------------------------------------------------------------------------------------
class Soak(FakeExec):
    """A console that answers the soak body; each call costs ``cost`` fake seconds; ``slow`` adds seconds in one pass."""

    def __init__(self, t: list[float], root: Path, cost: float = 6.0, slow: dict[int, float] | None = None, nogo_at: int | None = None,
                 session: Any = None) -> None:
        super().__init__()
        self.t, self.root, self.cost, self.slow, self.nogo_at, self.session = t, root, cost, slow or {}, nogo_at, session

    def pass_of(self, tag: Any) -> int:
        return int(tag.step_id.rsplit("-p", 1)[1]) if "-p" in tag.step_id else -1

    async def __call__(self, parent: Any, call: Any, tag: Any) -> StepOutcome:
        k = self.pass_of(tag)
        self.t[0] += self.cost + self.slow.get(k, 0.0) * (call.tool == "n3ds_preflight")
        if call.tool == "n3ds_preflight":
            res = refused(Reason.NO_GO, "battery low") if k == self.nogo_at else ok("go", battery_pct=100 - k, charging=False)
        elif call.tool == "n3ds_probe_counters":
            res = ok("counters", frames=60 * (k + 1), frame_us_max=16_000, hist_ms={"<15": 50 * (k + 1), "<17.5": 10 * (k + 1)}, heap_high_water=1_000_000 + 4096 * k,
                     mem_free=5_000_000, ndsp_dry=0)  # fmt: skip
        elif call.tool == "n3ds_hang_check":
            gone = self.session is not None and self.session.ended is not None
            res = refused(Reason.HANG_NOT_CAUGHT, "the catch is gone") if gone else ok("alive", hung=False, source="catch")
        elif call.tool == "n3ds_soak_summary":
            res = soak_summary(self.root, call.args["run"])
        else:
            res = ok("fine")
        self.calls.append((call.tool, dict(call.args), tag))
        return StepOutcome(res, f"c{len(self.calls)}", False, False)


def build_runner(text: str, tmp_path: Path, *, nogo_at: int | None = None, slow: dict[int, float] | None = None, session: Any = None,
                 touch: Any = None, idle_tick: bool = False, on_sleep: Any = None, count: Any = None) -> tuple[Runner, Soak, list[float], list[float]]:
    t = [1000.0]
    waits: list[float] = []
    ex = Soak(t, tmp_path, slow=slow, nogo_at=nogo_at, session=session)
    folder = tmp_path / "run-1"
    folder.mkdir()
    plan = run_plan(text, "mini")
    count = count or Counters()

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        t[0] += seconds
        if on_sleep is not None:
            on_sleep()
        if idle_tick and session is not None:  # the server's idle tick (R1.6) runs while the call sleeps
            await session.idle_check(t[0], LOCK_IDLE_RELEASE_S)

    async def state() -> str:
        return "none" if session is None or session.ended is not None else "running"

    run = Runner(plan, run_id="run-1", executor=ex, taint=TaintWatch(generation=lambda: count.generation, faults=lambda: count.faults),
                 clock=lambda: t[0], sleep=sleep, folder=folder, touch_catch=touch, max_run_s=10800.0, **bound(plan, catch_state=state))
    return run, ex, t, waits


async def drive(run: Runner, limit: int = 400, lease: float = 20000.0) -> int:
    parent = FakeParent(lease=lease, left=20000.0)
    calls = 0
    while calls < limit:
        calls += 1
        if (await run.next(parent)).done:
            break
    return calls


async def test_each_pass_is_one_call_that_sleeps_to_its_mark(tmp_path):
    run, ex, t, waits = build_runner(recipe(times=5), tmp_path)
    main_calls = run.plan.repeat.first_segment
    calls = await drive(run)
    assert calls == main_calls + 5  # one n3ds_recipe_next per pass; the finally rides on the last pass's call
    assert len(waits) == 4 and all(0 < w <= 90 for w in waits)  # pass 0 starts the clock and sleeps nothing
    assert run._repeat_t0 is not None
    for k in range(5):  # the marks are absolute: pass k began at start + k * 90 at the earliest
        steps = [c for c in ex.calls if ex.pass_of(c[2]) == k]
        assert len(steps) == 3
    assert run.summary("PASS", "")["repeat"]["passes"] == 5 and run.summary("PASS", "")["repeat"]["late"] == 0


async def test_a_slow_pass_makes_the_next_one_late_and_never_moves_the_marks(tmp_path):
    run, ex, t, waits = build_runner(recipe(times=5), tmp_path, slow={1: 100.0})
    await drive(run)
    late = [e["pass"] for e in run._pass_log if e["late"]]
    assert late == [2]  # pass 1 ran 100 s over: pass 2 started after its mark and sleeps nothing
    assert len(waits) == 3  # passes 1, 3 and 4 slept; pass 2 did not
    assert run._pass_log[3]["late"] is False
    assert run.repeat_summary()["late"] == 1


async def test_soak_passes_jsonl_has_one_line_per_pass_and_the_summary_names_its_hash(tmp_path):
    run, _, _, _ = build_runner(recipe(times=4), tmp_path)
    await drive(run)
    lines = (tmp_path / "run-1" / "recipe" / "soak-passes.jsonl").read_text().splitlines()
    assert [json.loads(x)["pass"] for x in lines] == [0, 1, 2, 3]
    first = json.loads(lines[0])
    assert first["probe"]["heap_high_water"] == 1_000_000 and first["battery"]["pct"] == 100 and first["hang"]["hung"] is False
    files = run.repeat_summary()["files"]
    assert set(files) == {"soak-passes.jsonl", "soak-summary.json"} and all(len(v) == 64 for v in files.values())


async def test_results_json_of_40_passes_has_one_repeat_entry_and_passes_its_own_reader(tmp_path):
    run, _, _, _ = build_runner(recipe(), tmp_path)
    assert await drive(run) > 40
    assert len(run.records) > 40 * 3  # 120+ occurrences, far over any step list a results file keeps
    run._write_results("PASS", "")
    doc = read_results(tmp_path / "run-1")  # the reader's own caps and checks
    names = [s["name"] for s in doc["steps"]]
    assert names.count("repeat") == 1 and not any("-p" in n for n in names)
    assert [s["verdict"] for s in doc["steps"] if s["name"] == "repeat"] == ["OK"]


async def test_the_finally_passes_the_run_folder_name_to_the_soak_summary_and_it_is_written(tmp_path):
    run, ex, _, _ = build_runner(recipe(times=3), tmp_path)
    await drive(run)
    call = next(c for c in ex.calls if c[0] == "n3ds_soak_summary")
    assert call[1] == {"run": "run-1"}
    doc = json.loads((tmp_path / "run-1" / "recipe" / "soak-summary.json").read_text())
    assert doc["passes"] == 3 and doc["missed"] == 0


async def test_a_preflight_no_go_at_pass_3_ends_the_run_and_the_summary_is_still_written(tmp_path):
    run, ex, _, _ = build_runner(recipe(times=10), tmp_path, nogo_at=3)
    await drive(run)
    assert run.stop is not None and run.stop.rule == 4 and run.stop.reason is Reason.NO_GO
    assert len(run._pass_log) == 4  # passes 0 to 3 ran; 4 to 9 never did
    assert "n3ds_soak_summary" in ex.tools and ex.tools.count("n3ds_hang_check") == 3  # pass 3 stopped before its hang check
    doc = json.loads((tmp_path / "run-1" / "recipe" / "soak-summary.json").read_text())
    assert doc["passes"] == 4 and doc["missed"] == 6 and doc["battery"]["drop_pct"] == 2
    assert run.repeat_summary()["missed"] == 6
    run._write_results("UNPROVEN", "stopped")
    assert [s["verdict"] for s in read_results(tmp_path / "run-1")["steps"] if s["name"] == "repeat"] == ["REFUSED"]


# ---- the catch touch (rev2 B1) -------------------------------------------------------------------------------------
async def test_40_passes_of_90_s_keep_the_catch_with_the_touch(tmp_path):
    t = [1000.0]
    async with catch_rig(tmp_path, clock=lambda: t[0]) as rig:
        await run_session(rig)
        session = rig.session
        run, ex, t2, _ = build_runner(recipe(), tmp_path, session=session, touch=session.touch, idle_tick=True)
        t2[0] = t[0]
        run._clock = lambda: t2[0]
        session._clock = lambda: t2[0]  # noqa: SLF001 - one fake clock for the runner and the session
        session.last_used = t2[0]
        await drive(run)
        assert t2[0] - 1000.0 > 1.9 * LOCK_IDLE_RELEASE_S  # the soak ran past almost two idle windows
        assert session.ended is None and "n3ds_hang_check" in ex.tools
        assert all(c[2] is not None for c in ex.calls) and run.stop is None
        assert not [e for e in run._pass_log if e["hang"]["hung"] is not False]


async def test_without_the_touch_the_catch_is_lost_near_pass_20_and_the_hang_check_is_not_caught(tmp_path):
    t = [1000.0]
    async with catch_rig(tmp_path, clock=lambda: t[0]) as rig:
        await run_session(rig)
        session = rig.session
        run, ex, t2, _ = build_runner(recipe(), tmp_path, session=session, touch=None, idle_tick=True)  # the mutant: no touch
        t2[0] = t[0]
        run._clock = lambda: t2[0]
        session._clock = lambda: t2[0]  # noqa: SLF001
        session.last_used = t2[0]
        await drive(run)
        assert session.ended is not None and session.ended.why == "idle 30 min"
        assert run.stop is not None and run.stop.reason is Reason.HANG_NOT_CAUGHT
        lost_at = len(run._pass_log)
        assert 15 <= lost_at <= 25, lost_at  # 30 min of 90 s passes is about pass 20


async def test_touch_on_an_ended_or_stopped_session_changes_nothing(tmp_path):
    async with catch_rig(tmp_path) as rig:  # stopped at the entry: touch does not revive or mark it
        before = rig.session.last_used
        assert rig.session.touch() is False and rig.session.last_used == before
        await run_session(rig)
        rig.session.last_used = 0.0
        assert rig.session.touch() is True and rig.session.last_used > 0.0  # a live touch marks the session used
        await rig.session.end(why="test")
        stamp = rig.session.last_used
        with anyio.fail_after(1):
            assert rig.session.touch() is False
        assert rig.session.last_used == stamp and rig.session.ended is not None


async def test_the_touch_is_called_once_per_pass_and_a_raising_touch_does_not_end_the_run(tmp_path):
    seen: list[int] = []

    def touch() -> bool:
        seen.append(1)
        raise RuntimeError("boom")

    run, _, _, _ = build_runner(recipe(times=6), tmp_path, touch=touch)
    await drive(run)
    assert len(seen) == 6 and run.stop is None


# ---- the as-built fix round (review S4, N2, N3, N7) ---------------------------------------------------------------------
async def test_a_lease_that_covers_the_finally_but_not_the_sleep_stops_before_sleeping_and_the_finally_runs(tmp_path):
    """S4: 100 s of lease is left and the call would sleep 90 s: Stop 4 in this call, no sleep, the soak summary and catch_end run."""
    run, ex, _, waits = build_runner(recipe(times=10), tmp_path)
    await drive(run, limit=run.plan.repeat.first_segment + 1)  # the main steps and pass 0 (pass 0 has nothing to sleep for)
    assert len(run._pass_log) == 1 and not waits
    reserve = run.plan.finally_budget_s
    parent = FakeParent(lease=reserve + 100.0, left=20000.0)
    out = await run.next(parent)  # pass 1: it would sleep to its mark first
    assert run.stop is not None and run.stop.rule == 4 and run.stop.reason is Reason.LEASE_SHORT
    assert waits == [] and out.done  # no sleep, and the finally ran in this very call
    finals = [r.do for r in run.records if r.final]
    assert sorted(finals) == ["catch_end", "soak_summary"] and "n3ds_soak_summary" in ex.tools
    assert len(run._pass_log) == 1


async def test_a_taint_that_arrives_during_the_sleep_stops_the_run_before_the_pass_runs(tmp_path):
    """S4: the taint, digest and max_run_s checks run again after the sleep."""
    count = Counters()
    run, ex, _, waits = build_runner(recipe(times=6), tmp_path, count=count, on_sleep=lambda: setattr(count, "faults", count.faults + 1))
    await drive(run)
    assert waits and run.stop is not None and run.stop.rule == 5
    assert len(run._pass_log) == 1 and ex.tools.count("n3ds_probe_counters") == 1  # pass 1 never ran


async def test_max_run_s_is_checked_again_after_the_sleep(tmp_path):
    run, ex, t, waits = build_runner(recipe(times=6), tmp_path)
    await drive(run, limit=run.plan.repeat.first_segment + 1)  # the main steps and pass 0
    run.max_run_s = (t[0] - run._started) + 5.0  # still inside max_run_s at the call's start, past it once the sleep to pass 1's mark is done
    await run.next(FakeParent(lease=20000.0, left=20000.0))
    assert waits and run.stop is not None and run.stop.rule == 6 and len(run._pass_log) == 1


def test_a_written_id_that_looks_like_a_pass_occurrence_is_invalid_with_a_block():
    main = '[[step]]\nid = "x-p3"\ndo = "catch"\n'
    body = '[[repeat.step]]\nid = "x"\ndo = "preflight"\n'
    invalid(recipe(main=main, body=body), "-p<number>")


async def test_results_json_has_the_repeat_entry_when_no_pass_ran_and_it_comes_before_the_finally(tmp_path):
    """N3: a lease stop at pass 0 (that refused record is the pass's own) still leaves one repeat entry, SKIPPED, ahead of the finally's."""
    run, _, _, _ = build_runner(recipe(times=4), tmp_path)
    parent = FakeParent(lease=20000.0, left=20000.0)
    for _ in range(3):  # the main steps
        await run.next(parent)
    parent.lease = run.plan.finally_budget_s + 1.0  # not enough for pass 0
    await run.next(parent)
    assert run.stop is not None and run.stop.rule == 4 and not run._pass_log
    run._write_results("UNPROVEN", "stopped")
    names = [s["name"] for s in read_results(tmp_path / "run-1")["steps"]]
    assert names.count("repeat") == 1
    steps = read_results(tmp_path / "run-1")["steps"]
    assert [s["verdict"] for s in steps if s["name"] == "repeat"] == ["SKIPPED"]
    final_ids = [r.id for r in run.records if r.final]
    assert final_ids and all(names.index("repeat") < names.index(i) for i in final_ids)


async def test_the_touch_is_not_called_after_a_pass_that_ended_in_a_stop(tmp_path):
    """N7: the pass that stops the run (a preflight no-go) does not touch the catch; the passes before it do."""
    seen: list[int] = []
    run, _, _, _ = build_runner(recipe(times=10), tmp_path, nogo_at=3, touch=lambda: seen.append(1) or True)
    await drive(run)
    assert run.stop is not None and len(run._pass_log) == 4 and len(seen) == 3
