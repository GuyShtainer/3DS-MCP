"""K7-2b Part B: the ask_human step table (A1, A2, D1 to D8), the link-back try table, the check evaluation and the
tracker's ``process_listed``. Fake parent, fake executor, fake clock: no gate, no console, no guard."""

from __future__ import annotations

from typing import Any

import pytest

from tests.recipe_runner_kw import bound
from tests.recipe_rf_support import MINI
from tests.test_recipe_plan import run_plan
from tests.test_recipe_runner import FakeExec, FakeParent
from threeds_mcp.recipes.runner import Runner, TaintWatch
from threeds_mcp.server.results import Reason, ResultClass, failed, ok, refused, unknown

pytestmark = pytest.mark.anyio

ASK = '[[step]]\ndo = "ask_human"\nsay = "Press HOME once"\n'
DROPS = ASK + "drops_link = true\n"
CATCH = '[[step]]\ndo = "catch"\n'
FIN = '[[finally]]\ndo = "catch_end"\n[[finally]]\ndo = "close"\n'
PRESS = '[[step]]\ndo = "press"\nbuttons = ["A"]\n'
FIN_CLOSE = '[[finally]]\ndo = "close"\n'


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class AskParent(FakeParent):
    def __init__(self) -> None:
        super().__init__()
        self.absorbed: list[tuple[ResultClass, Reason, bool]] = []

    def absorb_class(self, cls: ResultClass, reason: Reason, *, acts: bool) -> None:
        self.absorbed.append((cls, reason, acts))


class Tries:
    """Preflight answers in order: the first is the boot read, the rest are the tries; the last answer repeats."""

    def __init__(self, *answers: Any) -> None:
        self.answers, self.n = list(answers), 0

    def __call__(self) -> Any:
        res = self.answers[min(self.n, len(self.answers) - 1)]
        self.n += 1
        return res


def boot(n: int | None = 7) -> Any:
    return ok("preflight", **({} if n is None else {"boot_count": n}))


class Rig:
    def __init__(self, text: str, *, yes: bool = True, catch: str = "none", ex: FakeExec | None = None) -> None:
        self.now = 0.0
        self.asked: list[tuple[str, float]] = []
        self.sleeps: list[float] = []
        self.ex = ex or FakeExec()
        self.parent = AskParent()
        self.count = 0
        self.yes, self.catch = yes, catch

        async def ask(question: str, timeout: float) -> tuple[bool, str]:
            self.asked.append((question, timeout))
            return (self.yes, "" if self.yes else "no")

        async def sleep(s: float) -> None:
            self.sleeps.append(s)
            self.now += s

        async def state() -> str:
            return self.catch

        plan = run_plan(MINI + text, "mini")
        self.run = Runner(plan, run_id="r", executor=self.ex, taint=TaintWatch(generation=lambda: 0, faults=lambda: 0),
                          ask=ask, sleep=sleep, clock=lambda: self.now, console_id="c1", **bound(plan, catch_state=state))

    async def drive(self) -> Any:
        while not (out := await self.run.next(self.parent)).done:
            pass
        return out

    def rec(self, do: str = "ask_human") -> Any:
        return next(r for r in self.run.records if r.do == do and not r.final)

    @property
    def retries(self) -> list[Any]:
        return [c for c in self.ex.calls if c[0] == "n3ds_preflight" and c[2].retry]


# ---- the step table: no drops_link ------------------------------------------------------------------------------
async def test_a1_yes_is_ok_the_question_names_the_console_and_carries_the_timeout():
    rig = Rig(ASK + FIN_CLOSE)
    await rig.drive()
    assert rig.rec().cls is ResultClass.OK and rig.run.verdict()[0] == "PASS"
    assert rig.asked == [("[c1] Press HOME once", 120.0)] and not rig.retries
    assert rig.parent.absorbed == [(ResultClass.OK, Reason.INTERNAL, True)]


async def test_a2_no_is_refused_human_no_stops_runs_the_finally_and_is_unproven():
    rig = Rig(ASK + FIN_CLOSE, yes=False)
    out = await rig.drive()
    r = rig.rec()
    assert (r.cls, r.reason) == (ResultClass.REFUSED, Reason.HUMAN_NO) and not r.sent_state
    assert rig.run.stop.rule == 4 and rig.run.verdict()[0] == "UNPROVEN" and out.records[-1].final and "n3ds_kill" in rig.ex.tools


async def test_a2_a_guard_that_raises_is_a_no():
    rig = Rig(ASK + FIN_CLOSE)

    async def boom(question: str, timeout: float) -> tuple[bool, str]:
        raise OSError("guard gone")

    rig.run._ask = boom
    await rig.drive()
    assert rig.rec().reason is Reason.HUMAN_NO and rig.run.verdict()[0] == "UNPROVEN"


async def test_every_ask_outcome_sets_the_tracker_to_unknown():
    for yes in (True, False):
        rig = Rig(ASK + PRESS + FIN_CLOSE, yes=yes)
        seen: list[str] = []
        real = rig.run.tracker.after

        def spy(do: str, *a: Any, _real: Any = real, _rig: Any = rig, **k: Any) -> None:
            if do == "ask_human":
                _rig.run.tracker.state = "running"  # as if the app were known to run
            _real(do, *a, **k)
            if do == "ask_human":
                seen.append(_rig.run.tracker.state)

        rig.run.tracker.after = spy
        await rig.drive()
        assert seen == ["unknown"]


# ---- the step table: drops_link ---------------------------------------------------------------------------------
async def test_d1_a_stopped_catch_is_refused_catch_stopped_nothing_asked_and_the_finally_kills_it():
    rig = Rig(CATCH + DROPS + FIN, catch="stopped")
    await rig.drive()
    r = rig.rec()
    assert (r.cls, r.reason) == (ResultClass.REFUSED, Reason.CATCH_STOPPED) and not rig.asked
    assert "n3ds_preflight" not in rig.ex.tools and rig.ex.calls[-1][1].get("kill_if_stopped") is True
    assert rig.run.verdict()[0] == "UNPROVEN"


async def test_d2_a_failed_pre_question_catch_end_is_its_class_and_nothing_is_asked():
    rig = Rig(CATCH + DROPS + FIN, catch="running", ex=FakeExec(n3ds_catch_end=lambda: failed(Reason.PLAY_FAILED, "x")))
    await rig.drive()
    assert (rig.rec().cls, rig.rec().reason) == (ResultClass.FAILED, Reason.PLAY_FAILED) and not rig.asked and rig.run.verdict()[0] == "UNPROVEN"  # never FAIL on an ask_human FAILED


async def test_d2_a_refused_boot_read_after_an_ok_catch_end_is_failed_but_stays_refused_without_one():
    pre = Rig(CATCH + DROPS + FIN, catch="running", ex=FakeExec(n3ds_preflight=lambda: refused(Reason.NO_GO, "no")))
    await pre.drive()
    assert (pre.rec().cls, pre.rec().reason) == (ResultClass.FAILED, Reason.NO_GO) and not pre.asked
    bare = Rig(DROPS + FIN_CLOSE, ex=FakeExec(n3ds_preflight=lambda: refused(Reason.NO_GO, "no")))
    await bare.drive()
    assert (bare.rec().cls, bare.rec().reason) == (ResultClass.REFUSED, Reason.NO_GO)


async def test_d2_an_ok_boot_read_without_boot_count_is_refused_internal():
    rig = Rig(DROPS + FIN_CLOSE, ex=FakeExec(n3ds_preflight=lambda: boot(None)))
    await rig.drive()
    assert (rig.rec().cls, rig.rec().reason) == (ResultClass.REFUSED, Reason.INTERNAL) and "no boot count" in rig.rec().text and not rig.asked


async def test_d3_only_try_again_results_until_the_window_closes_is_failed_link_lost_and_the_finally_is_h_only():
    rig = Rig(DROPS + FIN_CLOSE, ex=FakeExec(n3ds_preflight=Tries(boot(), refused(Reason.LINK_UNREACHABLE, "a"), refused(Reason.NO_GO, "b"), failed(Reason.LINK_LOST, "c"))))
    await rig.drive()
    r = rig.rec()
    assert (r.cls, r.reason) == (ResultClass.FAILED, Reason.LINK_LOST) and r.data["h_only"] is True
    assert set(rig.sleeps) == {5.0} and len(rig.retries) == 24  # 120 s of tries, 5 s apart
    assert rig.run.stop.h_only and rig.run.verdict()[0] == "UNPROVEN"  # never FAIL on an ask_human FAILED
    assert "n3ds_kill" not in rig.ex.tools and rig.run.records[-1].skipped.startswith("skipped (the link")


@pytest.mark.parametrize(
    "last",
    [failed(Reason.LINK_ERROR, "e"), unknown(Reason.INTERNAL, "u"), boot(None), refused(Reason.LEASE_SHORT, "l"), failed(Reason.PLAY_FAILED, "p")],
)
async def test_d4_any_other_try_is_unknown_link_unsettled_absorbed_with_no_finally(last):
    rig = Rig(DROPS + FIN_CLOSE, ex=FakeExec(n3ds_preflight=Tries(boot(), refused(Reason.LINK_UNREACHABLE, "a"), last)))
    await rig.drive()
    r = rig.rec()
    assert (r.cls, r.reason) == (ResultClass.UNKNOWN, Reason.LINK_UNSETTLED)
    assert rig.parent.absorbed == [(ResultClass.UNKNOWN, Reason.LINK_UNSETTLED, True)]
    assert rig.run.stop.rule == 1 and not rig.run.stop.run_finally and "n3ds_kill" not in rig.ex.tools and rig.run.verdict()[0] == "UNPROVEN"
    assert len(rig.retries) == 2  # the tries end at once


async def test_d5_a_new_boot_count_is_failed_link_dropped_with_the_h_only_finally():
    rig = Rig(DROPS + FIN_CLOSE, ex=FakeExec(n3ds_preflight=Tries(boot(7), boot(8))))
    await rig.drive()
    r = rig.rec()
    assert (r.cls, r.reason) == (ResultClass.FAILED, Reason.LINK_DROPPED) and r.data["h_only"] is True
    assert rig.run.stop.h_only and rig.run.verdict()[0] == "UNPROVEN" and "n3ds_kill" not in rig.ex.tools


async def test_d6_link_back_with_the_same_boot_count_and_a_yes_is_ok_after_try_again_results():
    rig = Rig(CATCH + DROPS + FIN, catch="running", ex=FakeExec(n3ds_preflight=Tries(boot(7), failed(Reason.LINK_LOST, "a"), refused(Reason.NO_GO, "b"), boot(7))))
    await rig.drive()
    r = rig.rec()
    assert r.cls is ResultClass.OK and r.sent_state  # the pre-question catch_end sent state
    assert rig.ex.tools.count("n3ds_catch_end") == 2 and len(rig.retries) == 3 and rig.sleeps == [5.0, 5.0]  # one in the step, one in the finally
    assert all(c[2].retry for c in rig.retries) and not [c for c in rig.ex.calls if c[0] == "n3ds_preflight" and not c[2].retry and c[2].call > 1]
    assert rig.run.verdict()[0] == "PASS"


async def test_d7_a_no_with_nothing_sent_before_the_question_is_refused_human_no():
    rig = Rig(DROPS + FIN_CLOSE, yes=False, ex=FakeExec(n3ds_preflight=Tries(boot(7), boot(7))))
    await rig.drive()
    r = rig.rec()
    assert (r.cls, r.reason) == (ResultClass.REFUSED, Reason.HUMAN_NO) and not r.sent_state
    assert rig.run.stop.rule == 4 and not rig.run.stop.h_only and "n3ds_kill" in rig.ex.tools and rig.run.verdict()[0] == "UNPROVEN"


async def test_d8_a_no_after_a_catch_end_that_sent_state_is_failed_human_no_and_unproven():
    rig = Rig(CATCH + DROPS + FIN, yes=False, catch="running", ex=FakeExec(n3ds_preflight=Tries(boot(7), boot(7))))
    await rig.drive()
    r = rig.rec()
    assert (r.cls, r.reason) == (ResultClass.FAILED, Reason.HUMAN_NO) and r.sent_state
    assert rig.parent.absorbed[-1][:2] == (ResultClass.FAILED, Reason.HUMAN_NO)
    assert rig.run.verdict()[0] == "UNPROVEN" and not rig.run.stop.h_only and rig.run.finally_done


async def test_the_tries_are_tagged_retry_and_the_boot_read_is_not():
    rig = Rig(DROPS + FIN_CLOSE, ex=FakeExec(n3ds_preflight=Tries(boot(7), refused(Reason.NO_GO, "b"), boot(7))))
    await rig.drive()
    flags = [c[2].retry for c in rig.ex.calls if c[0] == "n3ds_preflight"]
    assert flags == [False, True, True]


# ---- the checks and process_listed ----------------------------------------------------------------------------------
MEM = '[[step]]\ndo = "expect_memory"\nsymbol = "g_frame"\ncheck = { op = ">", value = 3 }\n'
ADV = '[[step]]\ndo = "expect_memory"\nsymbol = "g_frame"\ncheck = { op = "advances", gap_ms = 500 }\n'


def peek(v: int) -> Any:
    return ok("peek", values={"g_frame": {"value": v}})


async def test_a_true_memory_check_is_ok_and_a_false_one_is_failed_expect_failed_with_the_verdict_fail():
    good = Rig(MEM + FIN_CLOSE, ex=FakeExec(n3ds_peek=lambda: peek(9)))
    await good.drive()
    assert good.rec("expect_memory").cls is ResultClass.OK and good.run.verdict()[0] == "PASS"
    bad = Rig(MEM + FIN_CLOSE, ex=FakeExec(n3ds_peek=lambda: peek(2)))
    await bad.drive()
    r = bad.rec("expect_memory")
    assert (r.cls, r.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and r.data["check"]["ok"] is False and bad.run.verdict()[0] == "FAIL"


async def test_advances_compares_the_two_peeks():
    seq = iter([peek(1), peek(5)])
    up = Rig(ADV + FIN_CLOSE, ex=FakeExec(n3ds_peek=lambda: next(seq)))
    await up.drive()
    assert up.rec("expect_memory").cls is ResultClass.OK
    flat = Rig(ADV + FIN_CLOSE, ex=FakeExec(n3ds_peek=lambda: peek(5)))
    await flat.drive()
    assert flat.rec("expect_memory").reason is Reason.EXPECT_FAILED


async def test_a_result_the_check_cannot_read_is_failed_never_a_pass():
    rig = Rig(MEM + FIN_CLOSE, ex=FakeExec(n3ds_peek=lambda: ok("peek", values={})))
    await rig.drive()
    assert (rig.rec("expect_memory").cls, rig.rec("expect_memory").reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED)


VAR = ('[[step]]\ndo = "catch"\n[[step]]\ndo = "var"\nname = "g_frame"\ncheck = { op = ">", value = 0 }\n'
       '[[finally]]\ndo = "catch_end"\n[[finally]]\ndo = "close"\n')


def var_read(value: Any) -> Any:
    return lambda: ok("g_frame = x", size=4, how="read by interrupt", **({} if value is None else {"value": value}))


async def test_a_var_check_is_evaluated_true_passes_false_fails():
    good = Rig(VAR, catch="running", ex=FakeExec(n3ds_var=var_read(5)))
    await good.drive()
    assert good.rec("var").cls is ResultClass.OK and good.rec("var").data["check"]["ok"] is True and good.run.verdict()[0] == "PASS"
    bad = Rig(VAR, catch="running", ex=FakeExec(n3ds_var=var_read(0)))
    await bad.drive()
    r = bad.rec("var")
    assert (r.cls, r.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED) and r.data["check"]["ok"] is False and bad.run.verdict()[0] == "FAIL"


async def test_a_var_with_no_value_is_failed_never_a_pass():
    for value in (None, "12", True):
        rig = Rig(VAR, catch="running", ex=FakeExec(n3ds_var=var_read(value)))
        await rig.drive()
        r = rig.rec("var")
        assert (r.cls, r.reason) == (ResultClass.FAILED, Reason.EXPECT_FAILED), value
        assert rig.run.verdict()[0] == "FAIL"


async def test_a_probe_check_reads_the_dotted_field():
    text = '[[step]]\ndo = "expect_probe"\nwhat = "counters"\ncheck = { field = "a.b", op = "==", value = 2 }\n'
    rig = Rig(text + FIN_CLOSE, ex=FakeExec(n3ds_probe_counters=lambda: ok("c", a={"b": 2})))
    await rig.drive()
    assert rig.rec("expect_probe").cls is ResultClass.OK
    rig = Rig(text + FIN_CLOSE, ex=FakeExec(n3ds_probe_counters=lambda: ok("c", a={"b": 3})))
    await rig.drive()
    assert rig.rec("expect_probe").reason is Reason.EXPECT_FAILED


async def test_processes_feeds_the_tracker_from_the_manifest_name():
    for names, want in ((["testapp"], "running"), (["other"], "not_running")):
        rig = Rig('[[step]]\ndo = "processes"\n' + PRESS + FIN_CLOSE, ex=FakeExec(n3ds_processes=lambda n=names: ok("p", processes=[{"pid": 1, "name": x} for x in n])))
        rig.run.process_name = "testapp"
        await rig.run.next(rig.parent)  # launch
        await rig.run.next(rig.parent)  # context
        await rig.run.next(rig.parent)  # press
        rig.run.tracker.state = "unknown"
        await rig.run.next(rig.parent)  # processes
        assert rig.run.tracker.state == want


async def test_n2_processes_matches_the_menu_name_against_the_listed_name():
    """K16-FIXN2: a manifest name with a trailing blank or other case ("3DS-MCP kit") equals the listed `3DS-MCP`."""
    rig = Rig('[[step]]\ndo = "processes"\n' + PRESS + FIN_CLOSE, ex=FakeExec(n3ds_processes=lambda: ok("p", processes=[{"pid": 1, "name": "3DS-MCP"}])))
    rig.run.process_name = "3DS-MCP kit"
    for _ in range(3):
        await rig.run.next(rig.parent)  # launch, context, press
    rig.run.tracker.state = "unknown"
    await rig.run.next(rig.parent)  # processes
    assert rig.run.tracker.state == "running"
