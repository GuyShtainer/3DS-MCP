"""K7-2b Part A: the runner's start, next and end, the taint watch, the step loop, the stop rules, LEASE_SHORT, both finally
orders and the run-time kill_if_stopped. Fake parent, fake executor: no gate, no console."""

from __future__ import annotations

import types
from typing import Any

import anyio
import pytest

from tests.recipe_runner_kw import bound
from tests.recipe_rf_support import MINI
from tests.test_recipe_plan import run_plan
from threeds_mcp.recipes import runner as runner_module
from threeds_mcp.recipes.runner import Runner, RunnerRefused, TaintWatch, start_run
from threeds_mcp.server.gate import StepOutcome
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio

FIN_CATCH = '[[step]]\ndo = "catch"\n[[finally]]\ndo = "override_clear"\n[[finally]]\ndo = "catch_end"\n[[finally]]\ndo = "close"\n'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class FakeParent:
    def __init__(self, lease: float = 5000.0, left: float = 5000.0) -> None:
        self.lease, self.left, self.at_boundary = lease, left, True
        self.rechecks: list[float] = []

    async def recheck(self, required: float | None = None) -> Any:
        self.rechecks.append(required)
        return types.SimpleNamespace(lease_s=self.lease)

    def time_left_s(self) -> float:
        return self.left


class FakeExec:
    """Answers each tool by name from ``results`` (default OK); logs every call."""

    def __init__(self, **results: Any) -> None:
        self.results = results
        self.calls: list[tuple[str, dict, Any]] = []

    async def __call__(self, parent: Any, call: Any, tag: Any) -> StepOutcome:
        self.calls.append((call.tool, dict(call.args), tag))
        res = self.results.get(call.tool, ok("fine"))
        if callable(res):
            res = res()
        return StepOutcome(res, f"c{len(self.calls)}", False, False)

    @property
    def tools(self) -> list[str]:
        return [c[0] for c in self.calls]


class Counters:
    def __init__(self) -> None:
        self.generation = 0
        self.faults = 0


def make(text: str = MINI, *, ex: FakeExec | None = None, catch: str = "none", **kw: Any) -> tuple[Runner, FakeExec, Counters]:
    ex = ex or FakeExec()
    count = Counters()
    watch = TaintWatch(generation=lambda: count.generation, faults=lambda: count.faults)
    plan = run_plan(text, "mini")

    async def state() -> str:
        return catch

    run = Runner(plan, run_id="run-1", executor=ex, taint=watch, **bound(plan, **{"catch_state": state, **kw}))
    return run, ex, count


RECIPE = MINI + '[[step]]\ndo = "press"\nbuttons = ["A"]\n[[finally]]\ndo = "close"\n'


# ---- the taint watch -----------------------------------------------------------------------------------------------
def test_foreign_calls_are_console_other_than_next_and_safety_not_exempt():
    watch = TaintWatch(generation=lambda: 0, faults=lambda: 0)
    watch.see("n3ds_recipe_next", Kind.CONSOLE, "a")
    watch.see("n3ds_status", Kind.LOCAL, "b")
    for name in ("n3ds_camera_frame", "n3ds_run_start", "n3ds_run_end", "n3ds_recipe_start", "n3ds_recipe_end"):
        watch.see(name, Kind.SAFETY, "e")
    assert watch.taint() is None
    watch.see("n3ds_press", Kind.CONSOLE, "c1")
    watch.see("n3ds_brand_new_safety", Kind.SAFETY, "c2")  # a future SAFETY tool is foreign by default
    assert [t for t, _ in watch.foreign] == ["n3ds_press", "n3ds_brand_new_safety"]


def test_a_stop_or_neutral_taint_owes_no_finally_and_a_lock_release_does():
    count = Counters()
    watch = TaintWatch(generation=lambda: count.generation, faults=lambda: count.faults)
    count.generation = 1
    assert watch.taint().no_finally is False
    watch.see("n3ds_neutral", Kind.SAFETY, "x")
    assert watch.taint().no_finally is True


def test_an_observer_fault_is_a_taint():
    count = Counters()
    watch = TaintWatch(generation=lambda: 0, faults=lambda: count.faults)
    count.faults = 1
    assert "observer" in watch.taint().text


# ---- start ---------------------------------------------------------------------------------------------------------
def test_start_refuses_busy_on_in_flight_or_a_foreign_call_and_disarms():
    plan = run_plan(RECIPE, "mini")
    removed: list[int] = []
    watch = TaintWatch(generation=lambda: 0, faults=lambda: 0)
    watch.arm(lambda fn: (lambda: removed.append(1)))
    opened: list[int] = []
    with pytest.raises(RunnerRefused) as exc:
        start_run(plan, run_id="r", executor=FakeExec(), taint=watch, in_flight=1, open_run=lambda: opened.append(1), catch_live=lambda: "none")
    assert exc.value.reason is Reason.BUSY and not opened and removed == [1]
    watch = TaintWatch(generation=lambda: 0, faults=lambda: 0)
    watch.see("n3ds_press", Kind.CONSOLE, "c")
    with pytest.raises(RunnerRefused):
        start_run(plan, run_id="r", executor=FakeExec(), taint=watch, in_flight=0, open_run=lambda: opened.append(1), catch_live=lambda: "none")
    assert not opened


def test_start_opens_the_run_and_forgets_the_start_buffer():
    plan = run_plan(RECIPE, "mini")
    watch = TaintWatch(generation=lambda: 0, faults=lambda: 0)
    opened: list[int] = []
    run = start_run(plan, run_id="r", executor=FakeExec(), taint=watch, in_flight=0, open_run=lambda: opened.append(1), catch_live=lambda: "none", **bound(plan))
    assert opened == [1] and isinstance(run, Runner) and watch.taint() is None


# ---- the step loop -------------------------------------------------------------------------------------------------
async def test_next_runs_one_step_per_call_then_the_finally_with_the_last():
    run, ex, _ = make(RECIPE)
    parent = FakeParent()
    seen = []
    while not (out := await run.next(parent)).done:
        seen.append(len(out.records))
        assert out.cls is ResultClass.OK
    assert seen == [1, 1, 1]  # launch, context, press; the last press and the finally ran in the last call
    assert [r.final for r in out.records] == [False, True]
    assert ex.tools[-1] == "n3ds_kill"  # close
    assert run.verdict() == ("PASS", "")
    again = await run.next(parent)
    assert again.cls is ResultClass.REFUSED and "n3ds_recipe_end" in again.text


async def test_each_call_carries_a_step_tag_with_acts_and_the_run_id():
    run, ex, _ = make(RECIPE)
    while not (await run.next(FakeParent())).done:
        pass
    tag = ex.calls[2][2]  # the press
    assert (tag.run_id, tag.step_id, tag.acts, tag.final, tag.retry) == ("run-1", run.plan.main_steps[2].step.id, True, False, False)


async def test_a_closing_run_refuses_next_before_any_child():
    run, ex, _ = make(RECIPE)
    run.state = "closing"
    out = await run.next(FakeParent())
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.BUSY and not ex.calls


# ---- the stop rules ------------------------------------------------------------------------------------------------
async def test_rule_2_a_failed_step_stops_runs_the_finally_and_is_a_fail():
    run, ex, _ = make(RECIPE, ex=FakeExec(n3ds_press=lambda: failed(Reason.PLAY_FAILED, "no")))
    parent = FakeParent()
    while not (out := await run.next(parent)).done:
        pass
    assert run.stop.rule == 2 and run.verdict()[0] == "FAIL"
    assert ex.tools[-1] == "n3ds_kill" and out.cls is ResultClass.FAILED


async def test_rule_4_a_refused_step_stops_runs_the_finally_and_is_unproven():
    run, ex, _ = make(RECIPE, ex=FakeExec(n3ds_press=lambda: refused(Reason.FLAG_OFF, "off")))
    out = None
    while out is None or not out.done:
        out = await run.next(FakeParent())
    assert run.stop.rule == 4 and run.verdict()[0] == "UNPROVEN" and ex.tools[-1] == "n3ds_kill"


async def test_rule_1_an_unknown_step_stops_with_no_finally():
    from threeds_mcp.server.results import Unknown

    run, ex, _ = make(RECIPE, ex=FakeExec(n3ds_press=lambda: ToolResult(ResultClass.UNKNOWN, Reason.LINK_UNSETTLED, "x")))
    out = None
    while out is None or not out.done:
        out = await run.next(FakeParent())
    assert run.stop.rule == 1 and "n3ds_kill" not in ex.tools and run.verdict()[0] == "UNPROVEN"


async def test_rule_1_a_record_that_cannot_be_written_stops_with_no_finally():
    def sink(record: Any) -> None:
        raise OSError("disk")

    run, ex, _ = make(RECIPE, record_sink=sink)
    out = await run.next(FakeParent())
    assert run.stop.rule == 1 and out.done and "n3ds_kill" not in ex.tools


async def test_rule_3_a_continue_observation_failing_goes_on_and_ends_fail():
    text = MINI + '[[step]]\ndo = "processes"\non_fail = "continue"\n[[step]]\ndo = "press"\nbuttons = ["A"]\n[[finally]]\ndo = "close"\n'
    run, ex, _ = make(text, ex=FakeExec(n3ds_processes=lambda: failed(Reason.EXPECT_FAILED, "false")))
    out = None
    while out is None or not out.done:
        out = await run.next(FakeParent())
    assert run.stop is None and "n3ds_press" in ex.tools and run.verdict()[0] == "FAIL"


async def test_rule_5_a_foreign_call_stops_at_the_boundary_and_the_finally_still_runs():
    run, ex, _ = make(RECIPE)
    parent = FakeParent()
    await run.next(parent)
    run.watch.see("n3ds_press", Kind.CONSOLE, "foreign-1")
    out = await run.next(parent)
    assert out.done and run.stop.rule == 5 and run.stop.reason is Reason.RECIPE_TAINTED and "foreign-1" in run.stop.text
    assert ex.tools[-1] == "n3ds_kill" and run.verdict()[0] == "UNPROVEN"


async def test_rule_5_a_neutral_taint_runs_no_finally():
    run, ex, _ = make(RECIPE)
    run.watch.see("n3ds_neutral", Kind.SAFETY, "n1")
    out = await run.next(FakeParent())
    assert out.done and run.stop.rule == 5 and not ex.calls


async def test_rule_5_a_lock_release_taints():
    run, ex, count = make(RECIPE)
    count.generation += 1
    await run.next(FakeParent())
    assert run.stop.rule == 5 and "lock" in run.stop.text


async def test_rule_5_a_changed_manifest_digest_stops():
    run, ex, _ = make(RECIPE, digest_now=lambda: "other")
    await run.next(FakeParent())
    assert run.stop.rule == 5 and run.stop.reason is Reason.RECIPE_MISMATCH


async def test_rule_6_the_run_deadline_stops_at_the_boundary():
    now = [0.0]
    run, ex, _ = make(RECIPE, clock=lambda: now[0], max_run_s=100.0)
    await run.next(FakeParent())
    now[0] = 101.0
    await run.next(FakeParent())
    assert run.stop.rule == 6 and ex.tools[-1] == "n3ds_kill"


async def test_rule_7_a_cancel_marks_the_run_and_sends_no_finally():
    async def cancelled(parent: Any, call: Any, tag: Any) -> StepOutcome:
        raise anyio.get_cancelled_exc_class()()

    run, ex, _ = make(RECIPE, ex=cancelled)
    with anyio.CancelScope() as scope:
        scope.cancel()
        with pytest.raises(BaseException):
            await run.next(FakeParent())
    assert run.stop.rule == 7 and not run.stop.run_finally


async def test_the_time_check_refuses_a_step_that_cannot_fit_with_the_finally():
    run, ex, _ = make(RECIPE)
    out = await run.next(FakeParent(left=1.0))
    assert run.stop.rule == 4 and run.stop.reason is Reason.DEADLINE and not [t for t in ex.tools if t != "n3ds_kill"]


# ---- LEASE_SHORT: the finally alone --------------------------------------------------------------------------------------
async def test_a_short_lease_runs_the_finally_alone_with_a_lease_short_record():
    run, ex, _ = make(RECIPE)
    parent = FakeParent()
    await run.next(parent)
    await run.next(parent)  # launch and context ran; the app state is running now
    reserve = run.plan.finally_budget_s
    out = await run.next(FakeParent(lease=reserve + 3.0))
    assert [r.reason for r in out.records if not r.final] == [Reason.LEASE_SHORT]
    assert run.stop.rule == 4 and run.stop.reason is Reason.LEASE_SHORT
    assert "n3ds_press" not in ex.tools and ex.tools[-1] == "n3ds_kill"
    assert out.cls is ResultClass.FAILED  # the finally close sent state (PLAN 5.3)
    assert parent.rechecks[0] == reserve + 2.0


async def test_lease_short_on_a_fresh_run_is_refused_when_no_finally_step_sent():
    run, ex, _ = make(RECIPE)
    out = await run.next(FakeParent(lease=run.plan.finally_budget_s + 3.0))
    assert out.cls is ResultClass.REFUSED and out.reason is Reason.LEASE_SHORT and not ex.calls  # close skipped: app not known running


# ---- the finally orders ----------------------------------------------------------------------------------------------------
async def drive(text: str, catch: str, **results: Any) -> FakeExec:
    run, ex, _ = make(text, ex=FakeExec(**results), catch=catch)
    run.tracker.state = "running"
    run.tracker.launch_or_input = True
    run._override_sent = True  # the main list's override sent state (PLAN 4.7.1 v4)
    run.cursor = run.plan.segments  # go straight to the finally
    await run.next(FakeParent()) if False else await run._finally(FakeParent(), [])
    return ex


async def test_a_running_catch_runs_override_clear_then_catch_end_then_close_without_kill_if_stopped():
    ex = await drive(MINI + FIN_CATCH, "running")
    assert ex.tools == ["n3ds_probe_override_clear", "n3ds_catch_end", "n3ds_kill"]
    assert "kill_if_stopped" not in ex.calls[1][1] or ex.calls[1][1]["kill_if_stopped"] is False


async def test_a_stopped_catch_runs_catch_end_first_with_kill_if_stopped_and_skips_override_clear():
    ex = await drive(MINI + FIN_CATCH, "stopped")
    assert ex.tools == ["n3ds_catch_end"]  # the kill proved the app gone: the close is skipped too (PLAN 4.7.1 v6)
    assert ex.calls[0][1]["kill_if_stopped"] is True


async def test_an_unknown_finally_step_halts_the_rest_of_the_finally():
    ex = await drive(MINI + FIN_CATCH, "running", n3ds_catch_end=lambda: ToolResult(ResultClass.UNKNOWN, Reason.LINK_UNSETTLED, "x"))
    assert ex.tools == ["n3ds_probe_override_clear", "n3ds_catch_end"]


async def test_a_finally_step_with_no_time_is_skipped_and_pass_is_impossible():
    run, ex, _ = make(RECIPE)
    run.tracker.state = "running"
    run.cursor = run.plan.segments
    await run._finally(FakeParent(left=0.5), [])
    assert not ex.calls and run.verdict()[0] == "UNPROVEN" and "no time" in run.verdict()[1]


async def test_h_only_skips_console_finally_steps():
    run, ex, _ = make(RECIPE)
    run.tracker.state = "running"
    run.stop = runner_module.Stop(4, "x", "UNPROVEN", h_only=True)
    await run._finally(FakeParent(), [])
    assert not ex.calls


# ---- end ----------------------------------------------------------------------------------------------------------------------
async def test_end_refuses_busy_while_a_call_is_in_flight_and_otherwise_ends_with_the_verdict():
    run, ex, _ = make(RECIPE)
    while not (await run.next(FakeParent())).done:
        pass
    ended: list[Any] = []
    with pytest.raises(RunnerRefused):
        await run.end(in_flight=1, end_run=lambda v, r: ended.append(v), pass_refusal=lambda: None)
    out = await run.end(in_flight=0, end_run=lambda v, r: ended.append(v), pass_refusal=lambda: None)
    assert out.verdict == "PASS" and ended == ["PASS"] and run.state == "ended"
    assert (await run.next(FakeParent())).cls is ResultClass.REFUSED


async def test_end_turns_a_pass_the_store_refuses_into_unproven_with_its_reason():
    run, ex, _ = make(RECIPE)
    while not (await run.next(FakeParent())).done:
        pass
    out = await run.end(in_flight=0, end_run=lambda v, r: None, pass_refusal=lambda: "a latch was seen")
    assert (out.verdict, out.reason) == ("UNPROVEN", "a latch was seen")


async def test_end_reads_the_taint_once_more_so_a_late_taint_blocks_pass():
    run, ex, _ = make(RECIPE)
    while not (await run.next(FakeParent())).done:
        pass
    run.watch.see("n3ds_press", Kind.CONSOLE, "late")
    assert (await run.end(in_flight=0, end_run=lambda v, r: None, pass_refusal=lambda: None)).verdict == "UNPROVEN"


async def test_end_before_the_list_finished_is_unproven_and_drops_state_even_if_the_store_raises():
    run, ex, _ = make(RECIPE)
    await run.next(FakeParent())

    def boom(v: Any, r: Any) -> None:
        raise OSError("record")

    with pytest.raises(OSError):
        await run.end(in_flight=0, end_run=boom, pass_refusal=lambda: None)
    assert run.state == "ended"


# ---- B2 and S3: the finally's skip rules (PLAN 4.6.4, 4.7, 4.7.1 v4 to v6) -------------------------------------------------
HELD_FIN = '[[finally]]\ndo = "close"\n[[finally]]\ndo = "pull"\nlogs = "all"\n'


async def test_b2_a_failed_close_leaves_the_app_maybe_running_so_the_finally_pull_is_skipped():
    ex = await drive(MINI + HELD_FIN, "none", n3ds_kill=lambda: failed(Reason.PLAY_FAILED, "x"))
    assert ex.tools == ["n3ds_kill"]  # no n3ds_get: fsmatrix.csv and the logs are never read while the app may run


async def test_b2_the_skip_is_recorded_and_the_run_is_not_a_pass():
    run, ex, _ = make(MINI + HELD_FIN, ex=FakeExec(n3ds_kill=lambda: failed(Reason.PLAY_FAILED, "x")), catch="none")
    run.tracker.state, run.tracker.launch_or_input = "running", True
    run.cursor = run.plan.segments
    new: list[Any] = []
    await run._finally(FakeParent(), new)
    pull = next(r for r in new if r.do == "pull")
    assert "app may be running" in pull.skipped and run.verdict()[0] == "UNPROVEN"


async def test_b2_after_an_ok_close_the_finally_pull_still_reads():
    ex = await drive(MINI + HELD_FIN, "none")
    assert ex.tools[0] == "n3ds_kill" and "n3ds_get" in ex.tools


async def test_s3a_catch_end_is_skipped_when_the_tracker_and_catch_check_both_say_no_catch():
    ex = await drive(MINI + FIN_CATCH, "none")
    assert "n3ds_catch_end" not in ex.tools


async def test_s3a_catch_end_runs_when_the_run_opened_a_catch_though_catch_check_says_none():
    run, ex, _ = make(MINI + FIN_CATCH, catch="none")
    run.tracker.state, run.tracker.launch_or_input, run._override_sent, run._catch_sent = "running", True, True, True
    run.cursor = run.plan.segments
    await run._finally(FakeParent(), [])
    assert "n3ds_catch_end" in ex.tools


async def test_s3a_catch_end_runs_when_only_catch_check_says_a_catch_is_live():
    ex = await drive(MINI + FIN_CATCH, "running")  # drive() does not set the tracker's catch flag
    assert "n3ds_catch_end" in ex.tools


async def test_s3b_override_clear_is_skipped_when_no_override_sent_state():
    run, ex, _ = make(MINI + FIN_CATCH, catch="running")
    run.tracker.state, run.tracker.launch_or_input = "running", True
    run.cursor = run.plan.segments
    await run._finally(FakeParent(), [])
    assert "n3ds_probe_override_clear" not in ex.tools and "n3ds_catch_end" in ex.tools


async def test_s3c_a_failed_kill_leaves_the_app_halted_override_not_cleared_and_unproven():
    run, ex, _ = make(MINI + FIN_CATCH, ex=FakeExec(n3ds_catch_end=lambda: failed(Reason.PLAY_FAILED, "x")), catch="stopped")
    run.tracker.state, run.tracker.launch_or_input, run._override_sent = "running", True, True
    run.cursor = run.plan.segments
    new: list[Any] = []
    await run._finally(FakeParent(), new)
    clear = next(r for r in new if r.do == "override_clear")
    assert clear.skipped == "the app is halted" and "n3ds_probe_override_clear" not in ex.tools
    assert run.verdict()[0] == "UNPROVEN" and "override not cleared" in " ".join(run.unproven)


async def test_s3c_an_ok_kill_keeps_the_killed_text_and_skips_close_as_proven_gone():
    run, ex, _ = make(MINI + FIN_CATCH, catch="stopped")
    run.tracker.state, run.tracker.launch_or_input, run._override_sent = "running", True, True
    run.cursor = run.plan.segments
    new: list[Any] = []
    await run._finally(FakeParent(), new)
    skips = {r.do: r.skipped for r in new if r.skipped}
    assert skips == {"override_clear": "the app was killed; its override died with it", "close": "the kill already proved the app gone"}
    assert run.tracker.state == "not_running"


async def test_s3e_a_finally_step_that_no_longer_validates_after_a_manifest_change_is_skipped():
    run, ex, _ = make(MINI + FIN_CATCH, catch="running", digest_now=lambda: "changed", finally_check=lambda item: "the tool is gone" if item.step.do == "close" else None)
    run.tracker.state, run.tracker.launch_or_input, run._override_sent = "running", True, True
    run.cursor = run.plan.segments
    new: list[Any] = []
    await run._finally(FakeParent(), new)
    assert "n3ds_kill" not in ex.tools and "n3ds_catch_end" in ex.tools
    assert next(r for r in new if r.do == "close").skipped.startswith("manifest changed")


# ---- AT5b.1: a wait_value that was already true before it looked -----------------------------------------------------
@pytest.mark.parametrize("extra, already, want", [
    ("", True, ResultClass.FAILED),
    ("", False, ResultClass.OK),
    ('already_ok = true', True, ResultClass.OK),
    ('op = "changed"', False, ResultClass.OK),
    ("", None, ResultClass.FAILED),
])
async def test_a_wait_value_met_at_the_first_read_is_failed_unless_the_recipe_says_so(extra, already, want):
    text = MINI + f'[[step]]\ndo = "wait_value"\nname = "g_frame"\nvalue = 5\n{extra}\n'
    data = {} if already is None else {"already": already, "polls": 1 if already else 2}
    ex = FakeExec(n3ds_wait_value=ok("met", **data))
    run, _, _ = make(text, ex=ex)
    while not (out := await run.next(FakeParent())).done:
        pass
    got = out.records[-1]
    assert got.cls is want, got.text
    if want is ResultClass.FAILED:
        assert got.reason is Reason.EXPECT_FAILED and ("already there" in got.text or "does not say" in got.text)


# ---- AT5b.2: a hold whose sample failed is FAILED, with or without a check -------------------------------------------
HOLD_TEXT = MINI + ('[[step]]\ndo = "hold"\nsteps = [{ buttons = ["A"], ms = 2000 }]\n'
                    'samples = [{ ms = 500, read = ["g_frame"] }, { ms = 1000, shot = "top" }]\n')


def _hold_rows(**shot):
    read = {"ms": 500, "kind": "read", "during": True, "values": {"g_frame": {"type": "u32", "value": 1}}}
    return [read, {"ms": 1000, "kind": "shot", "during": True, "file": "hold-during.png", **shot}]


@pytest.mark.parametrize("rows, want, words", [
    (_hold_rows(), ResultClass.OK, ""),
    (_hold_rows(error="torn"), ResultClass.FAILED, "1000 ms failed: torn"),
    (_hold_rows(during=False), ResultClass.FAILED, "1000 ms failed"),
    (_hold_rows()[:1], ResultClass.FAILED, "2 sample(s) asked, 1 answered"),
    (_hold_rows(file=""), ResultClass.FAILED, "1000 ms failed: no picture file"),
])
async def test_a_hold_with_a_bad_sample_is_failed(rows, want, words):
    run, _, _ = make(HOLD_TEXT, ex=FakeExec(n3ds_hold=ok("held", samples=rows, timing="guard")))
    while not (out := await run.next(FakeParent())).done:
        pass
    got = out.records[-1]
    assert got.cls is want and words in got.text, got.text
    if want is ResultClass.OK:
        assert got.data["samples"][1]["file"] == "hold-during.png"


async def test_a_hold_whose_check_is_false_is_failed_and_fails_the_run():
    text = HOLD_TEXT + 'check = { symbol = "g_frame", op = "==", value = 99 }\n'
    run, _, _ = make(text, ex=FakeExec(n3ds_hold=ok("held", samples=_hold_rows(), timing="guard")))
    while not (out := await run.next(FakeParent())).done:
        pass
    got = out.records[-1]
    assert got.cls is ResultClass.FAILED and got.reason is Reason.EXPECT_FAILED and got.data["check"]["ok"] is False, got.text
    assert run.verdict()[0] == "FAIL", run.verdict()


async def test_a_hold_whose_sample_times_are_estimated_is_failed():
    run, _, _ = make(HOLD_TEXT, ex=FakeExec(n3ds_hold=ok("held", samples=_hold_rows(), timing="estimated")))
    while not (out := await run.next(FakeParent())).done:
        pass
    got = out.records[-1]
    assert got.cls is ResultClass.FAILED and "estimated" in got.text, got.text


def test_an_override_step_takes_the_lid_keys_and_a_typing_error_fails_at_check_time() -> None:
    """ABI 1.5: ``lid`` parses; ``lids`` is an error when the recipe is read, before anything runs."""
    from threeds_mcp.recipes.schema import RecipeError, parse_recipe

    def recipe(values: str):
        text = MINI + f'[[step]]\ndo = "override"\nvalues = {{ {values} }}\n[[finally]]\ndo = "override_clear"\n'
        return parse_recipe("mini", text.encode())

    step = recipe('lid = "sleep", lid_seconds = 10').steps[-1]
    assert step.params["values"] == {"lid": "sleep", "lid_seconds": 10}
    with pytest.raises(RecipeError, match="unknown override lids"):
        recipe('lids = "sleep"')


def test_an_override_step_names_the_feed_files_and_every_new_key_at_once() -> None:
    """NH-A2C, ruling 2: ``mic_file``, ``camera_file`` and the lid keys parse; a typing error or a relative path fails when the
    recipe is read; the emulator skips the step, names why and makes no call."""
    from threeds_mcp.recipes.backend_emu import skip_unsupported
    from threeds_mcp.recipes.schema import RecipeError, parse_recipe

    head = MINI + '[[step]]\ndo = "override"\nvalues = { '
    tail = ' }\n[[finally]]\ndo = "override_clear"\n'
    every = 'mic_file = "/s/tone.wav", camera_file = "/s/card.png", lid = "closed", lid_seconds = 5, headset = "in"'
    step = parse_recipe("mini", (head + every + tail).encode()).steps[-1]
    assert step.params["values"] == {"mic_file": "/s/tone.wav", "camera_file": "/s/card.png", "lid": "closed", "lid_seconds": 5, "headset": "in"}
    for values, match in (
        ('camera_fil = "/s/card.png"', "unknown override camera_fil"),
        ('camera_file = "card.png"', "camera_file must be an absolute path to a picture file"),
        ("mic_file = 3", "mic_file must be a sound file"),
        ("", "."),
    ):
        with pytest.raises(RecipeError, match=match):
            parse_recipe("mini", (head + values + tail).encode())
    plan = run_plan(head + 'camera_file = "/s/card.png"' + tail, "mini")
    marked, skipped = skip_unsupported(plan)
    item = next(s for s in marked.steps if s.step.do == "override")
    assert item.step.id in skipped and item.calls == () and item.skipped == "not on the emulator"
