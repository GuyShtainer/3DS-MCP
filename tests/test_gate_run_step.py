"""PLAN 4 sections 5.2, 5.3, 5.12 (lane RG): ``Gate.run_step`` and the parent call's classification.

Everything runs against the fakes (tests/fakes), never a socket. The "parent" is a plain CONSOLE test tool that calls
``gate.run_step`` for fake step tools, the way ``n3ds_recipe_next`` will. What is held here:

* the step entry: the parent's token, registration, the SDK's argument check, checks 5 and 6 and ``check_gdb`` per step, a
  SAFETY step, one transcript line per call with ``parent_call`` and ``step`` (the HMAC chain intact), the fence not consumed
  again, ``LinkWatch.healthy``, never retried;
* B3: each child exit class equals the same tool through ``Gate.run`` (the equality table);
* ``absorb`` (review 2 B1, m3), ``step_sent_state``'s table, B1's four boundary tests, ``worst_child`` raised inside
  ``_classified`` before the latch check, a cancel inside a child / at a boundary / inside a sleep, the parent's deadline;
* the observer at fence pass, its fail-closed path; the record-failure path (m20); the derived overhead (m1).
"""

from __future__ import annotations

import itertools
import json
import random
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.fakes.clock import FakeClock
from tests.server_helpers import PRESS, build
from threeds_mcp.gdb.client import CLEANUP_BOUND_S, GdbError, HaltExpired
from threeds_mcp.gdb.tools import RESUME_PROOF_LIMIT_S
from threeds_mcp.run import RecordError, RunStore
from threeds_mcp.screens.timing import CLEANUP_LIMIT_S, SHIELD_MARGIN_S
from threeds_mcp.server import gate as gate_module
from threeds_mcp.server import deadlines
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import LumaCheck
from threeds_mcp.server.gate import GateSession, StepOutcome, StepTag, StepToken, step_sent_state
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, Unknown, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio
R = Reason.PARTIAL_TRANSFER  # a reason of our own for marks

SENDS: list[str] = []  # the fakes' log of state-changing sends (a vRun, a k, a press...), independent of play()/mark_state_sent()


def tag(i: int = 0, *, acts: bool = False, call: int = 0, final: bool = False, step_id: str | None = None, retry: bool = False) -> StepTag:
    return StepTag("run-1", i, step_id or f"s{i}", call, final, acts, retry)


def sp(name: str, fn: Any, kind: Kind = Kind.CONSOLE, budget: ToolBudget | None = None, **kw: Any) -> ToolSpec:
    return ToolSpec(name, fn, kind, f"test {name}", budget or ToolBudget.of(5.0), **kw)


# ---- fake step tools --------------------------------------------------------------------------------------------
async def s_ok(session: GateSession, x: int = 0) -> ToolResult:
    return ok("fine", x=x)


async def s_read(session: GateSession) -> ToolResult:
    return ok("read")  # an O step: sends nothing


async def s_press(session: GateSession) -> ToolResult:
    SENDS.append("press")
    outcome = await session.play(PRESS)
    return ok("pressed") if outcome.ok else failed(Reason.PLAY_FAILED, outcome.error)


async def s_vrun(session: GateSession) -> ToolResult:
    SENDS.append("vRun")  # Phase 2's launch / return_to: a state change that plays no input and calls no mark
    return ok("vrun")


async def s_k(session: GateSession) -> ToolResult:
    SENDS.append("k")
    return ok("killed")


async def s_fail(session: GateSession) -> ToolResult:
    SENDS.append("failed-send")
    return failed(Reason.PLAY_FAILED, "it failed")


async def s_refuse(session: GateSession) -> ToolResult:
    return refused(Reason.BAD_ARGUMENT, "no")


async def s_unknown(session: GateSession) -> ToolResult:
    SENDS.append("unknown-send")
    raise Unknown(Reason.PLAY_FAILED, "gone")


async def s_hang(session: GateSession) -> ToolResult:
    await anyio.sleep_forever()
    raise AssertionError


async def s_safe(session: GateSession) -> ToolResult:
    return ok("safe")


class Rigged:
    """One harness: a parent tool whose body is ``body(rigged, session)``, plus the step tools."""

    def __init__(self, steps: list[ToolSpec], body: Callable[[Rigged, GateSession], Awaitable[ToolResult]], *,
                 parent_budget: ToolBudget | None = None, bind: bool = True, **build_kw: Any) -> None:  # fmt: skip
        SENDS.clear()
        self.specs = {s.name: s for s in steps}
        self.outcomes: list[StepOutcome] = []
        self.sessions: list[GateSession] = []
        self.body_errors: list[BaseException] = []  # S2: an assert in the body must not be swallowed as FAILED INTERNAL
        self.body_returned = False

        async def n3ds_t_parent(session: GateSession) -> ToolResult:
            self.sessions.append(session)
            try:
                result = await body(self, session)
            except (AssertionError, pytest.fail.Exception) as exc:
                self.body_errors.append(exc)
                raise
            self.body_returned = True
            return result

        self.parent_spec = sp("n3ds_t_parent", n3ds_t_parent, budget=parent_budget or ToolBudget.of(30.0))
        self.h = build(specs=[self.parent_spec, *steps], **build_kw)
        if bind:
            self.h.gate.bind_validator(self.h.registry.validate_args)
        self.gate = self.h.gate
        self.guard = self.h.rig.guard
        self.entries = self.h.rig.run.entries

    async def step(self, session: GateSession, name: str, args: dict[str, Any] | None = None, *, i: int | None = None,
                   acts: bool = False, call: int = 0, final: bool = False, retry: bool = False) -> StepOutcome:  # fmt: skip
        """What the runner does: clear ``at_boundary``, ``run_step``, and the step's ``absorb`` sets it again."""
        session.at_boundary = False
        index = len(self.outcomes) if i is None else i
        out = await self.gate.run_step(session, self.specs[name], args or {}, tag=tag(index, acts=acts, call=call, final=final, retry=retry))
        self.outcomes.append(out)
        return out

    async def run(self, *, reaches_end: bool = True) -> dict[str, Any]:
        """Run the parent through the gate; return its transcript line. Frees the machine lock for the next harness.
        An assertion that failed inside the body is raised here, and the body must have returned (``reaches_end=False``
        opts out: a body that is cancelled, hangs or raises on purpose)."""
        try:
            await self.h.text("n3ds_t_parent")
        finally:
            self.gate.lock.release()
        if self.body_errors:
            raise self.body_errors[0]
        assert not reaches_end or self.body_returned, "the parent body did not reach its end (an exception left it early)"
        return self.parent_line()

    def parent_line(self) -> dict[str, Any]:
        return [e for e in self.entries if e["tool"] == "n3ds_t_parent"][-1]

    def child_lines(self) -> list[dict[str, Any]]:
        return [e for e in self.entries if "parent_call" in e]


def line_kind(entry: dict[str, Any]) -> tuple[str, str]:
    return entry["class"], entry["reason"]


async def run_cancelled(r: Rigged, reached: anyio.Event, *, until: Callable[[], bool] | None = None) -> None:
    """Start the parent, wait until its body reached the point (and ``until`` holds), cancel it (a cancel of
    ``n3ds_recipe_next``)."""
    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(r.h.call, "n3ds_t_parent")
            with anyio.fail_after(5):
                await reached.wait()
                while until is not None and not until():
                    await anyio.sleep(0.01)
            tg.cancel_scope.cancel()
    finally:
        r.gate.lock.release()


# =====================================================================================================================
# 1. the parent's token, and what run_step refuses to be called for (a programming error: RuntimeError)
# =====================================================================================================================
async def test_run_step_outside_any_call_is_a_runtime_error(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    hand = GateSession(r.gate, r.parent_spec, ToolBudget.of(5.0))
    assert hand.step_token is None
    with pytest.raises(RuntimeError):
        await r.gate.run_step(hand, r.specs["n3ds_t_s_ok"], {}, tag=tag())
    assert r.entries == [] and SENDS == []  # nothing was run, nothing recorded


async def test_a_parent_whose_call_has_ended_cannot_start_a_step(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert s.step_token is not None and r.gate._current_token is s.step_token  # held while the mutex is held
        await r.step(s, "n3ds_t_s_ok")
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    await r.run()
    stale = r.sessions[0]
    assert r.gate._current_token is None  # cleared when the mutex was released
    with pytest.raises(RuntimeError):
        await r.step(stale, "n3ds_t_s_ok")
    r.gate._current_token = stale.step_token  # even a token that matches: the mutex is not held
    assert not r.gate.busy
    with pytest.raises(RuntimeError):
        await r.step(stale, "n3ds_t_s_ok")
    assert len(r.child_lines()) == 1  # only the first, real step ever ran


async def test_a_session_with_a_foreign_token_or_none_cannot_start_a_step(isolated_env: Any) -> None:
    caught: list[str] = []
    child_sessions: list[GateSession] = []

    async def s_spy(session: GateSession) -> ToolResult:
        child_sessions.append(session)
        return ok()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        other = GateSession(r.gate, r.parent_spec, ToolBudget.of(5.0))
        other.step_token = StepToken()  # not the gate's current token
        for who, bad in (("foreign", other), ("untokened", GateSession(r.gate, r.parent_spec, ToolBudget.of(5.0)))):
            with pytest.raises(RuntimeError):
                await r.step(bad, "n3ds_t_s_ok")
            caught.append(who)
        await r.step(s, "n3ds_t_spy")
        with pytest.raises(RuntimeError):  # a step is not itself a parent: no nested steps
            await r.step(child_sessions[0], "n3ds_t_s_ok")
        caught.append("child")
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_spy", s_spy)], body)
    assert line_kind(await r.run()) == ("OK", "")
    assert caught == ["foreign", "untokened", "child"] and len(r.child_lines()) == 1
    assert child_sessions[0].step_token is None


async def test_each_console_call_gets_a_fresh_token_and_a_safety_call_none(isolated_env: Any) -> None:
    seen: list[Any] = []

    async def n3ds_t_safe_probe(session: GateSession) -> ToolResult:
        seen.append((session.step_token, r.gate._current_token))
        return ok()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        seen.append((s.step_token, r.gate._current_token))
        return ok()

    r = Rigged([sp("n3ds_t_safe_probe", n3ds_t_safe_probe, Kind.SAFETY)], body)
    await r.run()
    await r.run()
    await r.h.call("n3ds_t_safe_probe")
    first, second, safety = seen
    assert first[0] is first[1] and second[0] is second[1] and first[0] is not second[0]
    assert safety == (None, None)  # a SAFETY call holds no mutex, so it has no token


async def test_a_local_step_runs_with_checks_5_to_7_skipped(isolated_env: Any) -> None:
    """PLAN 5.2.1 (v4): a LOCAL spec is a step; its body takes no session, no guard status is read, one line is written."""
    calls: list[int] = []

    async def local_tool(x: int = 0) -> ToolResult:
        calls.append(x)
        return ok("shown", x=x)

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        before = len(r.guard.log)
        out = await r.step(s, "n3ds_t_local", {"x": 7})
        assert out.result.cls is ResultClass.OK and calls == [7]
        assert r.guard.log[before:] == [], "checks 5-7 skipped: the guard was not asked"
        assert not s.state_sent and s.at_boundary
        return ok()

    r = Rigged([ToolSpec("n3ds_t_local", local_tool, Kind.LOCAL, "a local step", budget=ToolBudget.of(5.0))], body)
    assert line_kind(await r.run()) == ("OK", "")
    assert [(e["tool"], e["class"]) for e in r.child_lines()] == [("n3ds_t_local", "OK")]


async def test_a_failed_local_step_makes_the_parent_failed(isolated_env: Any) -> None:
    async def local_fail() -> ToolResult:
        return failed(Reason.PLAY_FAILED, "no picture")

    async def local_ok() -> ToolResult:
        return ok("shown")

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert (await r.step(s, "n3ds_t_local_ok")).result.cls is ResultClass.OK
        assert (await r.step(s, "n3ds_t_local_fail")).result.cls is ResultClass.FAILED
        return ok()

    r = Rigged([ToolSpec("n3ds_t_local_ok", local_ok, Kind.LOCAL, "ok", budget=ToolBudget.of(5.0)),
                ToolSpec("n3ds_t_local_fail", local_fail, Kind.LOCAL, "fail", budget=ToolBudget.of(5.0))], body)  # fmt: skip
    assert line_kind(await r.run()) == ("FAILED", "play_failed")


# =====================================================================================================================
# 2. admission: registered, the SDK's argument check, the budget (all REFUSED, nothing sent)
# =====================================================================================================================
async def test_a_step_that_is_not_registered_is_refused_and_recorded(isolated_env: Any) -> None:
    ghost = sp("n3ds_t_ghost", s_ok)

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.gate.run_step(s, ghost, {}, tag=tag())
        assert (out.result.cls, out.result.reason) == (ResultClass.REFUSED, Reason.NOT_REGISTERED)
        return ok("parent carries on")

    r = Rigged([], body)
    assert line_kind(await r.run()) == ("OK", "")
    (line,) = r.child_lines()
    assert line_kind(line) == ("REFUSED", "not_registered") and line["tool"] == "n3ds_t_ghost"


async def test_no_validator_bound_fails_closed(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_ok")
        assert (out.result.cls, out.result.reason) == (ResultClass.REFUSED, Reason.INTERNAL)
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body, bind=False)
    await r.run()
    assert r.guard.log == ["status"]  # only the parent's own recheck: the step checked and sent nothing


async def test_an_ill_typed_argument_is_refused_bad_argument_before_any_check(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        before = list(r.guard.log)
        out = await r.step(s, "n3ds_t_s_ok", {"x": "not a number"})
        assert (out.result.cls, out.result.reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT)
        assert "x" in out.result.text
        assert r.guard.log == before  # not even checks 5 and 6 ran
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    await r.run()
    assert line_kind(r.child_lines()[0]) == ("REFUSED", "bad_argument")


async def test_the_body_and_the_line_get_the_validated_arguments(isolated_env: Any) -> None:
    got: list[Any] = []

    async def s_args(session: GateSession, x: int = 7, label: str = "d") -> ToolResult:
        got.append((x, label))
        return ok()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_args", {"x": "3"})
        await r.step(s, "n3ds_t_s_args", {"x": 4, "zzz": 1})  # an unknown key is dropped, as the SDK drops it
        return ok()

    r = Rigged([sp("n3ds_t_s_args", s_args)], body)
    await r.run()
    assert got == [(3, "d"), (4, "d")]
    assert [e["args"] for e in r.child_lines()] == [{"x": 3, "label": "d"}, {"x": 4, "label": "d"}]


async def test_a_budget_function_that_rejects_the_arguments_is_bad_argument(isolated_env: Any) -> None:
    def budget(args: Any) -> ToolBudget:
        if args["x"] > 5:
            raise ValueError("x is over 5")
        return ToolBudget.of(2.0)

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert (await r.step(s, "n3ds_t_s_b", {"x": 9})).result.reason is Reason.BAD_ARGUMENT
        assert (await r.step(s, "n3ds_t_s_b", {"x": 1})).result.cls is ResultClass.OK
        return ok()

    r = Rigged([ToolSpec("n3ds_t_s_b", s_ok, Kind.CONSOLE, "", budget)], body)
    await r.run()


async def test_a_validator_that_crashes_refuses_internal(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        def broken(spec: ToolSpec, args: Any) -> dict[str, Any]:
            raise KeyError("boom")

        r.gate.bind_validator(broken)
        out = await r.step(s, "n3ds_t_s_ok")
        assert (out.result.cls, out.result.reason) == (ResultClass.REFUSED, Reason.INTERNAL)
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    await r.run()


# =====================================================================================================================
# 3. the fence is not consumed again; checks 5 and 6, check 7, precheck, a SAFETY step
# =====================================================================================================================
async def test_the_fence_is_consumed_once_for_the_parent_and_never_for_a_step(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        for name in ("n3ds_t_s_ok", "n3ds_t_s_safe", "n3ds_t_s_press"):
            assert (await r.step(s, name)).result.cls is ResultClass.OK
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_s_safe", s_safe, Kind.SAFETY), sp("n3ds_t_s_press", s_press)], body,
               fence_allow_all=False)  # fmt: skip
    r.h.rig.fence.allow("n3ds_t_parent")
    assert line_kind(await r.run()) == ("OK", "")
    assert r.h.rig.fence.consumed == ["n3ds_t_parent"] and r.h.rig.fence.denied == []
    assert len(r.child_lines()) == 3


async def test_a_parent_the_hook_denies_never_reaches_a_step(isolated_env: Any) -> None:
    """A sub-agent's ``n3ds_recipe_next`` has no allow record: the gate refuses it at step 2, the body (and so every step) never runs."""
    ran: list[str] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        ran.append("body")
        await r.step(s, "n3ds_t_s_ok")
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body, fence_allow_all=False)
    line = await r.run(reaches_end=False)
    assert line_kind(line) == ("REFUSED", "fence_no_record") and ran == [] and r.child_lines() == []
    assert r.guard.plays == [] and r.guard.log == []


async def test_checks_5_and_6_run_for_every_console_step_with_its_own_budget(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        marks: list[int] = []
        for _ in range(3):
            marks.append(r.guard.log.count("status"))
            await r.step(s, "n3ds_t_s_ok")
        marks.append(r.guard.log.count("status"))
        assert marks == [1, 2, 3, 4]  # one status read per step (checks 5 and 6), after the parent's own
        r.guard.lease_s = 100.0
        out = await r.step(s, "n3ds_t_s_big")  # needs 500 s of lease; the parent's own 32 s was met
        assert (out.result.cls, out.result.reason) == (ResultClass.REFUSED, Reason.LEASE_SHORT)
        assert "500" in out.result.text
        r.guard.lease_s = None
        assert (await r.step(s, "n3ds_t_s_ok")).result.reason is Reason.LEASE_NONE
        r.guard.lease_s = 3600.0
        r.guard.reachable = False
        assert (await r.step(s, "n3ds_t_s_ok")).result.reason is Reason.GUARD_UNREACHABLE
        r.guard.reachable = True
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_s_big", s_ok, budget=ToolBudget(1.0, 500.0))], body)
    assert line_kind(await r.run()) == ("OK", "")


async def test_a_latch_someone_else_sets_between_steps_refuses_the_next_step_and_is_named(isolated_env: Any) -> None:
    seen: list[ToolResult] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_press", acts=True)
        r.guard.latch_reason = "someone latched"
        out = await r.step(s, "n3ds_t_s_ok")
        seen.append(out.result)
        assert s.latch_seen == "someone latched"  # absorbed: a REFUSED LATCH_SET copies latch_seen
        return out.result

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_s_press", s_press)], body)
    line = await r.run()
    assert (seen[0].cls, seen[0].reason) == (ResultClass.REFUSED, Reason.LATCH_SET) and seen[0].latch == "someone latched"
    assert line_kind(line) == ("FAILED", "latch_set")  # a REFUSED returned after a press: FAILED, same reason
    assert r.guard.latch_calls == []  # the gate did not latch again


async def test_check_7_runs_for_a_gdb_step_only(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_ok")
        assert r.h.rig.gdb.checks == 0
        assert (await r.step(s, "n3ds_t_s_gdb")).result.cls is ResultClass.OK
        assert r.h.rig.gdb.checks == 1
        r.h.rig.gdb.check_result = LumaCheck(False, "", False, "no stub")
        bad = await r.step(s, "n3ds_t_s_gdb")
        assert (bad.result.cls, bad.result.reason) == (ResultClass.REFUSED, Reason.GDB_UNAVAILABLE)
        assert (await r.step(s, "n3ds_t_s_ok")).result.cls is ResultClass.OK  # a non-GDB step does not care
        assert r.h.rig.gdb.checks == 2
        r.h.rig.gdb.check_result = LumaCheck(True, "v13.4", False)
        assert (await r.step(s, "n3ds_t_s_gdb")).result.reason is Reason.DEBUGGER_OFF
        r.h.rig.gdb.check_result = LumaCheck(True, "v9.9", True)
        assert (await r.step(s, "n3ds_t_s_gdb")).result.reason is Reason.LUMA_VERSION
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_s_gdb", s_ok, needs_gdb=True)], body)
    await r.run()


async def test_precheck_runs_per_step_before_check_7_and_sends_nothing(isolated_env: Any) -> None:
    def precheck(args: Any) -> None:
        if args["x"] == 13:
            raise Refused(Reason.BAD_ARGUMENT, "unlucky")

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_pre", {"x": 13})
        assert (out.result.cls, out.result.reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT)
        assert r.h.rig.gdb.checks == 0  # before check 7
        assert (await r.step(s, "n3ds_t_s_pre", {"x": 1})).result.cls is ResultClass.OK
        return ok()

    r = Rigged([ToolSpec("n3ds_t_s_pre", s_ok, Kind.CONSOLE, "", ToolBudget.of(5.0), needs_gdb=True, precheck=precheck)], body)
    await r.run()
    assert SENDS == [] and r.guard.plays == []


async def test_a_safety_step_takes_no_checks_and_runs_with_a_latch_set(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        r.guard.latch_reason = "set"
        before = list(r.guard.log)
        out = await r.step(s, "n3ds_t_s_safe")
        assert out.result.cls is ResultClass.OK
        assert r.guard.log == before  # no status read: checks=False
        assert (await r.step(s, "n3ds_t_s_ok")).result.reason is Reason.LATCH_SET  # a CONSOLE step still checks
        return ok()

    r = Rigged([sp("n3ds_t_s_safe", s_safe, Kind.SAFETY), sp("n3ds_t_s_ok", s_ok)], body)
    await r.run()
    safe_line = next(e for e in r.child_lines() if e["tool"] == "n3ds_t_s_safe")
    assert safe_line["console"] is False and safe_line["class"] == "OK"


# =====================================================================================================================
# 4. the transcript: one line per tool call with parent_call and step, the HMAC chain intact; the rest of the step's life
# =====================================================================================================================
async def test_one_line_per_tool_call_with_parent_call_and_step(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_ok", i=0)
        await r.step(s, "n3ds_t_s_ok", i=1, call=0)
        await r.step(s, "n3ds_t_s_ok", i=1, call=1)  # a step with two tool calls (pull)
        await r.step(s, "n3ds_t_s_refuse", i=2, final=True)
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_s_refuse", s_refuse)], body)
    parent = await r.run()
    lines = r.child_lines()
    assert len(lines) == 4 and r.entries[-1] is parent and len(r.entries) == 5  # steps first, the parent's line last
    assert "parent_call" not in parent and "step" not in parent
    assert {e["parent_call"] for e in lines} == {parent["call_id"]}
    assert len({e["call_id"] for e in lines} | {parent["call_id"]}) == 5  # every call has its own id
    assert [e["step"] for e in lines] == [
        {"run": "run-1", "index": 0, "id": "s0", "call": 0, "final": False},
        {"run": "run-1", "index": 1, "id": "s1", "call": 0, "final": False},
        {"run": "run-1", "index": 1, "id": "s1", "call": 1, "final": False},
        {"run": "run-1", "index": 2, "id": "s2", "call": 0, "final": True},
    ]
    assert [r_.call_id for r_ in r.outcomes] == [e["call_id"] for e in lines]
    assert [(o.record_failed, o.cancelled) for o in r.outcomes] == [(False, False)] * 4


async def test_the_hmac_chain_of_a_real_run_store_stays_intact_across_step_lines(isolated_env: Any) -> None:
    from threeds_mcp.config import state_dir

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_press", acts=True)
        await r.step(s, "n3ds_t_s_ok")
        await r.step(s, "n3ds_t_s_refuse")
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_s_press", s_press), sp("n3ds_t_s_refuse", s_refuse)], body)
    store = RunStore(state_dir(), FakeClock(), inflight=lambda: r.gate.in_flight)
    r.h.rig.console.run = store
    info = store.start("steps")
    await r.h.text("n3ds_t_parent")
    r.gate.lock.release()
    integrity = store.integrity()
    assert integrity["ok"] and integrity["chain_ok"] and integrity["verified"] >= 4 and not integrity["gaps"], integrity
    lines = [json.loads(x) for x in next(Path(info.folder).glob("*.jsonl")).read_text().splitlines() if x.strip()]
    mine = [x for x in lines if x.get("tool", "").startswith("n3ds_t_")]
    assert [x["tool"] for x in mine] == ["n3ds_t_s_press", "n3ds_t_s_ok", "n3ds_t_s_refuse", "n3ds_t_parent"]
    assert [("parent_call" in x) for x in mine] == [True, True, True, False]
    assert mine[0]["parent_call"] == mine[3]["call_id"] and mine[0]["step"]["index"] == 0 and mine[0]["sent_ms"]
    assert all("_hmac" in x and "_prev" in x for x in mine)


async def test_an_ok_step_tells_the_link_watch_and_other_classes_do_not(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        healthy: list[str] = []
        r.gate.link.healthy = healthy.append  # type: ignore[method-assign]
        await r.step(s, "n3ds_t_s_ok")
        await r.step(s, "n3ds_t_s_fail")
        await r.step(s, "n3ds_t_s_refuse")
        assert healthy == ["n3ds_t_s_ok"]
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok), sp("n3ds_t_s_fail", s_fail), sp("n3ds_t_s_refuse", s_refuse)], body)
    await r.run()


async def test_a_step_that_ends_ok_clears_a_health_debt_exactly_as_a_direct_call_does(isolated_env: Any) -> None:
    async def n3ds_ir_health(session: GateSession) -> ToolResult:
        return ok("healthy")

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        r.gate.link.lost("the link dropped")
        assert (await r.step(s, "n3ds_t_s_press")).result.reason is Reason.HEALTH_DUE  # input is held back until health
        assert (await r.step(s, "n3ds_ir_health")).result.cls is ResultClass.OK
        assert r.gate.link.due == ""
        assert (await r.step(s, "n3ds_t_s_press")).result.cls is ResultClass.OK
        return ok()

    r = Rigged([sp("n3ds_t_s_press", s_press), sp("n3ds_ir_health", n3ds_ir_health)], body)
    assert line_kind(await r.run()) == ("OK", "")


async def test_a_step_runs_under_its_own_deadline_and_the_parent_goes_on(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_hang")
        assert (out.result.cls, out.result.reason) == (ResultClass.FAILED, Reason.DEADLINE)  # no play: the state is known
        assert (await r.step(s, "n3ds_t_s_ok")).result.cls is ResultClass.OK
        return ok()

    r = Rigged([sp("n3ds_t_s_hang", s_hang, budget=ToolBudget(0.1, 0.5)), sp("n3ds_t_s_ok", s_ok)], body)
    line = await r.run()
    assert line_kind(line) == ("FAILED", "deadline")  # never better than its worst step
    assert line_kind(r.child_lines()[0]) == ("FAILED", "deadline") and r.guard.latch_calls == []


async def test_steps_do_not_count_as_in_flight_and_the_parent_does(isolated_env: Any) -> None:
    seen: list[int] = []

    async def s_count(session: GateSession) -> ToolResult:
        seen.append(r.gate.in_flight)
        return ok()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        seen.append(r.gate.in_flight)
        await r.step(s, "n3ds_t_s_count")
        return ok()

    r = Rigged([sp("n3ds_t_s_count", s_count)], body)
    await r.run()
    assert seen == [1, 1] and r.gate.in_flight == 0


async def test_the_unconfirmed_halt_rule_applies_to_a_step(isolated_env: Any) -> None:
    async def s_halt(session: GateSession) -> ToolResult:
        session._gate.console.gdb.unconfirmed_halts += 1  # a cancel inside a halt cannot raise: the client counts it
        session._gate.console.gdb.unconfirmed_halt = "a halt was not confirmed as resumed"
        return ok("fine")

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_halt")
        assert (out.result.cls, out.result.reason) == (ResultClass.UNKNOWN, Reason.INTERNAL)
        return out.result

    r = Rigged([sp("n3ds_t_s_halt", s_halt)], body)
    line = await r.run()
    assert line_kind(line)[0] == "UNKNOWN" and len(r.guard.latch_calls) == 1  # one latch for the child; the parent's is the same
    assert line_kind(r.child_lines()[0])[0] == "UNKNOWN"


async def test_a_step_is_never_retried(isolated_env: Any) -> None:
    runs: list[int] = []

    async def s_once(session: GateSession) -> ToolResult:
        runs.append(1)
        raise ZeroDivisionError

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_once")
        assert out.result.reason is Reason.INTERNAL and not out.cancelled
        return out.result

    r = Rigged([sp("n3ds_t_s_once", s_once)], body)
    await r.run()
    assert runs == [1] and len(r.child_lines()) == 1
    assert r.guard.plays == [] and r.h.rig.neutral_calls == []  # run_step adds no packet, no input and no read of its own


async def test_a_machine_lock_touch_before_and_after_each_step(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        touches: list[int] = []
        real = r.gate.lock.touch
        r.gate.lock.touch = lambda: (touches.append(1), real())[1]  # type: ignore[method-assign]
        await r.step(s, "n3ds_t_s_ok")
        assert len(touches) >= 2
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    await r.run()


# =====================================================================================================================
# 5. the observer at fence pass
# =====================================================================================================================
async def test_the_observer_sees_every_gated_call_at_fence_pass_with_its_id_and_kind(isolated_env: Any) -> None:
    seen: list[tuple[str, Kind, str]] = []

    async def n3ds_t_stopish(session: GateSession) -> ToolResult:
        return ok()

    r = Rigged([sp("n3ds_t_stopish", n3ds_t_stopish, Kind.SAFETY), sp("n3ds_t_s_ok", s_ok)], lambda *_: _noop())
    remove = r.gate.add_observer(lambda name, kind, call_id: seen.append((name, kind, call_id)))
    await r.h.call("n3ds_t_stopish")
    await r.run()
    assert [(n, k) for n, k, _ in seen] == [("n3ds_t_stopish", Kind.SAFETY), ("n3ds_t_parent", Kind.CONSOLE)]
    assert [c for _, _, c in seen] == [e["call_id"] for e in r.entries if e["tool"] in ("n3ds_t_stopish", "n3ds_t_parent")]
    remove()
    remove()  # idempotent
    await r.h.call("n3ds_t_stopish")
    assert len(seen) == 2


async def _noop() -> ToolResult:
    return ok()


async def test_steps_are_not_announced_to_the_observer(isolated_env: Any) -> None:
    seen: list[str] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        for _ in range(3):
            await r.step(s, "n3ds_t_s_ok")
        return ok()

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    r.gate.add_observer(lambda name, kind, call_id: seen.append(name))
    await r.run()
    assert seen == ["n3ds_t_parent"]


async def test_a_call_the_fence_refuses_is_not_observed(isolated_env: Any) -> None:
    seen: list[str] = []
    r = Rigged([sp("n3ds_t_s_ok", s_ok)], lambda *_: _noop(), fence_allow_all=False)
    r.gate.add_observer(lambda name, kind, call_id: seen.append(name))
    await r.run(reaches_end=False)
    assert seen == [] and r.parent_line()["reason"] == "fence_no_record"


async def test_the_observer_sees_a_call_refused_later_at_the_lock(isolated_env: Any) -> None:
    seen: list[str] = []
    r = Rigged([], lambda *_: _noop())
    r.gate.add_observer(lambda name, kind, call_id: seen.append(name))
    from threeds_mcp.server.machinelock import MachineLock

    other = MachineLock(r.gate.directory)
    assert other.acquire() is None  # another server holds the console lock
    try:
        await r.run(reaches_end=False)
    finally:
        other.release()
    assert r.parent_line()["reason"] == "lock_held" and seen == ["n3ds_t_parent"]


async def test_the_observer_sees_a_call_queued_on_the_mutex_before_it_runs(isolated_env: Any) -> None:
    seen: list[str] = []
    started, release = anyio.Event(), anyio.Event()
    r: Rigged

    async def body(rig: Rigged, s: GateSession) -> ToolResult:
        if len(rig.sessions) == 1:
            started.set()
            await release.wait()
        return ok()

    r = Rigged([], body)
    r.gate.add_observer(lambda name, kind, call_id: seen.append(call_id))
    async with anyio.create_task_group() as tg:
        tg.start_soon(r.h.call, "n3ds_t_parent")
        await started.wait()
        tg.start_soon(r.h.call, "n3ds_t_parent")
        with anyio.fail_after(5):
            while len(seen) < 2:
                await anyio.sleep(0.01)
        assert len(r.sessions) == 1 and len(r.entries) == 0  # the second call is queued, has not run, yet it is counted
        release.set()
    r.gate.lock.release()
    assert len(r.entries) == 2 and len(set(seen)) == 2


async def test_an_observer_that_raises_is_counted_logged_and_never_breaks_the_call(isolated_env: Any) -> None:
    seen: list[str] = []

    def bad(name: str, kind: Kind, call_id: str) -> None:
        raise RuntimeError("observer bug")

    r = Rigged([], lambda *_: _noop())
    r.gate.add_observer(bad)
    r.gate.add_observer(lambda name, kind, call_id: seen.append(name))
    assert r.gate.observer_faults == 0
    line = await r.run()
    assert line_kind(line) == ("OK", "") and seen == ["n3ds_t_parent"]  # the next observer still ran
    assert r.gate.observer_faults == 1  # the runner reads this as a taint: fail closed


# =====================================================================================================================
# 6. step_sent_state (review 2 B1): the whole table
# =====================================================================================================================
def test_step_sent_state_over_every_class_acts_played_marked() -> None:
    for cls, acts, played, marked in itertools.product(ResultClass, (False, True), (False, True), (False, True)):
        if cls is ResultClass.REFUSED:
            want = False  # a REFUSED child never sent state
        elif cls is ResultClass.FAILED:
            want = True  # FAILED means "something was sent", whatever the step's kind
        else:
            want = acts or played or marked  # OK and UNKNOWN: an A or I step, input played, or state marked
        assert step_sent_state(cls, acts=acts, played=played, marked=marked) is want, (cls, acts, played, marked)


def test_step_sent_state_named_cases() -> None:
    sent = step_sent_state
    assert sent(ResultClass.OK, acts=True, played=False, marked=False)  # an OK launch / return_to (vRun) or close (k)
    assert not sent(ResultClass.OK, acts=False, played=False, marked=False)  # processes, mark, a screenshot
    assert sent(ResultClass.OK, acts=False, played=True, marked=False)  # an O step that played input
    assert sent(ResultClass.OK, acts=False, played=False, marked=True)  # a step that called mark_state_sent
    assert sent(ResultClass.UNKNOWN, acts=True, played=False, marked=False)
    assert not sent(ResultClass.UNKNOWN, acts=False, played=False, marked=False)  # an unproven read
    assert sent(ResultClass.FAILED, acts=False, played=False, marked=False)
    assert not sent(ResultClass.REFUSED, acts=True, played=True, marked=True)


# =====================================================================================================================
# 7. absorb (PLAN 5.3 rule 1; review 2 B1, m3), on hand-built sessions
# =====================================================================================================================
async def _pair(isolated: Any = None) -> tuple[Rigged, GateSession, GateSession]:
    r = Rigged([sp("n3ds_t_s_ok", s_ok)], lambda *_: _noop())
    parent = GateSession(r.gate, r.parent_spec, ToolBudget.of(5.0))
    child = GateSession(r.gate, r.specs["n3ds_t_s_ok"], ToolBudget.of(5.0))
    child.call.tag = tag(3)
    return r, parent, child


async def test_absorb_ok_without_a_send_settles_and_marks_nothing(isolated_env: Any) -> None:
    _, parent, child = await _pair()
    parent.played = True
    parent.absorb(child, ok("x"), acts=False)
    assert not parent.state_sent and not parent.unsettled and parent.settled and "step 3 ended OK" in parent.settled_reason
    assert parent.at_boundary and (parent.worst_child, parent.worst_reason) == (ResultClass.OK, None)


async def test_absorb_b1_an_ok_acting_step_marks_the_parent_though_it_played_nothing(isolated_env: Any) -> None:
    _, parent, child = await _pair()
    assert not child.played and not child.state_sent
    parent.absorb(child, ok("vrun"), acts=True)
    assert parent.state_sent and not parent.played and not parent.unsettled


async def test_absorb_copies_played_and_state_sent_from_an_ok_child_and_settles(isolated_env: Any) -> None:
    _, parent, child = await _pair()
    child.played = True
    child.mark_state_sent()
    parent.absorb(child, ok("x"), acts=False)
    assert parent.played and parent.state_sent and parent.settled and not parent.unsettled  # never unsettled between steps


async def test_absorb_failed_always_marks_and_settles(isolated_env: Any) -> None:
    _, parent, child = await _pair()
    child.played = True
    parent.absorb(child, failed(Reason.PLAY_FAILED, "x"), acts=False)
    assert parent.state_sent and parent.played and not parent.unsettled
    assert (parent.worst_child, parent.worst_reason) == (ResultClass.FAILED, Reason.PLAY_FAILED)


async def test_absorb_refused_sends_nothing_and_copies_only_a_set_latch(isolated_env: Any) -> None:
    _, parent, child = await _pair()
    child.latch_seen = "someone latched"
    child.played = True  # impossible for a REFUSED child; it still must not count
    parent.absorb(child, refused(Reason.BAD_ARGUMENT, "x"), acts=True)
    assert not parent.state_sent and not parent.played and parent.latch_seen is None and not parent.settled
    parent.absorb(child, refused(Reason.LATCH_SET, "x"), acts=True)
    assert parent.latch_seen == "someone latched" and not parent.state_sent and not parent.latched
    assert (parent.worst_child, parent.worst_reason) == (ResultClass.REFUSED, Reason.BAD_ARGUMENT)  # a tie keeps the first
    assert parent.at_boundary


async def test_absorb_unknown_copies_the_latch_and_play_and_clears_the_previous_settle(isolated_env: Any) -> None:
    """Review 2 m3: the previous step's settle must not stand over an unproven step."""
    _, parent, child = await _pair()
    parent.played = True
    parent.settle("step 2 ended OK")
    assert parent.settled and not parent.unsettled
    child.played, child.latched, child.latch_seen, child.latch_error = True, True, "child latched", "disk"
    child.mark_effect_pending("an effect", R)
    parent.absorb(child, Refused_to_unknown(), acts=False)
    assert parent.latched and parent.latch_seen == "child latched" and parent.latch_error == "disk"
    assert parent.played and not parent.settled and parent.unsettled
    assert parent.effect_pending is None  # the child's mark never leaks
    assert parent.state_sent  # played: B1 holds for UNKNOWN too


def Refused_to_unknown() -> ToolResult:
    from threeds_mcp.server.results import unknown

    return unknown(Reason.PLAY_FAILED, "gone")


async def test_absorb_unknown_of_a_pure_read_does_not_mark_state(isolated_env: Any) -> None:
    from threeds_mcp.server.results import unknown

    _, parent, child = await _pair()
    parent.absorb(child, unknown(Reason.DEADLINE, "x"), acts=False)
    assert not parent.state_sent and not parent.played and parent.worst_child is ResultClass.UNKNOWN
    parent.absorb(child, unknown(Reason.DEADLINE, "x"), acts=True)
    assert parent.state_sent


async def test_absorb_keeps_the_worst_class_with_its_reason(isolated_env: Any) -> None:
    from threeds_mcp.server.results import unknown

    _, parent, child = await _pair()
    for result, want in (
        (ok(), (ResultClass.OK, None)),
        (refused(Reason.BUSY), (ResultClass.REFUSED, Reason.BUSY)),
        (failed(Reason.PLAY_FAILED), (ResultClass.FAILED, Reason.PLAY_FAILED)),
        (refused(Reason.LEASE_SHORT), (ResultClass.FAILED, Reason.PLAY_FAILED)),  # lower: ignored
        (failed(Reason.DEADLINE), (ResultClass.FAILED, Reason.PLAY_FAILED)),  # a tie keeps the first
        (unknown(Reason.GUARD_LOST), (ResultClass.UNKNOWN, Reason.GUARD_LOST)),
        (failed(Reason.DEADLINE), (ResultClass.UNKNOWN, Reason.GUARD_LOST)),
    ):
        parent.absorb(child, result, acts=False)
        assert (parent.worst_child, parent.worst_reason) == want


def test_a_session_that_is_not_a_recipe_parent_has_the_inert_defaults() -> None:
    bare = GateSession.__new__(GateSession)  # hand-built sessions (older tests) see the class-level defaults
    assert (bare.step_token, bare.at_boundary, bare.worst_child, bare.worst_reason) == (None, False, None, None)


# =====================================================================================================================
# 8. B3: each child exit class equals the same tool through Gate.run
# =====================================================================================================================
async def b_ok(s: GateSession) -> ToolResult:
    return ok("x")


async def b_failed(s: GateSession) -> ToolResult:
    return failed(Reason.PLAY_FAILED, "x")


async def b_refused(s: GateSession) -> ToolResult:
    return refused(Reason.BAD_ARGUMENT, "x")


async def b_raised_refused(s: GateSession) -> ToolResult:
    raise Refused(Reason.BAD_ARGUMENT, "x")


async def b_raised_unknown(s: GateSession) -> ToolResult:
    raise Unknown(Reason.PLAY_FAILED, "x")


async def b_unexpected(s: GateSession) -> ToolResult:
    raise ZeroDivisionError


async def b_gdb_error(s: GateSession) -> ToolResult:
    raise GdbError("link dropped", Reason.GDB_UNAVAILABLE)


async def b_halt_expired(s: GateSession) -> ToolResult:
    raise HaltExpired(1.0, False)


async def b_play_ok(s: GateSession) -> ToolResult:
    await s.play(PRESS)
    return ok("x")


async def b_play_lost(s: GateSession) -> ToolResult:
    s._gate.console.guard.lose_next_play = True
    await s.play(PRESS)
    return ok("x")


async def b_play_then_refused(s: GateSession) -> ToolResult:
    await s.play(PRESS)
    raise Refused(Reason.BAD_ARGUMENT, "late")


async def b_play_then_failed(s: GateSession) -> ToolResult:
    await s.play(PRESS)
    return failed(Reason.PLAY_FAILED, "x")


async def b_sent_then_refused(s: GateSession) -> ToolResult:
    s.mark_state_sent()
    return refused(Reason.BAD_ARGUMENT, "late")


async def b_sent_then_raised(s: GateSession) -> ToolResult:
    s.mark_state_sent()
    raise Refused(Reason.BAD_ARGUMENT, "late")


async def b_mark_then_ok(s: GateSession) -> ToolResult:
    s.mark_effect_pending("effect", R)
    return ok("x")


async def b_hang(s: GateSession) -> ToolResult:
    await anyio.sleep_forever()
    raise AssertionError


async def b_play_then_hang(s: GateSession) -> ToolResult:
    await s.play(PRESS)
    await anyio.sleep_forever()
    raise AssertionError


async def b_mark_then_hang(s: GateSession) -> ToolResult:
    s.mark_effect_pending("effect", R)
    await anyio.sleep_forever()
    raise AssertionError


async def b_halt(s: GateSession) -> ToolResult:
    s._gate.console.gdb.unconfirmed_halts += 1
    return ok("x")


async def b_record_error(s: GateSession) -> ToolResult:
    raise RecordError("disk full")


def _latch(h: Any) -> None:
    h.rig.guard.latch_reason = "someone latched"


def _lease_short(h: Any) -> None:
    h.rig.guard.lease_s = 1.0


def _unreachable(h: Any) -> None:
    h.rig.guard.reachable = False


def _gdb_off(h: Any) -> None:
    h.rig.gdb.check_result = LumaCheck(False, "", False, "no stub")


def _health_due(h: Any) -> None:
    h.gate.link.lost("the link dropped")


TIGHT = ToolBudget(0.15, 0.5)
# name -> (body, options): options are the spec's budget / needs_gdb and a prep(harness) that sets the fakes' state first
BEHAVIOURS: dict[str, tuple[Any, dict[str, Any]]] = {
    "ok": (b_ok, {}),
    "failed": (b_failed, {}),
    "refused": (b_refused, {}),
    "raised_refused": (b_raised_refused, {}),
    "raised_unknown": (b_raised_unknown, {}),
    "unexpected": (b_unexpected, {}),
    "gdb_error": (b_gdb_error, {}),
    "halt_expired": (b_halt_expired, {}),
    "play_ok": (b_play_ok, {}),
    "play_lost": (b_play_lost, {}),
    "play_then_refused": (b_play_then_refused, {}),
    "play_then_failed": (b_play_then_failed, {}),
    "sent_then_refused": (b_sent_then_refused, {}),
    "sent_then_raised": (b_sent_then_raised, {}),
    "mark_then_ok": (b_mark_then_ok, {}),
    "deadline": (b_hang, {"budget": TIGHT}),
    "deadline_after_play": (b_play_then_hang, {"budget": TIGHT}),
    "deadline_marked": (b_mark_then_hang, {"budget": TIGHT}),
    "unconfirmed_halt": (b_halt, {}),
    "record_error": (b_record_error, {}),
    "latched": (b_ok, {"prep": _latch}),
    "lease_short": (b_ok, {"prep": _lease_short}),
    "guard_unreachable": (b_ok, {"prep": _unreachable}),
    "gdb_off": (b_ok, {"prep": _gdb_off, "needs_gdb": True}),
    "health_due": (b_play_ok, {"prep": _health_due}),
}


def side_effects(h: Any) -> tuple[int, int, int, int, bool]:
    g = h.rig.guard
    return len(g.plays), g.aborts, len(g.latch_calls), len(h.rig.neutral_calls), g.latch_reason is not None


def spec_b(opts: dict[str, Any], fn: Any) -> ToolSpec:
    return ToolSpec("n3ds_t_b", fn, Kind.CONSOLE, "", opts.get("budget", ToolBudget.of(5.0)), needs_gdb=opts.get("needs_gdb", False))


@pytest.mark.parametrize("name", list(BEHAVIOURS))
async def test_a_step_ends_in_the_class_the_same_tool_gets_through_gate_run(isolated_env: Any, name: str) -> None:
    fn, opts = BEHAVIOURS[name]
    prep = opts.get("prep")
    direct_h = build(specs=[spec_b(opts, fn)])
    if prep:
        prep(direct_h)
    await direct_h.text("n3ds_t_b")
    direct = direct_h.rig.run.entries[-1]
    direct_side = side_effects(direct_h)
    direct_h.gate.lock.release()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        if prep:
            prep(r.h)  # inside the parent's call: it has passed its own checks, the step meets the state
        return (await r.step(s, "n3ds_t_b")).result  # a runner that stops at the step and returns its result

    r = Rigged([spec_b(opts, fn)], body)
    parent = await r.run()
    (child,) = r.child_lines()
    want = line_kind(direct)
    assert line_kind(child) == want, (name, child, direct)
    assert bool(child["latch"]) is bool(direct["latch"]), name
    assert (r.outcomes[0].result.cls.value, r.outcomes[0].result.reason.value if r.outcomes[0].result.reason else "") == want
    assert line_kind(parent) == want, (name, parent, direct)  # and the parent that returns it ends the same way
    assert side_effects(r.h) == direct_side, name  # the same plays, aborts, latch writes and direct neutrals; none extra
    assert child.get("neutral") == direct.get("neutral")


async def test_a_cancel_inside_a_child_leaves_the_line_a_direct_cancel_leaves(isolated_env: Any) -> None:
    for tool_body, until in ((b_hang, None), (b_play_then_hang, "playing")):
        direct_h = build(specs=[spec_b({}, tool_body)])
        direct_h.rig.guard.hang = anyio.Event() if until else None
        try:
            async with anyio.create_task_group() as tg:
                tg.start_soon(direct_h.call, "n3ds_t_b")
                with anyio.fail_after(5):
                    while not (direct_h.rig.guard.playing if until else direct_h.gate.busy):
                        await anyio.sleep(0.01)
                tg.cancel_scope.cancel()
        finally:
            direct_h.gate.lock.release()
        direct = direct_h.rig.run.entries[-1]

        reached = anyio.Event()

        async def body(r: Rigged, s: GateSession) -> ToolResult:
            reached.set()
            return (await r.step(s, "n3ds_t_b")).result

        r = Rigged([spec_b({}, tool_body)], body)
        r.guard.hang = anyio.Event() if until else None
        await run_cancelled(r, reached, until=(lambda: r.guard.playing) if until else (lambda: len(r.child_lines()) == 0 and r.gate.busy))
        child = r.child_lines()[0]
        assert line_kind(child) == line_kind(direct) and bool(child["latch"]) is bool(direct["latch"]), (tool_body.__name__, child, direct)
        assert child.get("neutral") == direct.get("neutral")


# =====================================================================================================================
# 9. the parent is never better than its worst step (rule 3), raised inside _classified before the latch check (m3)
# =====================================================================================================================
async def s_play_then_unknown(session: GateSession) -> ToolResult:
    SENDS.append("press")
    await session.play(PRESS)
    raise Unknown(Reason.PLAY_FAILED, "gone after the press")


async def own_exit(r: Rigged, s: GateSession, how: str) -> ToolResult:
    """The parent's own way to end after its steps: what ``_classify`` is asked to classify."""
    match how:
        case "ok":
            return ok("the runner is happy")
        case "refused":
            return refused(Reason.BAD_ARGUMENT, "the runner stops")
        case "failed":
            return failed(Reason.DEADLINE, "the runner's own")
        case "unknown":
            raise Unknown(Reason.GUARD_LOST, "the runner's own")
        case "raised_refused":
            raise Refused(Reason.BAD_ARGUMENT, "the runner stops")
        case "unexpected":
            raise ZeroDivisionError
        case "gdb_error":
            raise GdbError("link dropped", Reason.GDB_UNAVAILABLE)
        case "deadline":
            await anyio.sleep_forever()
    raise AssertionError(how)


EXITS = ("ok", "refused", "failed", "unknown", "raised_refused", "unexpected", "gdb_error", "deadline")


@pytest.mark.parametrize("how", EXITS)
async def test_an_unknown_step_makes_every_exit_of_the_parent_unknown_and_latched_once(isolated_env: Any, how: str) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert (await r.step(s, "n3ds_t_s_unknown")).result.cls is ResultClass.UNKNOWN
        return await own_exit(r, s, how)

    r = Rigged([sp("n3ds_t_s_unknown", s_unknown)], body, parent_budget=ToolBudget(0.3, 1.0))
    line = await r.run(reaches_end=False)
    want = Reason.GUARD_LOST if how == "unknown" else Reason.PLAY_FAILED  # the parent's own UNKNOWN keeps its reason
    assert line_kind(line) == ("UNKNOWN", want.value), (how, line)
    assert len(r.guard.latch_calls) == 1 and line["latch"]  # the child's latch; never a second one


@pytest.mark.parametrize("how, want", [
    ("ok", ("FAILED", "play_failed")), ("refused", ("FAILED", "bad_argument")), ("failed", ("FAILED", "deadline")),
    ("raised_refused", ("FAILED", "bad_argument")), ("unexpected", ("FAILED", "internal")), ("deadline", ("FAILED", "deadline")),
    ("unknown", ("UNKNOWN", "guard_lost")),
])  # fmt: skip
async def test_a_failed_step_makes_an_ok_or_refused_exit_failed_and_never_better(isolated_env: Any, how: str, want: tuple[str, str]) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert (await r.step(s, "n3ds_t_s_fail")).result.cls is ResultClass.FAILED
        return await own_exit(r, s, how)

    r = Rigged([sp("n3ds_t_s_fail", s_fail)], body, parent_budget=ToolBudget(0.3, 1.0))
    line = await r.run(reaches_end=False)
    assert line_kind(line) == want, (how, line)
    assert (r.guard.latch_calls != []) is (want[0] == "UNKNOWN")  # FAILED never latches


async def test_a_refused_step_alone_does_not_lower_a_good_parent_nor_raise_it(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert (await r.step(s, "n3ds_t_s_refuse")).result.cls is ResultClass.REFUSED
        return ok("fine")

    r = Rigged([sp("n3ds_t_s_refuse", s_refuse)], body)
    assert line_kind(await r.run()) == ("OK", "") and r.guard.latch_calls == []


async def test_a_call_with_no_step_is_classified_exactly_as_before(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert (s.worst_child, s.worst_reason, s.at_boundary) == (None, None, False)
        return refused(Reason.BAD_ARGUMENT, "late")

    r = Rigged([], body)
    assert line_kind(await r.run()) == ("REFUSED", "bad_argument")


async def test_the_raise_to_unknown_latches_inside_classified_before_the_latch_check(isolated_env: Any) -> None:
    """Review 2 m3. A child whose UNKNOWN was not latched (a hand-built one) makes a returned OK an UNKNOWN that is latched:
    the raise sits before ``_classified``'s "a returned UNKNOWN latches" check, so the latch is written once, by the gate."""
    from threeds_mcp.server.results import unknown

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        child = GateSession(r.gate, r.specs["n3ds_t_s_ok"], ToolBudget.of(5.0))
        child.call.tag = tag(0)
        s.settle("an earlier step")
        s.absorb(child, unknown(Reason.PLAY_FAILED, "x"), acts=False)
        assert not s.latched and not s.settled  # the UNKNOWN child cleared the settle explicitly
        return ok("the runner thinks it is fine")

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    line = await r.run()
    assert line_kind(line) == ("UNKNOWN", "play_failed") and line["latch"]
    assert len(r.guard.latch_calls) == 1 and "n3ds_t_parent" in r.guard.latch_calls[0]
    assert r.sessions[0].latched  # `_finish` asserts this for any UNKNOWN of a call with an UNKNOWN step


@pytest.mark.parametrize("how", ["refused", "deadline", "unexpected", "failed"])
async def test_an_unlatched_unknown_step_latches_on_the_other_exits_too(isolated_env: Any, how: str) -> None:
    from threeds_mcp.server.results import unknown

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        child = GateSession(r.gate, r.specs["n3ds_t_s_ok"], ToolBudget.of(5.0))
        s.absorb(child, unknown(Reason.PLAY_FAILED, "x"), acts=False)
        return await own_exit(r, s, how)

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body, parent_budget=ToolBudget(0.2, 1.0))
    line = await r.run(reaches_end=False)
    assert line_kind(line) == ("UNKNOWN", "play_failed") and line["latch"] and len(r.guard.latch_calls) == 1


async def test_between_steps_the_parent_is_never_unsettled_after_ok_or_failed_steps(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        for name in ("n3ds_t_s_press", "n3ds_t_s_press", "n3ds_t_s_fail", "n3ds_t_s_press"):
            await r.step(s, name, acts=True)
            assert s.played and s.settled and not s.unsettled and s.at_boundary
        return ok()

    r = Rigged([sp("n3ds_t_s_press", s_press), sp("n3ds_t_s_fail", s_fail)], body)
    await r.run()


async def test_an_unknown_step_after_a_press_leaves_the_parent_unsettled_and_the_previous_settle_cleared(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_press", acts=True)
        assert s.settled
        out = await r.step(s, "n3ds_t_s_pu", acts=True)
        assert out.result.cls is ResultClass.UNKNOWN
        assert s.latched and s.unsettled and s.played and s.latch_seen
        return out.result

    r = Rigged([sp("n3ds_t_s_press", s_press), sp("n3ds_t_s_pu", s_play_then_unknown)], body)
    line = await r.run()
    assert line_kind(line)[0] == "UNKNOWN" and len(r.guard.latch_calls) == 1


async def test_a_childs_effect_mark_never_leaks_into_the_parent(isolated_env: Any) -> None:
    async def s_marked(session: GateSession) -> ToolResult:
        session.mark_effect_pending("an effect", R)
        return ok("looks fine")

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_marked")
        assert (out.result.cls, out.result.reason) == (ResultClass.UNKNOWN, R)
        assert s.effect_pending is None and s.effect_reason is Reason.PROBE_MARKER_UNSURE
        return ok()

    r = Rigged([sp("n3ds_t_s_marked", s_marked)], body)
    line = await r.run()
    assert line_kind(line) == ("UNKNOWN", R.value) and len(r.guard.latch_calls) == 1


# =====================================================================================================================
# 10. B1 (review 2): the four boundary tests, with route V / K stubs that play no input and never call mark_state_sent
# =====================================================================================================================
async def test_b1_1_a_cancel_at_the_boundary_right_after_an_ok_launch_is_failed_cancelled(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_vrun", acts=True)  # launch: a vRun, no input, no mark
        assert out.result.cls is ResultClass.OK and not s.played  # no input was played...
        assert s.state_sent and s.at_boundary  # ...and absorb marked the parent all the same (B1's predicate)
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_vrun", s_vrun)], body)
    await run_cancelled(r, reached)
    assert SENDS == ["vRun"] and not r.sessions[0].played
    assert line_kind(r.parent_line()) == ("FAILED", "cancelled")  # not REFUSED: a vRun went out
    assert r.guard.latch_calls == [] and r.guard.aborts == 0 and not r.parent_line()["latch"]


async def test_b1_2_after_an_ok_close_then_a_log_held_stop_the_call_is_failed_with_that_reason(isolated_env: Any) -> None:
    held = Reason.BUSY  # stands in for LOG_HELD, which wiring adds to Reason

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_k", acts=True)  # close: a `k`, no input, no mark
        assert out.result.cls is ResultClass.OK and s.state_sent
        return refused(held, "a held log is not provably free")  # the runner stops: REFUSED LOG_HELD, returned

    r = Rigged([sp("n3ds_t_s_k", s_k)], body)
    line = await r.run()
    assert SENDS == ["k"]
    assert line_kind(line) == ("FAILED", held.value) and r.guard.latch_calls == []  # FAILED, never REFUSED, after the k


async def test_b1_3_after_an_ok_return_to_then_a_refused_step_the_call_is_failed_with_that_steps_reason(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        assert (await r.step(s, "n3ds_t_s_vrun", acts=True)).result.cls is ResultClass.OK  # return_to
        out = await r.step(s, "n3ds_t_s_refuse")
        assert out.result.cls is ResultClass.REFUSED
        return out.result  # the runner returns the REFUSED step's result

    r = Rigged([sp("n3ds_t_s_vrun", s_vrun), sp("n3ds_t_s_refuse", s_refuse)], body)
    text = await r.h.text("n3ds_t_parent")
    r.gate.lock.release()
    line = r.parent_line()
    assert line_kind(line) == ("FAILED", "bad_argument") and "after a state change was sent" in text
    assert not line["latch"] and r.guard.latch_calls == []


async def test_b1_4_after_only_reads_a_cancel_at_the_boundary_is_refused_cancelled_with_no_latch(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_read", acts=False)  # processes
        await r.step(s, "n3ds_t_s_read", acts=False)  # mark
        assert not s.state_sent and s.at_boundary and not s.unsettled
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_read", s_read)], body)
    await run_cancelled(r, reached)
    line = r.parent_line()
    assert line_kind(line) == ("REFUSED", "cancelled") and not line["latch"]
    assert r.guard.latch_calls == [] and r.guard.aborts == 0 and SENDS == []


async def test_b1_4b_the_same_reads_then_a_refused_stop_stays_refused(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_read")
        await r.step(s, "n3ds_t_s_read")
        return refused(Reason.BAD_ARGUMENT, "the runner stops")

    r = Rigged([sp("n3ds_t_s_read", s_read)], body)
    assert line_kind(await r.run()) == ("REFUSED", "bad_argument")


async def test_b1_the_predicate_is_what_decides_not_the_play_flag(isolated_env: Any) -> None:
    """The same stub tagged ``acts=False`` (an O step) leaves the parent unmarked: the tag, not the stub, carries B1."""
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_vrun", acts=False)
        assert not s.state_sent
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_vrun", s_vrun)], body)
    await run_cancelled(r, reached)
    assert line_kind(r.parent_line()) == ("REFUSED", "cancelled")


# =====================================================================================================================
# 11. cancels (PLAN 5.3 rule 2 and 5.2 point 8)
# =====================================================================================================================
async def test_a_cancel_at_a_boundary_after_a_press_is_failed_cancelled_without_a_second_abort(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_press", acts=True)
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_press", s_press)], body)
    await run_cancelled(r, reached)
    line = r.parent_line()
    assert line_kind(line) == ("FAILED", "cancelled") and not line["latch"]
    assert r.guard.aborts == 0 and r.guard.latch_calls == [] and r.h.rig.neutral_calls == []  # settled: no input to stop
    assert line_kind(r.child_lines()[0]) == ("OK", "")


async def test_a_cancel_inside_a_sleep_step_is_classified_by_what_the_call_sent(isolated_env: Any) -> None:
    """The runner keeps ``at_boundary`` true during a ``sleep`` step; the cancel finds the call at a boundary."""
    for press_first in (False, True):
        reached = anyio.Event()

        async def body(r: Rigged, s: GateSession, press_first: bool = press_first, reached: anyio.Event = reached) -> ToolResult:
            if press_first:
                await r.step(s, "n3ds_t_s_press", acts=True)
            s.at_boundary = True  # the sleep step
            reached.set()
            await anyio.sleep(30)
            return ok()

        r = Rigged([sp("n3ds_t_s_press", s_press)], body)
        await run_cancelled(r, reached)
        want = ("FAILED", "cancelled") if press_first else ("REFUSED", "cancelled")
        assert line_kind(r.parent_line()) == want and r.guard.latch_calls == []


async def test_without_at_boundary_a_cancel_of_a_body_that_ran_is_the_old_unknown(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([], body)
    await run_cancelled(r, reached)
    assert line_kind(r.parent_line()) == ("UNKNOWN", "cancelled") and len(r.guard.latch_calls) == 1  # unchanged for every other tool


async def test_a_boundary_cancel_before_the_first_step_is_refused(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        s.at_boundary = True  # the runner's preflight / taint check / record write: a boundary
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([], body)
    await run_cancelled(r, reached)
    assert line_kind(r.parent_line()) == ("REFUSED", "cancelled") and r.guard.latch_calls == []


async def test_a_boundary_cancel_after_a_failed_observation_is_failed_cancelled(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_fail")  # an O step that FAILED (a continued observation): FAILED means something was sent
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_fail", s_fail)], body)
    await run_cancelled(r, reached)
    assert line_kind(r.parent_line()) == ("FAILED", "cancelled")


async def test_a_boundary_cancel_after_an_unknown_step_is_unknown_and_latched_once(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_unknown")
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_unknown", s_unknown)], body)
    await run_cancelled(r, reached)
    assert line_kind(r.parent_line())[0] == "UNKNOWN" and len(r.guard.latch_calls) == 1


async def test_a_cancel_inside_a_child_leaves_both_lines_and_the_parent_unknown(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def s_wait(session: GateSession) -> ToolResult:
        reached.set()
        await anyio.sleep_forever()
        raise AssertionError

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        return (await r.step(s, "n3ds_t_s_wait")).result

    r = Rigged([sp("n3ds_t_s_wait", s_wait)], body)
    await run_cancelled(r, reached)
    child, parent = r.child_lines()[0], r.parent_line()
    assert line_kind(child) == ("UNKNOWN", "cancelled") and line_kind(parent) == ("UNKNOWN", "cancelled")
    assert child["parent_call"] == parent["call_id"] and r.entries[-1] is parent  # the child's line first, the parent's last
    assert len(r.guard.latch_calls) == 1  # one latch for both


async def test_a_cancel_inside_a_playing_child_stops_the_input_and_nothing_latches_when_the_abort_is_acknowledged(isolated_env: Any) -> None:
    reached = anyio.Event()

    async def s_press_wait(session: GateSession) -> ToolResult:
        reached.set()
        await session.play(PRESS)
        return ok()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        return (await r.step(s, "n3ds_t_s_pw", acts=True)).result

    r = Rigged([sp("n3ds_t_s_pw", s_press_wait)], body)
    r.guard.hang = anyio.Event()
    await run_cancelled(r, reached, until=lambda: r.guard.playing)
    child, parent = r.child_lines()[0], r.parent_line()
    assert line_kind(child) == ("FAILED", "cancelled") and line_kind(parent) == ("FAILED", "cancelled")
    assert r.guard.aborts >= 1  # the child's own stop; a second one by the parent is harmless
    assert not parent["latch"] and r.guard.latch_calls == []  # no lock on cancel (mcp-307): the abort was acknowledged


# =====================================================================================================================
# 12. the parent's deadline
# =====================================================================================================================
class StopSpy:
    def __init__(self, gate: Any) -> None:
        self.calls: list[str] = []
        real = gate._stop_input

        async def spy(session: GateSession, why: str, *, latch_when_acknowledged: bool) -> None:
            self.calls.append(why)
            await real(session, why, latch_when_acknowledged=latch_when_acknowledged)

        gate._stop_input = spy


async def test_the_parents_deadline_after_ok_steps_is_failed_deadline_and_stops_no_input(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_press", acts=True)
        await r.step(s, "n3ds_t_s_read")
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_press", s_press), sp("n3ds_t_s_read", s_read)], body, parent_budget=ToolBudget(0.3, 1.0))
    spy = StopSpy(r.gate)
    line = await r.run(reaches_end=False)
    assert line_kind(line) == ("FAILED", "deadline") and not line["latch"]
    assert spy.calls == [] and r.guard.aborts == 0 and r.guard.latch_calls == []  # the parent is settled: nothing to stop


async def test_the_parents_deadline_after_an_unknown_step_is_unknown_with_one_latch(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_unknown")
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_unknown", s_unknown)], body, parent_budget=ToolBudget(0.3, 1.0))
    line = await r.run(reaches_end=False)
    assert line_kind(line) == ("UNKNOWN", "play_failed") and len(r.guard.latch_calls) == 1


async def test_the_parents_deadline_after_a_play_then_unknown_step_stops_input_once_and_latches_once(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_pu", acts=True)
        await anyio.sleep_forever()
        raise AssertionError

    r = Rigged([sp("n3ds_t_s_pu", s_play_then_unknown)], body, parent_budget=ToolBudget(0.3, 1.0))
    spy = StopSpy(r.gate)
    line = await r.run(reaches_end=False)
    assert line_kind(line)[0] == "UNKNOWN" and len(r.guard.latch_calls) == 1
    assert spy.calls == ["its deadline"]  # the parent is unsettled after an unproven play: its deadline stops the input


async def test_the_parents_deadline_inside_a_child_cancels_the_child_and_the_call_is_unknown(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        return (await r.step(s, "n3ds_t_s_hang")).result

    r = Rigged([sp("n3ds_t_s_hang", s_hang, budget=ToolBudget(5.0, 7.0))], body, parent_budget=ToolBudget(0.3, 1.0))
    line = await r.run(reaches_end=False)
    assert line_kind(r.child_lines()[0]) == ("UNKNOWN", "cancelled")  # cut off mid-body: it may be half done
    assert line_kind(line) == ("UNKNOWN", "cancelled") and len(r.guard.latch_calls) == 1


# =====================================================================================================================
# 13. the step's line cannot be written (review m20)
# =====================================================================================================================
async def test_a_step_whose_line_fails_latches_is_flagged_and_makes_the_call_unknown(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        real = r.h.rig.run.record

        def record(entry: Any) -> None:
            if entry.get("tool") == "n3ds_t_s_ok":
                raise RecordError("disk full")
            real(entry)

        r.h.rig.run.record = record  # type: ignore[method-assign]
        out = await r.step(s, "n3ds_t_s_ok")
        assert out.record_failed and out.result.cls is ResultClass.OK  # as recorded: the class it ended with, its latch named
        assert out.result.latch and "transcript write failed" in out.result.latch
        assert s.worst_child is ResultClass.UNKNOWN and s.latched  # the parent counts it UNKNOWN (fail closed)
        return ok("the runner would stop at once; if it did not, the gate still says UNKNOWN")

    r = Rigged([sp("n3ds_t_s_ok", s_ok)], body)
    line = await r.run()
    assert line_kind(line)[0] == "UNKNOWN" and len(r.guard.latch_calls) == 1 and "transcript write failed" in r.guard.latch_calls[0]
    assert [o.record_failed for o in r.outcomes] == [True]


async def test_the_other_steps_are_not_flagged_when_one_line_fails(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        a = await r.step(s, "n3ds_t_s_read")
        assert not a.record_failed
        return ok()

    r = Rigged([sp("n3ds_t_s_read", s_read)], body)
    assert line_kind(await r.run()) == ("OK", "")


# =====================================================================================================================
# 14. the derived overhead and the moved constants (PLAN 5.3 rule 5, review 2 m1)
# =====================================================================================================================
def test_the_childs_worst_cleanup_is_inside_the_derived_step_overhead() -> None:
    """Review of K7-2a, ruling 1: the sum a step's overhead must cover, over K7-1's constants."""
    d = deadlines
    assert (d.RECIPE_RECORD_BOUND_S, d.RECIPE_HOST_S) == (1.0, 1.0)
    worst_child_cleanup = d.ABORT_ACK_S + 2 * d.CLEANUP_TIMEOUT_S + d.RECORD_BOUND_S
    assert worst_child_cleanup == 7.5 and d.RECIPE_STEP_OVERHEAD_S >= worst_child_cleanup + d.RECIPE_RECORD_BOUND_S + d.RECIPE_HOST_S


def test_each_overrun_equals_the_constants_it_is_named_for() -> None:
    """Review 2 m1. Lane RF's ``StepType.overrun_s`` must equal these sums; the constants they are built from are pinned here."""
    assert RESUME_PROOF_LIMIT_S + CLEANUP_BOUND_S == 11.0  # the GDB step types: the shielded resume proof + the checked detach
    assert SHIELD_MARGIN_S + CLEANUP_LIMIT_S == 4.0  # the screen step types: the macro's critical section + the shot's delete


async def test_a_childs_worst_shielded_cleanup_fits_the_derived_bound(isolated_env: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The same arithmetic as PLAN 5.3 rule 5 at a scale a test can run: an abort nobody acknowledges, a direct neutral that
    hangs, a latch that hangs, then the line. From the child's deadline to its end must stay within
    ``ABORT_ACK + 2 x CLEANUP + RECORD`` of the patched constants (plus scheduling slack)."""
    ack, cleanup, record = 0.05, 0.2, 0.1
    monkeypatch.setattr(gate_module, "ABORT_ACK_S", ack)
    monkeypatch.setattr(gate_module, "CLEANUP_TIMEOUT_S", cleanup)
    monkeypatch.setattr(gate_module, "RECORD_BOUND_S", record)
    deadline = 0.15
    timings: list[float] = []

    async def hang_forever(*_: Any, **__: Any) -> Any:
        await anyio.sleep_forever()

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        r.guard.abort = hang_forever  # type: ignore[method-assign]
        r.guard.latch = hang_forever  # type: ignore[method-assign]
        r.h.rig.console.neutral = hang_forever  # type: ignore[assignment]
        s.console.neutral = hang_forever  # type: ignore[assignment]
        start = anyio.current_time()
        out = await r.step(s, "n3ds_t_s_pw")
        timings.append(anyio.current_time() - start - deadline)
        return out.result

    async def s_play_hang(session: GateSession) -> ToolResult:
        await session.play(PRESS)
        return ok()

    r = Rigged([sp("n3ds_t_s_pw", s_play_hang, budget=ToolBudget(deadline, 1.0))], body)
    r.guard.hang = anyio.Event()
    line = await r.run()
    assert line_kind(line) == ("UNKNOWN", "deadline")
    bound = ack + 2 * cleanup + record
    assert ack + 2 * cleanup - 0.05 <= timings[0] <= bound + 0.35, timings  # the hanging cleanups really ran, and none overran
    assert r.guard.pending, "the latch could not be asked, so latch-pending was written"


# =====================================================================================================================
# 15. E18 across steps, in miniature: seeded random sequences over fake step tools that log their sends
# =====================================================================================================================
FUZZ_TOOLS: dict[str, tuple[Any, bool]] = {  # name -> (fn, the step's kind is A or I)
    "read": (s_read, False), "vrun": (s_vrun, True), "k": (s_k, True), "press": (s_press, True),
    "fail": (s_fail, False), "refuse": (s_refuse, False), "unknown": (s_unknown, False),
}  # fmt: skip
SEVERITY = {"OK": 0, "REFUSED": 1, "FAILED": 2, "UNKNOWN": 3}


@pytest.mark.parametrize("seed", range(60))
async def test_e18_in_miniature_no_refused_call_after_a_send_and_never_better_than_the_worst_step(isolated_env: Any, seed: int) -> None:
    rng = random.Random(seed)
    names = rng.choices(list(FUZZ_TOOLS), weights=[4, 3, 2, 3, 2, 2, 1], k=rng.randint(1, 9))
    keep_going_after_failed = rng.random() < 0.5
    ran: list[str] = []
    classes: list[str] = []
    stopped_by: list[str] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        for name in names:
            out = await r.step(s, f"n3ds_t_{name}", acts=FUZZ_TOOLS[name][1])
            ran.append(name)
            classes.append(out.result.cls.value)
            if out.result.cls is ResultClass.UNKNOWN:
                return out.result  # an UNKNOWN step: no further step
            if out.result.cls is ResultClass.REFUSED:
                stopped_by.append("refused")
                return out.result
            if out.result.cls is ResultClass.FAILED and not keep_going_after_failed:
                return out.result
        return ok("done")

    r = Rigged([sp(f"n3ds_t_{n}", fn) for n, (fn, _) in FUZZ_TOOLS.items()], body)
    line = await r.run()
    got = line["class"]
    sent = bool(SENDS)  # the fakes' own log of state-changing sends: not the session's flags
    if "UNKNOWN" in classes:
        want = "UNKNOWN"
    elif "FAILED" in classes:
        want = "FAILED"
    elif stopped_by:
        want = "FAILED" if sent else "REFUSED"
    else:
        want = "OK"
    assert got == want, (seed, names, ran, classes, SENDS, line)
    if sent:
        assert got != "REFUSED", (seed, names, SENDS)  # E18: once a send is logged the call is never REFUSED
    assert SEVERITY[got] >= max(SEVERITY[c] for c in classes)  # never better than its worst step
    assert (len(r.guard.latch_calls) == 1) is (got == "UNKNOWN"), (seed, r.guard.latch_calls)
    if "UNKNOWN" in classes:
        assert ran[-1] == "unknown" and SENDS.count("unknown-send") == 1  # nothing ran after the UNKNOWN step


# =====================================================================================================================
# 16. v6 (review 4 B2): a link-back try (StepTag.retry -> absorb_try) and a runner-derived class (absorb_class)
# =====================================================================================================================
def test_step_tag_retry_defaults_to_false() -> None:
    assert StepTag("r", 0, "s", 0, False, True).retry is False
    assert tag(retry=True).retry is True


async def test_an_unknown_try_latches_and_the_parent_keeps_the_latch_info(isolated_env: Any) -> None:
    seen: list[tuple[bool, bool, bool]] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_unknown", acts=True, retry=True)
        assert out.result.cls is ResultClass.UNKNOWN
        seen.append((s.latched, s.state_sent, s.settled))
        return ok("the runner derives the class later")

    r = Rigged([sp("n3ds_t_s_unknown", s_unknown)], body)
    line = await r.run()
    assert len(r.guard.latch_calls) == 1, "the child's UNKNOWN latched, whatever the try's tag"
    assert seen == [(True, False, False)]  # latch info copied; state NOT marked sent; no settle
    assert line["class"] == "OK", line  # a try raises no worst_child: the runner derives the step's class (absorb_class) itself


async def test_a_try_never_marks_state_sent_even_when_it_acts_and_ends_ok(isolated_env: Any) -> None:
    seen: list[bool] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        out = await r.step(s, "n3ds_t_s_press", acts=True, retry=True)
        assert out.result.cls is ResultClass.OK
        seen.append(s.state_sent)
        assert s.worst_child is None and not s.played
        return ok()

    r = Rigged([sp("n3ds_t_s_press", s_press)], body)
    assert line_kind(await r.run()) == ("OK", "")
    assert seen == [False]


async def test_a_refused_latch_set_try_copies_latch_seen_only(isolated_env: Any) -> None:
    async def s_latch_set(session: GateSession) -> ToolResult:
        session.latch_seen = "seen"  # type: ignore[assignment]
        return refused(Reason.LATCH_SET, "latched")

    seen: list[Any] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        await r.step(s, "n3ds_t_s_latch_set", acts=True, retry=True)
        seen.append((s.latch_seen, s.state_sent, s.worst_child))
        return ok()

    r = Rigged([sp("n3ds_t_s_latch_set", s_latch_set)], body)
    await r.run()
    assert seen == [("seen", False, None)]


async def test_a_retry_step_is_absorbed_with_absorb_try_not_absorb(isolated_env: Any) -> None:
    """The same acting FAILED step: absorb (not a retry) marks state sent and raises worst_child; absorb_try does neither."""
    seen: dict[bool, tuple[bool, Any]] = {}

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        for retry in (False, True):
            await r.step(s, "n3ds_t_s_fail", acts=True, retry=retry)
            seen[retry] = (s.state_sent, s.worst_child)
            s.state_sent = False  # type: ignore[misc]
            s.worst_child = None
        return ok()

    r = Rigged([sp("n3ds_t_s_fail", s_fail)], body)
    await r.run()
    assert seen[False][0] is True and seen[False][1] is ResultClass.FAILED
    assert seen[True] == (False, None)


async def test_absorb_class_unknown_is_latched_by_rule_3_though_no_child_returned_unknown(isolated_env: Any) -> None:
    async def body(r: Rigged, s: GateSession) -> ToolResult:
        s.at_boundary = False
        s.absorb_class(ResultClass.UNKNOWN, Reason.PLAY_FAILED, acts=True)
        assert s.state_sent and s.at_boundary and s.worst_child is ResultClass.UNKNOWN
        return ok("the runner's own step class was UNKNOWN")

    r = Rigged([], body)
    line = await r.run()
    assert line_kind(line) == ("UNKNOWN", "play_failed")
    assert len(r.guard.latch_calls) == 1


@pytest.mark.parametrize(("cls", "acts", "state_sent", "settled"), [
    (ResultClass.OK, True, True, True), (ResultClass.OK, False, False, True),
    (ResultClass.FAILED, True, True, True), (ResultClass.FAILED, False, True, True),  # FAILED means something was sent, whatever the kind
    (ResultClass.REFUSED, True, False, None), (ResultClass.REFUSED, False, False, None),
])  # fmt: skip
async def test_absorb_class_follows_the_absorb_class_rules(isolated_env: Any, cls: ResultClass, acts: bool, state_sent: bool, settled: bool | None) -> None:
    got: list[tuple[bool, bool]] = []

    async def body(r: Rigged, s: GateSession) -> ToolResult:
        before = s.settled
        s.absorb_class(cls, Reason.BAD_ARGUMENT, acts=acts)
        got.append((s.state_sent, s.settled if settled is None else s.settled is True))
        assert not s.played  # the tries played no input
        assert s.settled == before if settled is None else s.settled is True
        return ok()

    r = Rigged([], body)
    await r.run()
    assert got[0][0] is state_sent
