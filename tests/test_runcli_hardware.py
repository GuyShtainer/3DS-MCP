"""B4 HW2 (plan section 6, rows T2, T6, T7, T8, T11d): the hardware batch loop over fakes only.

The dispatcher, the guard and the judge are fakes; the runner's own fence is the real one, consumed on every fake call."""

from __future__ import annotations

import logging
import os
import re
import signal
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.runcli_hw_support import (
    FakeClock, LoggedGuard, OrderLog, Script, bad_result, fake_hardware_start, fake_judge, fake_selected, ok_result,
)
from threeds_mcp.runcli.codes import Verdict
from threeds_mcp.runcli.exitcode import exit_code

pytestmark = pytest.mark.anyio
NAMES = ("testapp/look", "testapp/touch", "testapp/stick")  # ids and names of the shipped test app only

run_hardware = with_signals = hardware = None  # bound by ``hw_module`` below


@pytest.fixture(scope="module", autouse=True)
def hw_module():
    """Import the modules only while this file runs: test_runcli_cli.py asserts that no other command ever loads them."""
    global run_hardware, with_signals, hardware  # noqa: PLW0603
    from threeds_mcp.runcli import hardware as module

    run_hardware, with_signals, hardware = module.run_hardware, module.with_signals, module
    yield
    for name in ("hardware", "hwstart"):
        sys.modules.pop(f"threeds_mcp.runcli.{name}", None)
    import threeds_mcp.runcli as pkg

    vars(pkg).pop("hardware", None)
    vars(pkg).pop("hwstart", None)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Batch:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, scripts: dict[str, Script] | None = None, **kw: Any) -> None:
        self.log = OrderLog()
        self.guard = LoggedGuard(self.log)
        self.guard.bind()
        self.guard.grant(60)
        self.scripts = scripts or {n: Script() for n in NAMES}
        self.start = fake_hardware_start(self.log, self.guard, self.scripts, **kw)
        self.disp = self.start.dispatcher
        self.said: list[str] = []
        self.outcomes: list[Any] = []
        monkeypatch.setattr(hardware, "report_runs_with_sha", fake_judge(self.start))

    async def run(self, names: tuple[str, ...] = NAMES, *, stop_on_fail: bool = False) -> list[Any]:
        return await run_hardware(self.start, fake_selected(*names), {}, stop_on_fail=stop_on_fail, loader=None, say=self.said.append,
                                  outcomes=self.outcomes)  # fmt: skip

    def code(self) -> int:
        return exit_code(self.outcomes, allow_unproven=False, fail_on_diff=False, refused_before_run=False, runner_error=False,
                         interrupted=False)  # fmt: skip

    def releases_after_aclose(self) -> bool:
        events = self.log.events
        return "aclose" in events and "lock.release" in events and events.index("aclose") < events.index("lock.release")


@pytest.fixture
def batch(monkeypatch):
    return Batch(monkeypatch)


async def test_a_full_batch_passes_with_the_fence_armed_for_every_call_and_nothing_else(batch: Batch) -> None:
    out = await batch.run()
    assert [o.verdict for o in out] == [Verdict.PASS] * 3 and batch.code() == 0
    assert batch.disp.tools() == ["n3ds_recipe_start", "n3ds_recipe_next", "n3ds_recipe_end"] * 3
    assert all(armed for _t, _a, armed in batch.disp.calls)
    assert batch.disp.calls[0][1]["recipe"] == NAMES[0] and batch.disp.calls[0][1]["console"] == "n1"
    assert (await batch.start.fence.consume("n3ds_recipe_end")).allowed is False  # nothing is left armed
    assert batch.releases_after_aclose() and batch.guard.closes == 1


async def test_each_recipe_starts_with_its_own_inputs(batch: Batch) -> None:
    items = fake_selected(*NAMES[:2])
    items[0].loaded = SimpleNamespace(recipe=SimpleNamespace(inputs={}))
    items[1].loaded = SimpleNamespace(recipe=SimpleNamespace(inputs={"cia": None}))
    batch.start.plans = batch.start.plans[:2]
    await run_hardware(batch.start, items, {"cia": "a.cia"}, stop_on_fail=False, loader=None, say=batch.said.append, outcomes=batch.outcomes)
    assert [a["inputs"] for t, a, _ in batch.disp.calls if t == "n3ds_recipe_start"] == [{}, {"cia": "a.cia"}]


async def test_t2_a_batch_uses_only_the_listed_guard_ops(batch: Batch) -> None:
    await batch.run()
    allowed = {"guard:hello", "guard:status", "guard:play", "guard:confirm", "guard:latch", "guard:abort", "guard:aclose",
               "guard:latch_pending"}  # fmt: skip
    assert batch.log.guard_ops() and set(batch.log.guard_ops()) <= allowed


FORBIDDEN = [r"\.grant\(", r"[\"']standing_offer[\"']", r"openpty", r"\bpty\.", r"pexpect", r"osascript", r"do script"]


def test_t2_no_runcli_module_grants_or_opens_a_terminal() -> None:
    import threeds_mcp.runcli as pkg

    for path in sorted(Path(pkg.__file__).parent.glob("*.py")):
        text = path.read_text(encoding="utf-8")
        for pattern in FORBIDDEN:
            assert re.search(pattern, text) is None, (path.name, pattern)


async def test_t6_an_unknown_on_recipe_two_ends_it_with_the_note_and_stops(batch: Batch) -> None:
    batch.scripts[NAMES[1]].nexts = [bad_result("UNKNOWN", "link_lost", text="C:/secret path")]
    out = await batch.run()
    assert [o.verdict for o in out] == [Verdict.PASS, Verdict.UNKNOWN, Verdict.NOT_RUN]
    assert out[2].cause == "unknown" and batch.code() == 3
    ends = [a for t, a, _ in batch.disp.calls if t == "n3ds_recipe_end"]
    assert ends[1] == {"note": "batch stopped: UNKNOWN"} and len(ends) == 2
    assert [a["recipe"] for t, a, _ in batch.disp.calls if t == "n3ds_recipe_start"] == list(NAMES[:2])
    assert not {"guard:latch", "guard:abort", "guard:confirm", "guard:play"} & set(batch.log.guard_ops())
    from threeds_mcp.runcli.report import write_junit
    from threeds_mcp.runcli.scrub import Scrub

    target = Path(os.environ["HOME"]) / "r.xml"
    write_junit(target, batch.outcomes, Scrub(host="", console_id="", known=[]), mode="hardware")
    assert target.read_text(encoding="utf-8").count('type="UNKNOWN"') == 1


async def test_t6_a_latch_set_during_a_recipe_makes_it_unknown_and_stops(batch: Batch) -> None:
    batch.scripts[NAMES[0]].on_end = lambda: setattr(batch.guard, "latch", "link lost")
    out = await batch.run()
    assert [o.verdict for o in out] == [Verdict.UNKNOWN, Verdict.NOT_RUN, Verdict.NOT_RUN] and out[0].cause == "latch"
    assert batch.code() == 3 and batch.disp.tools().count("n3ds_recipe_start") == 1


async def test_a_latch_before_a_start_is_unknown_for_that_recipe(batch: Batch) -> None:
    batch.scripts[NAMES[0]].on_end = lambda: None
    batch.guard.latch = "link lost"
    out = await batch.run()
    assert out[0].verdict is Verdict.UNKNOWN and out[0].cause == "latch" and batch.disp.calls == [] and batch.code() == 3


async def test_t7_no_lease_before_recipe_three_is_not_run_and_exits_four(batch: Batch) -> None:
    batch.scripts[NAMES[1]].on_end = lambda: setattr(batch.guard, "lease_s", 0.0)
    out = await batch.run()
    assert [o.verdict for o in out] == [Verdict.PASS, Verdict.PASS, Verdict.NOT_RUN]
    assert out[2].cause == "lease" and batch.code() == 4 and batch.disp.tools().count("n3ds_recipe_start") == 2


async def test_t7_a_lease_under_the_plan_plus_sixty_seconds_is_not_run(batch: Batch) -> None:
    batch.guard.lease_s = 159.0  # the plan needs 100 s
    out = await batch.run()
    assert out[0].cause == "lease" and batch.disp.calls == []


async def test_t7_an_unbound_guard_before_recipe_three_is_not_run(batch: Batch) -> None:
    batch.scripts[NAMES[1]].on_end = lambda: setattr(batch.guard, "bound", False)
    out = await batch.run()
    assert out[2].verdict is Verdict.NOT_RUN and out[2].cause == "lease" and batch.code() == 4


async def test_an_unreachable_guard_is_not_run_with_cause_guard(batch: Batch) -> None:
    batch.guard.reachable = False
    out = await batch.run()
    assert [(o.verdict, o.cause) for o in out] == [(Verdict.NOT_RUN, "guard")] * 3


async def test_a_refused_end_is_not_run_end_and_stops(batch: Batch) -> None:
    batch.scripts[NAMES[0]].end = bad_result("REFUSED", "busy", text="a call is running")
    out = await batch.run()
    assert [(o.verdict, o.cause) for o in out] == [(Verdict.NOT_RUN, "end")] * 3 and out[0].reason == "busy"
    assert batch.disp.tools().count("n3ds_recipe_end") == 2  # the finally tried once more (the run was still open)
    assert batch.disp.calls[-1][1] == {"note": "batch stopped: end refused"}  # m3: nothing interrupted it


async def test_a_refused_start_is_not_run_start_with_the_reason_code_only(batch: Batch) -> None:
    batch.scripts[NAMES[0]].start = bad_result("REFUSED", "lock_held", text="held by pid 1 in a path")
    out = await batch.run()
    assert (out[0].verdict, out[0].cause, out[0].reason) == (Verdict.NOT_RUN, "start", "lock_held")
    assert "pid" not in repr(out) and all(o.cause == "start" for o in out) and "n3ds_recipe_next" not in batch.disp.tools()


async def test_a_fail_stops_only_with_stop_on_fail(monkeypatch: pytest.MonkeyPatch) -> None:
    for stop, count in ((False, 3), (True, 1)):
        run = Batch(monkeypatch, {n: Script(verdict="FAIL") for n in NAMES})
        out = await run.run(stop_on_fail=stop)
        assert [o.verdict for o in out].count(Verdict.FAIL) == (3 if not stop else 1) and len(out) == 3 and count
        assert run.code() == 1


async def test_more_next_calls_than_segments_plus_two_end_the_run_then_raise(batch: Batch) -> None:
    batch.scripts[NAMES[0]].nexts = [ok_result(done=False)]
    with pytest.raises(RuntimeError):
        await batch.run()
    assert batch.disp.tools().count("n3ds_recipe_next") == 4  # segments 2 + 2
    assert batch.disp.calls[-1][0] == "n3ds_recipe_end" and batch.releases_after_aclose()


async def test_t8_the_guard_closes_before_the_locks_on_pass_fail_exception_and_cancel(monkeypatch: pytest.MonkeyPatch) -> None:
    fail = Batch(monkeypatch, {n: Script(verdict="FAIL") for n in NAMES})
    await fail.run(stop_on_fail=True)
    assert fail.releases_after_aclose()

    boom = Batch(monkeypatch)
    boom.disp.raise_on = "n3ds_recipe_next"
    with pytest.raises(RuntimeError):
        await boom.run()
    assert boom.releases_after_aclose() and boom.disp.calls[-1] == ("n3ds_recipe_end", {"note": "batch stopped: runner fault"}, True)

    hung = Batch(monkeypatch)
    hung.disp.hang_on = "n3ds_recipe_next"
    with anyio.move_on_after(0.2):
        await hung.run()
    assert hung.releases_after_aclose() and hung.guard.closes == 1
    assert hung.disp.calls[-1][1] == {"note": "batch stopped: interrupted"}
    assert [(o.verdict, o.cause) for o in hung.outcomes] == [(Verdict.NOT_RUN, "interrupted")] * 3  # every chosen recipe has an outcome


def test_t8_a_real_sigterm_cancels_the_batch_and_the_cleanup_runs_and_the_old_handlers_return(monkeypatch: pytest.MonkeyPatch) -> None:
    before = (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM))
    seen: dict[str, Any] = {}

    async def main() -> None:
        run = Batch(monkeypatch)
        run.disp.hang_on = "n3ds_recipe_next"

        async def body() -> list[Any]:
            return await run.run()

        async def fire() -> None:
            await anyio.sleep(0.2)
            os.kill(os.getpid(), signal.SIGTERM)
            os.kill(os.getpid(), signal.SIGTERM)  # a second one during the cleanup is ignored

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(fire)
            seen["result"] = await with_signals(body)
        seen["run"] = run

    anyio.run(main)
    assert seen["result"] == (None, True)
    assert seen["run"].releases_after_aclose() and seen["run"].guard.closes == 1
    assert (signal.getsignal(signal.SIGINT), signal.getsignal(signal.SIGTERM)) == before


def test_with_signals_returns_the_body_result_when_nothing_fires() -> None:
    async def body() -> int:
        return 7

    assert anyio.run(with_signals, body) == (7, False)


async def test_t11d_secrets_in_result_texts_reach_no_outcome_say_line_or_log(
    batch: Batch, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    secret = "SECRET-PAIRING-TEXT"
    batch.scripts[NAMES[0]].end = ok_result(verdict="PASS", folder="runs/run-testapp-look", first_line=secret, notes=[secret])
    batch.scripts[NAMES[0]].nexts = [ok_result(done=True, note=secret)]
    batch.scripts[NAMES[1]].start = bad_result("REFUSED", "lock_held", text=f"held by pid 5 in {secret}")
    caplog.set_level(logging.DEBUG)
    await batch.run()
    shown = repr(batch.outcomes) + "\n".join(batch.said) + caplog.text
    assert secret not in shown and "pid 5" not in shown and "held by" not in shown
    assert [o.cause for o in batch.outcomes] == ["", "start", "start"] and batch.outcomes[1].reason == "lock_held"


async def test_t11d_the_bind_code_reaches_only_the_say_line(monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, tmp_path: Path) -> None:
    from tests.test_runcli_hwstart import World
    from threeds_mcp.runcli import hwstart
    from threeds_mcp.runcli.report import write_junit, write_markdown
    from threeds_mcp.runcli.scrub import Scrub

    world = World(monkeypatch)
    world.guard.hello_binds = True
    caplog.set_level(logging.DEBUG)
    start = await hwstart.start_hardware(world.picked("testapp/look"), {}, console=None, take_over=False, bind_wait_s=10.0, environ={},
                                         isatty=lambda fd: True, guard=world.guard, clock=FakeClock(lambda _c: world.guard.grant(60)), say=world.said.append)
    code = start.identity.code
    assert sum(code in line for line in world.said) == 1
    log = OrderLog()
    scripts = {"testapp/look": Script()}
    fake = fake_hardware_start(log, world.guard, scripts)
    monkeypatch.setattr(start.dispatcher, "call", fake.dispatcher.call)  # the real start (and its real close), the fake tools
    fake.dispatcher.fence = start.fence
    start.dispatcher.slots["n1"].registry.spec = lambda tool: type("S", (), {"name": tool})()
    monkeypatch.setattr(hardware, "report_runs_with_sha", fake_judge(fake))
    start.plans = fake.plans
    out = await run_hardware(start, fake_selected("testapp/look"), {}, stop_on_fail=False, loader=None, say=world.said.append, outcomes=[])
    write_junit(tmp_path / "j.xml", out, Scrub(host="", console_id="", known=[]), mode="hardware")
    write_markdown(tmp_path / "m.md", out, Scrub(host="", console_id="", known=[]), mode="hardware", batch_id="b", exit_code=0)
    written = (tmp_path / "j.xml").read_text(encoding="utf-8") + (tmp_path / "m.md").read_text(encoding="utf-8")
    assert code not in caplog.text and code not in written and code not in repr(out)
    assert sum(code in line for line in world.said) == 1  # still only the bind-code line
    assert not any("lease_s" in line or "protocol" in line or "GuardStatus" in line for line in world.said)


async def test_m1_a_cancel_that_latches_gives_one_unknown_and_the_rest_not_run_and_exit_three(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Batch(monkeypatch)
    run.disp.hang_on = "n3ds_recipe_next"
    run.disp.latch_on_cancel = run.disp.latch_cell
    with anyio.move_on_after(0.2):
        await run.run()
    assert [(o.verdict, o.cause) for o in run.outcomes] == [(Verdict.UNKNOWN, "latch")] + [(Verdict.NOT_RUN, "interrupted")] * 2
    assert exit_code(run.outcomes, allow_unproven=False, fail_on_diff=False, refused_before_run=False, runner_error=False, interrupted=True) == 3
    from threeds_mcp.runcli.report import write_junit
    from threeds_mcp.runcli.scrub import Scrub

    target = Path(os.environ["HOME"]) / "m1.xml"
    write_junit(target, run.outcomes, Scrub(host="", console_id="", known=[]), mode="hardware")
    assert target.read_text(encoding="utf-8").count("<testcase") == 3


async def test_m1_a_refused_end_after_an_unknown_step_is_unknown_not_not_run(batch: Batch) -> None:
    batch.scripts[NAMES[0]].nexts = [bad_result("UNKNOWN", "link_lost")]
    batch.scripts[NAMES[0]].end = bad_result("REFUSED", "busy")
    out = await batch.run()
    assert [(o.verdict, o.cause) for o in out] == [(Verdict.UNKNOWN, "unknown"), (Verdict.NOT_RUN, "unknown"), (Verdict.NOT_RUN, "unknown")]
    assert batch.code() == 3
    assert batch.disp.calls[-1][1] == {"note": "batch stopped: UNKNOWN"}  # the finally still retried the end


async def test_m1_a_start_refused_with_latch_set_is_unknown_and_exit_three(batch: Batch) -> None:
    batch.scripts[NAMES[0]].start = bad_result("REFUSED", "latch_set")
    out = await batch.run()
    assert [(o.verdict, o.cause) for o in out] == [(Verdict.UNKNOWN, "latch"), (Verdict.NOT_RUN, "latch"), (Verdict.NOT_RUN, "latch")]
    assert batch.code() == 3


async def test_m1_a_latch_only_in_the_gate_stops_before_the_start(monkeypatch: pytest.MonkeyPatch) -> None:
    run = Batch(monkeypatch, latch=["latch-pending record"])  # the guard's status has no latch; the gate's records do
    out = await run.run()
    assert out[0].verdict is Verdict.UNKNOWN and out[0].cause == "latch" and run.disp.calls == [] and run.code() == 3
