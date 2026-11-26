"""K7-2b review fix round 2: S1 (end reads the taint and in_flight after its awaits), S2 (a reader that raises still ends the run),
S4 (every results.json tag), S6 (the callables are required), N1 to N4."""

from __future__ import annotations

import inspect
from pathlib import Path
from typing import Any

import pytest

from tests.recipe_rf_support import MINI
from tests.test_recipe_runner import FakeExec, FakeParent, make
from tests.test_recipe_runner_ask import CATCH, DROPS, FIN, FIN_CLOSE, Rig
from tests.test_recipe_runner_results import PRESS, drain
from threeds_mcp.recipes import runner as runner_module
from threeds_mcp.recipes.runner import RunnerRefused, start_run
from threeds_mcp.run import RunRefused
from threeds_mcp.run.results import read_results
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.results import Reason, ResultClass, failed, ok
from threeds_mcp.server.spec import Kind

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def raiser(*_a: Any) -> Any:
    raise RuntimeError("reader broke")


ARMED = [False]


async def araiser() -> Any:
    if ARMED[0]:
        raise RuntimeError("catch state broke")  # only the end's read breaks; the run itself drains first
    return "none"


async def end(run: Any, ends: list[Any] | None = None, **kw: Any) -> Any:
    ends = ends if ends is not None else []
    kw.setdefault("pass_refusal", lambda: None)
    return await run.end(in_flight=kw.pop("in_flight", 0), end_run=lambda v, n: ends.append((v, n)), **kw)


# ---- S1 -------------------------------------------------------------------------------------------------------------
async def test_s1_a_foreign_call_that_lands_during_the_readers_await_blocks_the_pass() -> None:
    holder: dict[str, Any] = {}

    async def state() -> str:
        if holder.get("armed"):
            holder["run"].watch.see("n3ds_press", Kind.CONSOLE, "late")  # lands while end awaits catch_state
        return "none"

    run, _, _ = make(PRESS, catch_state=state)
    holder["run"] = run
    await drain(run)
    holder["armed"] = True
    ends: list[Any] = []
    out = await end(run, ends)
    assert out.verdict == "UNPROVEN" and "foreign" in out.reason and ends[0][0] == "UNPROVEN"


async def test_s1_a_call_that_enters_during_the_readers_await_refuses_busy_and_the_run_stays_open() -> None:
    flying = [0]

    armed = [False]

    async def state() -> str:
        if armed[0]:
            flying[0] = 1  # a call entered the gate while end awaited
        return "none"

    run, _, _ = make(PRESS, catch_state=state)
    await drain(run)
    armed[0] = True
    ends: list[Any] = []
    with pytest.raises(RunnerRefused) as exc:
        await end(run, ends, in_flight=lambda: flying[0])
    assert exc.value.reason is Reason.BUSY and ends == [] and run.state == "open"
    flying[0], armed[0] = 0, False  # the second end, with nothing in flight
    assert (await end(run, ends, in_flight=lambda: flying[0])).verdict == "PASS" and len(ends) == 1


async def _none() -> str:
    return "none"


# ---- S2 -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw, named", [
    ({"catch_state": araiser}, "what is left on"),
    ({"left_on": raiser}, "what is left on"),
    ({"overrides_left": raiser}, "overrides_left"),
    ({"ledger_tags": raiser}, "the effects ledger's tags"),
])
async def test_s2_a_reader_that_raises_still_reaches_end_run_unproven_naming_it(kw: dict[str, Any], named: str) -> None:
    run, _, _ = make(PRESS, **kw)
    await drain(run)
    ARMED[0] = True
    ends: list[Any] = []
    try:
        out = await end(run, ends)
    finally:
        ARMED[0] = False
    assert out.verdict == "UNPROVEN" and f"{named} not read" in out.reason and ends[0][0] == "UNPROVEN" and run.state == "ended"


async def test_s2_a_pass_refusal_that_raises_is_unproven_not_a_pass() -> None:
    run, _, _ = make(PRESS)
    await drain(run)
    ends: list[Any] = []
    out = await end(run, ends, pass_refusal=raiser)
    assert out.verdict == "UNPROVEN" and ends[0][0] == "UNPROVEN"


async def test_s2_a_fail_stays_a_fail_when_a_reader_raises() -> None:
    run, _, _ = make(PRESS, ex=FakeExec(n3ds_press=failed(Reason.EXPECT_FAILED, "no")), left_on=raiser)
    await drain(run)
    ends: list[Any] = []
    assert (await end(run, ends)).verdict == "FAIL" and ends[0][0] == "FAIL"


async def test_s2_end_run_refusing_a_pass_falls_back_to_unproven_and_rewrites_the_files(tmp_path: Path) -> None:
    run, _, _ = make(PRESS, folder=tmp_path)
    await drain(run)
    calls: list[tuple[str, str]] = []

    def end_run(verdict: str, note: str) -> None:
        calls.append((verdict, note))
        if verdict == "PASS":
            raise RunRefused("ledger", "an UNKNOWN is in the ledger")

    out = await run.end(in_flight=0, end_run=end_run, pass_refusal=lambda: None)
    assert [c[0] for c in calls] == ["PASS", "UNPROVEN"] and out.verdict == "UNPROVEN" and "ledger" in out.reason
    assert read_results(tmp_path)["verdict"] == "UNPROVEN" and "UNPROVEN" in (tmp_path / "recipe" / "summary.json").read_text()
    assert run.state == "ended"


# ---- N2, N3 ---------------------------------------------------------------------------------------------------------
async def test_n2_a_summary_that_cannot_be_written_turns_even_a_fail_into_unproven_summary_not_written(tmp_path: Path) -> None:
    blocker = tmp_path / "recipe"
    blocker.write_text("a file where the folder should be")
    run, _, _ = make(PRESS, ex=FakeExec(n3ds_press=failed(Reason.EXPECT_FAILED, "no")), folder=tmp_path)
    await drain(run)
    ends: list[Any] = []
    out = await end(run, ends)
    assert out.verdict == "UNPROVEN" and "summary not written" in out.reason and ends[0][0] == "UNPROVEN"


async def test_n3_the_catch_left_reason_is_the_reason_members_name() -> None:
    run, _, _ = make(PRESS, left_on=lambda: ["a breakpoint"])
    await drain(run)
    assert (await end(run)).reason == Reason.CATCH_LEFT.name


# ---- N1, N4 ---------------------------------------------------------------------------------------------------------
async def test_n1_a_refusal_after_an_earlier_main_step_of_the_same_call_sent_state_is_failed() -> None:
    from threeds_mcp.recipes.runner import NextOutcome, StepRecord

    run, _, _ = make(PRESS)
    sent = StepRecord(1, "a", "press", False, ResultClass.OK, sent_state=True)
    refused = StepRecord(2, "b", "press", False, ResultClass.REFUSED, Reason.DEADLINE, "late")
    out = run._outcome([sent, refused])  # noqa: SLF001
    assert isinstance(out, NextOutcome) and out.cls is ResultClass.FAILED
    assert run._outcome([refused]).cls is ResultClass.REFUSED  # noqa: SLF001 - nothing sent: still a refusal


def test_n4_an_oserror_without_strerror_still_names_the_problem(tmp_path: Path) -> None:
    run, _, _ = make(PRESS, folder=tmp_path)
    missing = tmp_path / "nothing.log"
    raw, why = run._saved_bytes({"saved_to": str(missing)})  # noqa: SLF001
    assert raw is None and why and why != "the saved log could not be read (OSError)"


def test_n4_a_bare_oserror_is_named_by_its_args(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    run, _, _ = make(PRESS, folder=tmp_path)
    (tmp_path / "x.log").write_text("x")

    def bare(path: Any, cap: int) -> bytes:
        raise OSError("not a regular file")

    monkeypatch.setattr(runner_module, "read_regular", bare)
    raw, why = run._saved_bytes({"saved_to": str(tmp_path / "x.log")})  # noqa: SLF001
    assert raw is None and "not a regular file" in why


# ---- S4 -------------------------------------------------------------------------------------------------------------
async def test_s4_a_catch_that_sent_state_tags_catch_on_and_the_results_file_carries_its_words(tmp_path: Path) -> None:
    rig = Rig(CATCH + FIN, catch="running")
    rig.run.folder = tmp_path
    await rig.drive()
    assert Tag.CATCH_ON in rig.run.tags
    await rig.run.end(in_flight=0, end_run=lambda v, n: None, pass_refusal=lambda: None)
    assert Tag.CATCH_ON.value in read_results(tmp_path)["tags"]


async def test_s4_a_drops_link_step_that_ended_a_catch_tags_catch_off_radio() -> None:
    rig = Rig(CATCH + DROPS + FIN, catch="running")
    await rig.drive()
    assert Tag.CATCH_OFF_RADIO in rig.run.tags and Tag.HUMAN_STEP in rig.run.tags


async def test_s4_an_ask_human_step_tags_human_step_even_when_the_answer_is_no() -> None:
    rig = Rig('[[step]]\ndo = "ask_human"\nsay = "Press HOME"\n' + FIN_CLOSE, yes=False)
    await rig.drive()
    assert Tag.HUMAN_STEP in rig.run.tags and Tag.CATCH_OFF_RADIO not in rig.run.tags


async def test_s4_an_override_that_sent_state_tags_inputs_overridden() -> None:
    run, _, _ = make(MINI + '[[step]]\ndo = "override"\nvalues = { slider = 40 }\n[[finally]]\ndo = "override_clear"\n[[finally]]\ndo = "close"\n')
    await drain(run)
    assert Tag.INPUTS_OVERRIDDEN in run.tags


async def test_s4_an_emulator_console_and_the_ledgers_not_our_build_tag_reach_results_json(tmp_path: Path) -> None:
    run, _, _ = make(PRESS, folder=tmp_path, emulator=True, ledger_tags=lambda: [Tag.NOT_OUR_BUILD.value])
    await drain(run)
    await end(run)
    tags = read_results(tmp_path)["tags"]
    assert Tag.EMULATOR.value in tags and Tag.NOT_OUR_BUILD.value in tags and Tag.CATCH_ON.value not in tags


async def test_s4_a_plain_hardware_run_carries_no_tag(tmp_path: Path) -> None:
    run, _, _ = make(PRESS, folder=tmp_path)
    await drain(run)
    await end(run)
    assert read_results(tmp_path)["tags"] == []


# ---- S6 -------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["digest_now", "catch_state", "left_on", "overrides_left", "state_check", "ledger_tags", "emulator"])
def test_s6_each_runner_callable_is_a_required_keyword(name: str) -> None:
    param = inspect.signature(runner_module.Runner.__init__).parameters[name]
    assert param.default is inspect.Parameter.empty and param.kind is inspect.Parameter.KEYWORD_ONLY


def test_s6_end_needs_pass_refusal_and_start_run_needs_catch_live() -> None:
    assert inspect.signature(runner_module.Runner.end).parameters["pass_refusal"].default is inspect.Parameter.empty
    assert inspect.signature(start_run).parameters["catch_live"].default is inspect.Parameter.empty


async def test_s6_a_runner_that_forgot_a_callable_cannot_be_built() -> None:
    from tests.test_recipe_plan import run_plan

    with pytest.raises(TypeError, match="left_on"):
        runner_module.Runner(run_plan(PRESS, "mini"), run_id="r", executor=FakeExec(), taint=runner_module.TaintWatch(generation=lambda: 0, faults=lambda: 0),
                             digest_now=lambda: "", catch_state=_none, overrides_left=lambda: (), state_check=lambda: None, ledger_tags=lambda: (), emulator=False)
