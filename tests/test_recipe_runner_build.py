"""K7-2b review fix round 2, B3: the build rule (PLAN 4.3, 5.5 point 8, 5.12's build-observation rows): ``input``, ``any`` and
``none``, the keyed span, a disagreement, ``require_proven``, and ``build_proven`` in the end note."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from tests.recipe_rf_support import TESTAPP_TITLE_ID
from tests.test_recipe_plan import run_plan
from tests.test_recipe_runner import Counters, FakeExec, FakeParent
from threeds_mcp.recipes.runner import Runner, TaintWatch
from threeds_mcp.server.results import Reason, ResultClass, ok

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def recipe(expect: str, steps: str, *, require: str = "", cia: bool = False) -> str:
    head = f'format = 1\nname = "mini"\nrevision = 1\napp = "testapp"\ntitle_id = "{TESTAPP_TITLE_ID}"\n\n[build]\nexpect = "{expect}"\n'
    if expect == "input":
        head += 'input = "build_id"\n'
    head += require
    head += '\n[inputs.build_id]\nkind = "build_id"\n' + ('[inputs.cia]\nkind = "cia"\n' if cia else "")
    return head + steps + '[[finally]]\ndo = "close"\n'


LAUNCH = '[[step]]\ndo = "launch"\n'
BUILD = '[[step]]\ndo = "build"\n'
PEEK = lambda text: ok("peeked", values={"g_build_id": {"value": text, "type": "char[64]"}})  # noqa: E731


def runner(text: str, ex: FakeExec, build_input: str | None = "B1") -> Runner:
    count = Counters()
    plan = run_plan(text, "mini", inputs={"build_id": "B1", **({"cia": "/x.cia"} if "[inputs.cia]" in text else {})})
    return Runner(plan, run_id="r", executor=ex, taint=TaintWatch(generation=lambda: count.generation, faults=lambda: count.faults),
                  catch_state=lambda: _none(), left_on=lambda: (), overrides_left=lambda: (), build_input=build_input)


async def _none() -> str:
    return "none"


async def go(run: Runner) -> list[Any]:
    parent = FakeParent()
    outs = []
    while not (out := await run.next(parent)).done:
        outs.append(out)
    outs.append(out)
    return outs


async def end(run: Runner) -> tuple[Any, list[Any]]:
    ends: list[Any] = []
    out = await run.end(in_flight=0, end_run=lambda v, n: ends.append((v, n)), pass_refusal=lambda: None)
    return out, ends


async def test_input_rule_matching_build_is_pass_and_build_proven_true_in_the_end_note() -> None:
    run = runner(recipe("input", LAUNCH + BUILD), FakeExec(n3ds_peek=PEEK("B1")))
    await go(run)
    out, ends = await end(run)
    assert out.verdict == "PASS" and "[build_proven: true]" in ends[0][1] and run.build_proven
    assert run.build_seen[0]["id"] == "B1" and run.build_seen[0]["source"] == "build"


async def test_input_rule_a_different_build_is_failed_build_mismatch() -> None:
    run = runner(recipe("input", LAUNCH + BUILD), FakeExec(n3ds_peek=PEEK("OTHER")))
    outs = await go(run)
    bad = [r for o in outs for r in o.records if r.cls is ResultClass.FAILED]
    assert bad and bad[0].reason is Reason.BUILD_MISMATCH and "OTHER" in bad[0].text and "B1" in bad[0].text
    out, ends = await end(run)
    assert out.verdict == "FAIL" or out.verdict == "UNPROVEN"
    assert out.verdict != "PASS" and "[build_proven: false]" in ends[0][1]


async def test_the_launch_result_is_an_observation_too() -> None:
    ex = FakeExec(n3ds_launch=ok("launched", build_id="WRONG", build_id_source="boot"))
    run = runner(recipe("input", LAUNCH), ex)
    outs = await go(run)
    assert any(r.reason is Reason.BUILD_MISMATCH for o in outs for r in o.records)


async def test_input_rule_an_unobserved_build_cannot_pass_build_not_observed() -> None:
    run = runner(recipe("input", LAUNCH), FakeExec())
    await go(run)
    out, ends = await end(run)
    assert out.verdict == "UNPROVEN" and out.reason == "build not observed" and "[build_proven: false]" in ends[0][1]


async def test_require_proven_false_lets_an_unobserved_build_pass_but_not_proven() -> None:
    run = runner(recipe("input", LAUNCH, require="require_proven = false\n"), FakeExec())
    await go(run)
    out, ends = await end(run)
    assert out.verdict == "PASS" and "[build_proven: false]" in ends[0][1]


async def test_none_rule_passes_unobserved_and_writes_build_proven_false() -> None:
    run = runner(recipe("none", LAUNCH), FakeExec())
    await go(run)
    out, ends = await end(run)
    assert out.verdict == "PASS" and "[build_proven: false]" in ends[0][1]


async def test_any_rule_later_observations_must_equal_the_first() -> None:
    seq = iter(["A1", "A1", "A2"])
    ex = FakeExec(n3ds_peek=lambda: PEEK(next(seq)))
    run = runner(recipe("any", BUILD + BUILD), ex, build_input=None)
    outs = await go(run)
    assert not any(r.cls is ResultClass.FAILED for o in outs for r in o.records)
    assert run.build_proven and run.build_seen[0]["id"] == "A1"
    seq2 = iter(["A1", "A2"])
    run2 = runner(recipe("any", BUILD + BUILD), FakeExec(n3ds_peek=lambda: PEEK(next(seq2))), build_input=None)
    outs2 = await go(run2)
    assert any(r.reason is Reason.BUILD_MISMATCH for o in outs2 for r in o.records)


async def test_observations_before_the_last_install_are_recorded_never_compared() -> None:
    steps = BUILD + '[[step]]\ndo = "install"\npath = { input = "cia" }\n' + BUILD
    seq = iter(["OLD", "B1"])
    run = runner(recipe("input", steps, cia=True), FakeExec(n3ds_peek=lambda: PEEK(next(seq))))
    outs = await go(run)
    assert not any(r.cls is ResultClass.FAILED for o in outs for r in o.records)
    assert [o["id"] for o in run.build_before] == ["OLD"] and [o["id"] for o in run.build_seen] == ["B1"] and run.build_proven


async def test_an_unreadable_build_id_is_failed_build_mismatch() -> None:
    run = runner(recipe("input", BUILD), FakeExec(n3ds_peek=PEEK("bad id!")))
    outs = await go(run)
    bad = [r for o in outs for r in o.records if r.cls is ResultClass.FAILED]
    assert bad and bad[0].reason is Reason.BUILD_MISMATCH and "unreadable" in bad[0].text


async def test_the_summary_names_the_proven_build_and_the_observations(tmp_path: Path) -> None:
    import json

    count = Counters()
    plan = run_plan(recipe("input", LAUNCH + BUILD), "mini", inputs={"build_id": "B1"})
    run = Runner(plan, run_id="r", executor=FakeExec(n3ds_peek=PEEK("B1")), taint=TaintWatch(generation=lambda: 0, faults=lambda: count.faults),
                 catch_state=lambda: _none(), left_on=lambda: (), overrides_left=lambda: (), build_input="B1", folder=tmp_path)
    await go(run)
    await end(run)
    summary = json.loads((tmp_path / "recipe" / "summary.json").read_text())
    assert summary["first_line"] == "PASS - build B1 (proven by build)" and summary["build"]["proven"] is True
    assert json.loads((tmp_path / "results.json").read_text())["build_id"] == "B1"
