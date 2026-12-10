"""SW-2c (mcp-336): sound over the link in recipes: the schema takes ``input = "link"``, the emulator treats it as the cable, and the
runner ends a link step FAILED ``sound_partial`` on coverage under 0.90 or an inconclusive gap check (SOUND-WIFI-PLAN 4.3)."""

from __future__ import annotations

import pytest

from tests.recipe_rf_support import TESTAPP_TITLE_ID
from tests.test_recipe_plan import run_plan
from tests.test_recipe_runner import FakeExec
from tests.test_recipe_runner_build import go, recipe, runner
from tests.test_recipe_schema import HEADER, parse, refused, with_steps
from threeds_mcp.recipes.backend_emu import skip_unsupported
from threeds_mcp.server.results import Reason, ResultClass, ok

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def link_step(extra: str = "") -> str:
    return f'[[step]]\ndo = "audio"\nseconds = 5\ninput = "link"\n{extra}'


def test_the_audio_step_takes_input_link_and_still_refuses_the_room():
    parse(with_steps('do = "context"\nname = "test_app"', 'do = "audio"\nseconds = 5\ninput = "link"'))
    refused(with_steps('do = "context"\nname = "test_app"', 'do = "audio"\ninput = "mic"'), "input")
    refused(with_steps('do = "context"\nname = "test_app"', 'do = "audio"\ninput = "room"'), "K14")


def test_the_emulator_takes_the_link_step_as_the_cable():
    plan = run_plan(recipe("none", link_step()), "mini", inputs={"build_id": "B1"})
    marked, skipped = skip_unsupported(plan, audio=True)
    item = marked.steps[0]
    assert item.step.id not in skipped and item.calls[0].tool == "emu_audio"
    again, skipped_no_audio = skip_unsupported(plan, audio=False)
    assert item.step.id in skipped_no_audio  # not asked for audio: a sleep of the same frames, as the cable does


def clip(**over):
    return ok("link sound", file="audio-1.wav", input="link", coverage=1.0, gap_check="ok", link_gap_list_ms="", **over)


async def run_link(result):
    run = runner(recipe("none", link_step()), FakeExec(n3ds_audio_capture=result))
    outs = await go(run)
    return [r for o in outs for r in o.records if r.do == "audio"][0]


async def test_a_whole_link_clip_is_ok():
    rec = await run_link(clip())
    assert rec.cls is ResultClass.OK and rec.reason is None


async def test_coverage_089_ends_failed_sound_partial_and_names_the_link_gaps():
    rec = await run_link(ok("link sound", file="audio-1.wav", input="link", coverage=0.89, gap_check="ok", link_gap_list_ms="1200+300:link"))
    assert rec.cls is ResultClass.FAILED and rec.reason is Reason.SOUND_PARTIAL
    assert "0.89" in rec.text and "1200+300:link" in rec.text
    assert rec.data["file"] == "audio-1.wav"  # the clip stays evidence


async def test_coverage_090_is_not_partial():
    rec = await run_link(ok("link sound", input="link", coverage=0.90, gap_check="ok"))
    assert rec.cls is ResultClass.OK


async def test_an_inconclusive_gap_check_ends_failed_sound_partial():
    rec = await run_link(ok("link sound", input="link", coverage=1.0, gap_check="inconclusive", link_gap_list_ms="10+5:link"))
    assert rec.cls is ResultClass.FAILED and rec.reason is Reason.SOUND_PARTIAL and "inconclusive" in rec.text


async def test_a_link_result_that_names_no_coverage_is_never_a_pass():
    rec = await run_link(ok("link sound", input="link"))
    assert rec.cls is ResultClass.FAILED and rec.reason is Reason.SOUND_PARTIAL


async def test_the_cable_step_is_not_judged_by_the_link_rule():
    run = runner(recipe("none", '[[step]]\ndo = "audio"\nseconds = 5\n'), FakeExec(n3ds_audio_capture=ok("cable", coverage=0.1)))
    outs = await go(run)
    assert [r for o in outs for r in o.records if r.do == "audio"][0].cls is ResultClass.OK


async def test_a_link_step_on_the_emulator_is_not_judged_by_the_link_rule():
    """B1 (SOUND-ASBUILT): the emulator runs the link step as the cable; its result names no coverage and must not be sound_partial."""
    from tests.test_recipe_runner_build import Counters, FakeParent, bound
    from threeds_mcp.recipes.runner import Runner, TaintWatch

    plan = run_plan(recipe("none", link_step()), "mini", inputs={"build_id": "B1"})
    marked, _ = skip_unsupported(plan, audio=True)
    count = Counters()
    run = Runner(marked, run_id="r", executor=FakeExec(emu_audio=ok("emu audio", frames=80000)),
                 taint=TaintWatch(generation=lambda: count.generation, faults=lambda: count.faults), build_input="B1", **bound(marked))
    parent, outs = FakeParent(), []
    while not (out := await run.next(parent)).done:
        outs.append(out)
    outs.append(out)
    rec = [r for o in outs for r in o.records if r.do == "audio"][0]
    assert rec.cls is ResultClass.OK and rec.reason is None


async def test_r7_a_short_clip_after_an_app_exit_names_the_exit():
    """R7 of SOUND-RECHECK: the recipe's sound_partial text names an app exit, not only "no link gap was named"."""
    rec = await run_link(ok("link sound", file="audio-1.wav", input="link", coverage=0.2, gap_check="ok", link_gap_list_ms="", exited_at_ms=4000.0))
    assert rec.cls is ResultClass.FAILED and rec.reason is Reason.SOUND_PARTIAL and "the app exited at t = 4 s" in rec.text
