"""K7-2b Part C: crash_check's two legs, the timed windows with n3ds_quiet, CATCH_LEFT and overrides_left, rule 15."""

from __future__ import annotations

import pytest

from tests.recipe_runner_kw import bound
from threeds_mcp.run.tags import Tag
from tests.recipe_rf_support import MINI
from tests.test_recipe_runner import FakeExec, FakeParent, make
from threeds_mcp.recipes import runner as runner_module
from threeds_mcp.recipes.runner import RunnerRefused, TaintWatch, start_run
from threeds_mcp.server.results import Reason, ResultClass, failed, ok, refused
from tests.test_recipe_plan import run_plan

pytestmark = pytest.mark.anyio

CRASH = MINI + '[[step]]\ndo = "crash_check"\n[[finally]]\ndo = "close"\n'
WINDOW = MINI + '[[step]]\ndo = "press"\nbuttons = ["A"]\ntimed = "w"\n[[step]]\ndo = "sleep"\nseconds = 1\ntimed = "w"\n[[finally]]\ndo = "close"\n'
ONE = MINI + '[[step]]\ndo = "press"\nbuttons = ["A"]\ntimed = true\n[[finally]]\ndo = "close"\n'
STOP_LOG = "state: stopped\n3 stop: fault: signal 11"  # the real row text: gdb/tools.py log_body, "{n} {kind}: {text}" with text "{kind}: signal {s}"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


async def drain(run, parent=None):
    parent = parent or FakeParent()
    while not (out := await run.next(parent)).done:
        pass
    return out


def crash_record(run):
    return next(r for r in run.records if r.do == "crash_check")


# ---- crash_check ---------------------------------------------------------------------------------------------------
async def test_crash_check_with_no_catch_calls_only_errf_and_no_screen_is_ok():
    seen: list[str] = []
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_errf_check=ok("no error screen")), catch="none", record_sink=lambda r: seen.append(run.tracker.state) if r.do == "crash_check" else None)
    await drain(run)
    assert "n3ds_errf_check" in ex.tools and "n3ds_catch_log" not in ex.tools
    assert crash_record(run).cls is ResultClass.OK and seen == ["unknown"]  # the errf leg unsettles the tracker


async def test_crash_check_with_a_live_catch_reads_only_the_stop_log():
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_catch_log=ok("state: running")), catch="running")
    await drain(run)
    assert "n3ds_errf_check" not in ex.tools and ex.calls[ex.tools.index("n3ds_catch_log")][1]["kind"] == "stops"
    rec = crash_record(run)
    assert rec.cls is ResultClass.OK and "errf not checked: a catch is live" in rec.text


async def test_a_stop_in_the_catch_log_is_failed_expect_failed():
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_catch_log=ok(STOP_LOG)), catch="running")
    await drain(run)
    rec = crash_record(run)
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and "the app stopped" in rec.text
    assert run.verdict()[0] == "FAIL"


ENTRY_LOG = "state: running\n1 stop: entry: signal 5"  # the real rows: every caught launch logs its entry stop (gdb/catch.py add("stop", ...))


async def test_b1_the_entry_stop_of_a_caught_launch_is_not_a_crash():
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_catch_log=ok(ENTRY_LOG)), catch="running")
    await drain(run)
    rec = crash_record(run)
    assert rec.cls is ResultClass.OK and run.verdict()[0] == "PASS"


@pytest.mark.parametrize("row", ["2 stop: interrupt: signal 2", "2 stop: breakpoint: signal 5"])
async def test_b1_an_interrupt_or_a_breakpoint_stop_is_not_a_crash(row):
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_catch_log=ok(f"state: stopped\n1 stop: entry: signal 5\n{row}")), catch="running")
    await drain(run)
    assert crash_record(run).cls is ResultClass.OK


@pytest.mark.parametrize("row", ["3 stop: fault: signal 11", "3 stop: svcbreak: signal 2", "3 stop: other: signal 5"])
async def test_b1_a_fault_after_the_entry_stop_is_failed(row):
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_catch_log=ok(f"state: stopped\n1 stop: entry: signal 5\n{row}")), catch="running")
    await drain(run)
    rec = crash_record(run)
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and row in rec.text


async def test_b1_the_catch_leg_reads_from_the_baseline_and_advances_it():
    two = MINI + '[[step]]\ndo = "crash_check"\n[[step]]\ndo = "crash_check"\n[[finally]]\ndo = "close"\n'
    run, ex, _ = make(two, ex=FakeExec(n3ds_catch_log=ok(ENTRY_LOG)), catch="running")
    await drain(run)
    logs = [c[1] for c in ex.calls if c[0] == "n3ds_catch_log"]
    assert [c["since"] for c in logs] == [0, 1]


async def test_an_error_screen_fails_the_step_and_the_finally_runs_h_steps_only():
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_errf_check=ok("error screen: fatal; recovered by reboot")), catch="none")
    await drain(run)
    rec = crash_record(run)
    assert (rec.cls, rec.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED)
    assert run.stop.h_only and run.verdict()[0] == "FAIL"
    assert "n3ds_kill" not in ex.tools  # the finally close is a console step: skipped after the reboot


async def test_the_run_time_catch_state_beats_the_check_time_leg():
    run, ex, _ = make(CRASH, catch="running")  # the plan guessed errf (no catch step), the run found a catch
    await drain(run)
    assert "n3ds_errf_check" not in ex.tools
    assert "check-time guess was errf" in crash_record(run).text


# ---- timed windows -------------------------------------------------------------------------------------------------
async def test_a_window_opens_with_quiet_first_and_closes_with_quiet_zero_last():
    run, ex, _ = make(WINDOW)
    await drain(run)
    quiet = [c for c in ex.calls if c[0] == "n3ds_quiet"]
    assert len(quiet) == 2 and quiet[0][1]["seconds"] > 0 and quiet[1][1] == {"seconds": 0}
    names = ex.tools
    first, last = names.index("n3ds_quiet"), len(names) - 1 - names[::-1].index("n3ds_quiet")
    assert names[first + 1] == "n3ds_press" and names[last + 1] == "n3ds_kill"  # the finally follows the close
    assert Tag.CATCH_OFF_TIMING in run.tags
    w = run.windows[0]
    assert w["label"] == "w" and w["closed"] and w["end"] >= w["start"]


async def test_a_one_step_window_is_quiet_step_quiet():
    run, ex, _ = make(ONE)
    await drain(run)
    tail = ex.tools[ex.tools.index("n3ds_quiet"):]
    assert tail[:3] == ["n3ds_quiet", "n3ds_press", "n3ds_quiet"]


async def test_a_window_under_a_live_catch_is_refused_and_sends_nothing():
    for state, reason in (("running", Reason.CATCH_LIVE), ("stopped", Reason.CATCH_STOPPED)):
        run, ex, _ = make(WINDOW, catch=state)
        await drain(run)
        assert "n3ds_quiet" not in ex.tools and ex.tools.count("n3ds_press") == 1  # only the recipe's own first press
        assert run.stop.rule == 4 and run.stop.reason is reason


async def test_a_failed_window_step_still_sends_the_close_and_the_finally_runs():
    run, ex, _ = make(WINDOW, ex=FakeExec(n3ds_press=nth_press(failed(Reason.PLAY_FAILED, "no"))))
    await drain(run)
    quiet = [c for c in ex.calls if c[0] == "n3ds_quiet"]
    assert [q[1]["seconds"] == 0 for q in quiet] == [False, True]
    assert "n3ds_kill" in ex.tools
    assert run.verdict()[0] == "FAIL"


async def test_an_unknown_window_step_sends_no_close_and_no_finally():
    run, ex, _ = make(WINDOW, ex=FakeExec(n3ds_press=nth_press(runner_unknown())))
    await drain(run)
    assert [c[1]["seconds"] == 0 for c in ex.calls if c[0] == "n3ds_quiet"] == [False]
    assert "n3ds_kill" not in ex.tools and run.stop.rule == 1


def nth_press(second):
    """The recipe's own first press is OK; the window's press (the second) answers ``second``."""
    count = [0]

    def answer():
        count[0] += 1
        return ok("fine") if count[0] == 1 else second

    return answer


def runner_unknown():
    from threeds_mcp.server.results import unknown

    return unknown(Reason.LINK_LOST, "lost")


async def test_a_refused_open_is_rule_4_and_nothing_in_the_window_runs():
    run, ex, _ = make(WINDOW, ex=FakeExec(n3ds_quiet=refused(Reason.BAD_ARGUMENT, "no")))
    await drain(run)
    assert run.stop.rule == 4 and ex.tools.count("n3ds_press") == 1


async def test_a_refused_close_is_retried_once_then_the_run_is_unproven_window_not_closed():
    results = [ok("open"), refused(Reason.BUSY, "x"), refused(Reason.BUSY, "x")]
    run, ex, _ = make(WINDOW, ex=FakeExec(n3ds_quiet=lambda: results.pop(0)))
    await drain(run)
    assert len([t for t in ex.tools if t == "n3ds_quiet"]) == 3 and "n3ds_kill" in ex.tools
    verdict, why = run.verdict()
    assert verdict == "UNPROVEN" and "not closed" in why


async def test_an_unknown_close_latches_with_no_finally():
    results = [ok("open"), runner_unknown()]
    run, ex, _ = make(WINDOW, ex=FakeExec(n3ds_quiet=lambda: results.pop(0)))
    await drain(run)
    assert run.stop.rule == 1 and "n3ds_kill" not in ex.tools


async def test_a_window_longer_than_its_quiet_is_unproven():
    ticks = iter(range(0, 10000, 500))
    run, ex, _ = make(WINDOW, clock=lambda: float(next(ticks)))
    await drain(run)
    assert run.verdict()[0] == "UNPROVEN" and "longer than" in run.verdict()[1]


# ---- CATCH_LEFT and overrides_left ---------------------------------------------------------------------------------
async def end(run, **kw):
    return await run.end(in_flight=0, end_run=lambda v, r: None, **{"pass_refusal": lambda: None, **kw})


async def test_a_live_catch_at_the_end_turns_a_pass_into_unproven_catch_left():
    run, ex, _ = make(MINI + '[[finally]]\ndo = "close"\n', catch="running")
    await drain(run)
    out = await end(run)
    assert out.verdict == "UNPROVEN" and out.reason == "CATCH_LEFT" and any("CATCH_LEFT" in n for n in out.notes)


async def test_ledger_and_arming_leftovers_count_as_catch_left():
    run, ex, _ = make(MINI + '[[finally]]\ndo = "close"\n', left_on=lambda: ["a breakpoint at main"])
    await drain(run)
    assert (await end(run)).verdict == "UNPROVEN"


async def test_catch_left_leaves_a_fail_a_fail():
    run, ex, _ = make(CRASH, ex=FakeExec(n3ds_catch_log=ok(STOP_LOG)), catch="running")
    await drain(run)
    assert (await end(run)).verdict == "FAIL"


async def test_overrides_left_is_reported_and_changes_no_verdict():
    run, ex, _ = make(MINI + '[[finally]]\ndo = "close"\n', overrides_left=lambda: ["a cleared-late override"])
    await drain(run)
    out = await end(run)
    assert out.verdict == "PASS" and any(n.startswith("overrides_left") for n in out.notes)


async def test_nothing_left_is_a_pass():
    run, ex, _ = make(MINI + '[[finally]]\ndo = "close"\n')
    await drain(run)
    assert (await end(run)).verdict == "PASS"


# ---- rule 15 -------------------------------------------------------------------------------------------------------
def starts(live):
    plan = run_plan(CRASH, "mini")
    watch = TaintWatch(generation=lambda: 0, faults=lambda: 0)
    opened: list[int] = []
    try:
        start_run(plan, run_id="r", executor=FakeExec(), taint=watch, in_flight=0, open_run=lambda: opened.append(1), catch_live=lambda: live, **bound(plan))
    except RunnerRefused as exc:
        return exc.reason, opened
    return None, opened


def test_rule_15_refuses_a_live_catch_at_start_and_opens_no_run():
    assert starts("running") == (Reason.CATCH_LIVE, [])
    assert starts("stopped") == (Reason.CATCH_STOPPED, [])
    assert starts("none") == (None, [1])
