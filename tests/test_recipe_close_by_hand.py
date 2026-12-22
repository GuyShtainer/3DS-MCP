"""LF-CLOSE FIX1 A and C: a recipe `close` that is refused `close_from_home` asks the person once (the shared sentence), looks at the
process list again, and goes on or says the app may still run. Fake parent and executor: no gate, no console."""

from __future__ import annotations

from typing import Any

import pytest

from tests.recipe_runner_kw import bound
from tests.recipe_rf_support import MINI
from tests.test_recipe_plan import run_plan
from tests.test_recipe_runner import FakeExec, FakeParent
from threeds_mcp.recipes.runner import Runner, TaintWatch
from threeds_mcp.server.results import APP_MAY_STILL_RUN_TEXT, CLOSE_FROM_HOME_TEXT, Reason, ResultClass, ok, refused

pytestmark = pytest.mark.anyio

PRESS = '[[step]]\ndo = "press"\nbuttons = ["A"]\n'
MAIN_CLOSE = PRESS + '[[step]]\ndo = "close"\n[[step]]\ndo = "press"\nbuttons = ["B"]\n[[finally]]\ndo = "close"\n'
FIN_CLOSE = PRESS + '[[finally]]\ndo = "close"\n'
FIN_CATCH = '[[step]]\ndo = "catch"\n[[finally]]\ndo = "catch_end"\n[[finally]]\ndo = "close"\n'
REFUSE = refused(Reason.CLOSE_FROM_HOME, CLOSE_FROM_HOME_TEXT)
STOPS = "catch: stopped\n1 stop: {kind}: signal 5"


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Kills:
    """n3ds_kill answers in order, the last answer repeats."""

    def __init__(self, *answers: Any) -> None:
        self.answers, self.n = list(answers), 0

    def __call__(self) -> Any:
        res = self.answers[min(self.n, len(self.answers) - 1)]
        self.n += 1
        return res


class Rig:
    def __init__(self, text: str, *, yes: bool = True, guard: bool = True, catch: str = "none", left: float = 5000.0, **results: Any) -> None:
        self.asked: list[tuple[str, float]] = []
        self.ex = FakeExec(**results)
        self.parent = FakeParent(left=left)
        self.absorbed: list[tuple[Any, ...]] = []
        self.parent.absorb_class = lambda cls, reason, *, acts: self.absorbed.append((cls, reason, acts))  # type: ignore[attr-defined]

        async def ask(question: str, timeout: float) -> tuple[bool, str]:
            self.asked.append((question, timeout))
            return (yes, "" if yes else "no")

        async def no_guard(question: str, timeout: float) -> tuple[bool, str]:
            return False, "no guard question is wired"

        async def state() -> str:  # the fake catch is over once a plain catch_end went out
            ended = any(c[0] == "n3ds_catch_end" and not c[1].get("kill_if_stopped") for c in self.ex.calls)
            return "none" if ended else self.catch

        self.catch = catch
        plan = run_plan(MINI + text, "mini")
        extra: dict[str, Any] = {"ask": ask} if guard else {"ask": no_guard}
        self.run = Runner(plan, run_id="r", executor=self.ex, taint=TaintWatch(generation=lambda: 0, faults=lambda: 0),
                          console_id="c1", **extra, **bound(plan, catch_state=state))

    async def drive(self) -> Any:
        while not (out := await self.run.next(self.parent)).done:
            pass
        return out


async def test_a_yes_and_a_gone_app_is_ok_and_the_next_steps_run():
    rig = Rig(MAIN_CLOSE, n3ds_kill=Kills(REFUSE, ok("not running"), ok("not running")))
    await rig.drive()
    assert rig.run.verdict() == ("PASS", "")
    assert rig.ex.tools.count("n3ds_kill") == 3 and rig.ex.tools.count("n3ds_press") == 3  # refused, again after the yes, the finally close (the press after it left the state unknown)
    assert len(rig.asked) == 1 and CLOSE_FROM_HOME_TEXT in rig.asked[0][0] and rig.asked[0][0].startswith("[c1]")


async def test_a_no_leaves_the_run_unproven_and_names_the_hand_steps():
    rig = Rig(MAIN_CLOSE, yes=False, n3ds_kill=Kills(REFUSE))
    out = await rig.drive()
    verdict, why = rig.run.verdict()
    assert verdict == "UNPROVEN" and APP_MAY_STILL_RUN_TEXT in why
    assert rig.ex.tools.count("n3ds_kill") == 2 and rig.ex.tools.count("n3ds_press") == 2  # the main close, the finally close; no second send after a no, no step after the stop


async def test_no_guard_is_a_no_and_unproven():
    rig = Rig(FIN_CLOSE, guard=False, n3ds_kill=Kills(REFUSE))
    await rig.drive()
    assert rig.run.verdict()[0] == "UNPROVEN" and APP_MAY_STILL_RUN_TEXT in rig.run.unproven[0]


async def test_still_listed_after_the_yes_stays_unproven_with_the_hand_steps():
    rig = Rig(MAIN_CLOSE, n3ds_kill=Kills(REFUSE))
    await rig.drive()
    verdict, why = rig.run.verdict()
    assert verdict == "UNPROVEN" and "still listed after the yes" in why and APP_MAY_STILL_RUN_TEXT in why
    assert len(rig.asked) == 1


async def test_the_person_is_asked_once_per_run_even_with_two_closes():
    rig = Rig(MAIN_CLOSE, n3ds_kill=Kills(REFUSE, ok("gone"), REFUSE))  # the main close passes after the yes; the finally close is refused again
    await rig.drive()
    assert len(rig.asked) == 1
    assert rig.run.verdict()[0] == "UNPROVEN" and "already asked once" in rig.run.unproven[0]


async def test_a_finally_close_asks_when_it_fits_and_goes_on_when_the_yes_comes():
    rig = Rig(FIN_CLOSE, n3ds_kill=Kills(REFUSE, ok("gone")))
    await rig.drive()
    assert rig.run.verdict() == ("PASS", "") and len(rig.asked) == 1


async def test_a_finally_close_with_no_time_for_the_question_only_gives_the_text():
    rig = Rig(FIN_CLOSE, n3ds_kill=Kills(REFUSE))
    rig.parent.left = 100.0  # enough for the close call, not for the 120 s question
    rig.run.tracker.state, rig.run.tracker.launch_or_input = "running", True
    await rig.run._finally(rig.parent, [])
    assert not rig.asked and "no time left to ask" in rig.run.unproven[0] and APP_MAY_STILL_RUN_TEXT in rig.run.unproven[0]


async def test_a_close_with_a_live_catch_ends_the_catch_first_then_asks():
    rig = Rig(PRESS + '[[step]]\ndo = "catch"\n[[step]]\ndo = "close"\n[[finally]]\ndo = "close"\n', catch="running", n3ds_kill=Kills(REFUSE, REFUSE, ok("gone")))
    await rig.drive()
    tools = rig.ex.tools
    assert tools[tools.index("n3ds_catch_end") + 1] == "n3ds_kill" and len(rig.asked) == 1
    assert rig.ex.calls[tools.index("n3ds_catch_end")][1] == {"kill_if_stopped": False}


async def test_a_stopped_catch_in_the_finally_is_let_run_on_before_the_close_asks():
    rig = Rig(FIN_CATCH, catch="stopped", n3ds_catch_end=Kills(refused(Reason.CLOSE_FROM_HOME, "the caught app is stopped"), ok("ended")),
              n3ds_catch_log=ok(STOPS.format(kind="svcbreak")), n3ds_kill=Kills(REFUSE, ok("gone")))
    rig.run.tracker.state = "running"
    rig.run.tracker.launch_or_input = True
    rig.run.cursor = rig.run.plan.segments
    await rig.run._finally(rig.parent, [])
    assert rig.ex.tools[:4] == ["n3ds_catch_end", "n3ds_catch_log", "n3ds_continue", "n3ds_catch_end"]
    assert rig.ex.calls[0][1]["kill_if_stopped"] is True and rig.ex.calls[3][1]["kill_if_stopped"] is False
    assert rig.ex.tools[4:] == ["n3ds_kill", "n3ds_kill"] and len(rig.asked) == 1 and not rig.run.unproven


async def test_a_stopped_breakpoint_is_stepped_over_and_a_fault_is_not_continued():
    rig = Rig(FIN_CATCH, catch="stopped", n3ds_catch_end=refused(Reason.CLOSE_FROM_HOME, "stopped"),
              n3ds_catch_log=ok(STOPS.format(kind="breakpoint")), n3ds_kill=Kills(REFUSE))
    rig.run.tracker.state, rig.run.tracker.launch_or_input = "running", True
    await rig.run._finally(rig.parent, [])
    assert "n3ds_step_over_break" in rig.ex.tools
    rig = Rig(FIN_CATCH, catch="stopped", n3ds_catch_end=refused(Reason.CLOSE_FROM_HOME, "stopped"),
              n3ds_catch_log=ok(STOPS.format(kind="fault")), n3ds_kill=Kills(REFUSE))
    rig.run.tracker.state, rig.run.tracker.launch_or_input = "running", True
    await rig.run._finally(rig.parent, [])
    assert "n3ds_continue" not in rig.ex.tools and "n3ds_step_over_break" not in rig.ex.tools
    assert any("fault" in u and "power button" in u for u in rig.run.unproven)


# ---- the planner: a main close is priced with its question, a finally close is not; every shipped recipe with a close still plans ----
from tests.test_recipe_real_specs import real  # noqa: E402,F401  (a fixture)
from tests.test_testapp_recipes import GROUP, NAMES, _plan  # noqa: E402
from threeds_mcp.server.deadlines import ASK_HUMAN_REPLY_MARGIN_S, CLOSE_ASK_TIMEOUT_S, RECIPE_FINALLY_MAX_S  # noqa: E402


@pytest.mark.parametrize("name", NAMES)
def test_every_shipped_testapp_recipe_with_a_close_still_plans(name, real, tmp_path):
    result = _plan(name, real, tmp_path)
    closes = [p for p in result.main_steps + result.final_steps if p.step.do == "close"]
    for item in closes:
        plain = sum(c.budget_s for c in item.calls)
        want = plain if item.step.final else 2 * plain + CLOSE_ASK_TIMEOUT_S + ASK_HUMAN_REPLY_MARGIN_S
        assert item.budget_s == pytest.approx(want)
    assert result.finally_budget_s <= RECIPE_FINALLY_MAX_S
