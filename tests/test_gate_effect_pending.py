"""Phase 3 main-loop wiring: ``GateSession.mark_effect_pending`` / ``clear_effect_pending`` / ``time_left_s`` and
``ToolSpec.precheck`` (PLAN 3.4, 5, 7.1; review 2 B2 point 3). While a call is marked every exit but a cleared mark is
UNKNOWN + latch, and none of them sends or stops input."""

import anyio
import pytest

from tests.server_helpers import build
from threeds_mcp.gdb.client import GdbError
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, Refused, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio
MARK = "the marker may exist"


def spec(name, fn, budget=None, **kw):
    return ToolSpec(name, fn, Kind.CONSOLE, "", budget or ToolBudget.of(5.0), **kw)


def assert_latched_without_input(h, text, reason):
    assert text.startswith("LATCH SET") and f"UNKNOWN {reason}" in text, text
    assert h.rig.guard.latch_reason, "the latch was not written"
    assert h.rig.guard.aborts == 0 and h.rig.guard.plays == [] and h.rig.neutral_calls == []  # nothing stopped, nothing sent


async def test_a_deadline_with_a_mark_is_unknown_and_latches_and_stops_no_input(isolated_env):
    async def n3ds_t_marked(session):
        session.mark_effect_pending(MARK)
        await anyio.sleep_forever()

    h = build(specs=[spec("n3ds_t_marked", n3ds_t_marked, ToolBudget(0.1, 0.5))])
    text = await h.text("n3ds_t_marked")
    assert_latched_without_input(h, text, "probe_marker_unsure")
    assert MARK in text and "exceeded" in text


async def test_without_a_mark_the_same_deadline_is_a_plain_failed_deadline(isolated_env):
    async def n3ds_t_slow(session):
        await anyio.sleep_forever()

    h = build(specs=[spec("n3ds_t_slow", n3ds_t_slow, ToolBudget(0.1, 0.5))])
    text = await h.text("n3ds_t_slow")
    assert "FAILED deadline" in text and not text.startswith("LATCH SET") and h.rig.guard.latch_reason is None


async def test_an_unexpected_error_with_a_mark_is_unknown_and_latches(isolated_env):
    async def n3ds_t_bug(session):
        session.mark_effect_pending(MARK)
        raise ZeroDivisionError

    h = build(specs=[spec("n3ds_t_bug", n3ds_t_bug)])
    text = await h.text("n3ds_t_bug")
    assert_latched_without_input(h, text, "probe_marker_unsure")  # review m1: PLAN 3.4's reason, the original one in the text
    assert "internal: ZeroDivisionError" in text and "UNKNOWN internal" not in text


async def test_a_record_error_with_a_mark_is_the_marked_exit_not_internal(isolated_env):
    """RECHECK Rm3: m1's rule (every marked exit is PROBE_MARKER_UNSURE with the original reason in the text) holds for a RecordError
    too; it used to be UNKNOWN internal."""
    from threeds_mcp.run import RecordError

    async def n3ds_t_marked(session):
        session.mark_effect_pending(MARK)
        raise RecordError("write_failed", "the transcript line could not be made durable")

    h = build(specs=[spec("n3ds_t_marked", n3ds_t_marked)])
    text = await h.text("n3ds_t_marked")
    assert_latched_without_input(h, text, "probe_marker_unsure")
    assert "transcript write failed inside n3ds_t_marked" in text and "UNKNOWN internal" not in text and MARK in text
    assert "transcript write failed" in (h.rig.guard.latch_reason or "")


async def test_a_record_error_without_a_mark_stays_unknown_internal_and_latches(isolated_env):
    from threeds_mcp.run import RecordError

    async def n3ds_t_plain(session):
        raise RecordError("write_failed", "the transcript line could not be made durable")

    h = build(specs=[spec("n3ds_t_plain", n3ds_t_plain)])
    plain = await h.text("n3ds_t_plain")
    assert plain.startswith("LATCH SET") and "UNKNOWN internal" in plain and h.rig.guard.latch_reason


async def test_a_gdb_failure_with_a_mark_is_unknown_and_latches_where_it_would_be_failed(isolated_env):
    async def n3ds_t_marked(session):
        session.mark_effect_pending(MARK)
        raise GdbError("the link dropped")

    async def n3ds_t_plain(session):
        raise GdbError("the link dropped")

    h = build(specs=[spec("n3ds_t_marked", n3ds_t_marked), spec("n3ds_t_plain", n3ds_t_plain)])
    plain = await h.text("n3ds_t_plain")
    assert plain.startswith("FAILED") and h.rig.guard.latch_reason is None
    text = await h.text("n3ds_t_marked")
    assert_latched_without_input(h, text, "probe_marker_unsure")
    assert "the link dropped" in text and "UNKNOWN gdb_unavailable" not in text


async def test_a_refusal_with_a_mark_is_unknown_and_latches_but_without_one_it_is_refused(isolated_env):
    async def n3ds_t_marked(session):
        session.mark_effect_pending(MARK)
        raise Refused(Reason.BAD_ARGUMENT, "late refusal")

    async def n3ds_t_plain(session):
        raise Refused(Reason.BAD_ARGUMENT, "early refusal")

    h = build(specs=[spec("n3ds_t_marked", n3ds_t_marked), spec("n3ds_t_plain", n3ds_t_plain)])
    plain = await h.text("n3ds_t_plain")
    assert plain.startswith("REFUSED bad_argument") and h.rig.guard.latch_reason is None
    text = await h.text("n3ds_t_marked")
    assert_latched_without_input(h, text, "probe_marker_unsure")  # review m1: not UNKNOWN PROBE_ABSENT-style reasons
    assert "bad_argument: late refusal" in text and "UNKNOWN bad_argument" not in text
    assert h.rig.run.entries[-1]["reason"] == "probe_marker_unsure"


async def test_a_body_that_returns_while_marked_is_unknown_even_when_it_says_ok(isolated_env):
    async def n3ds_t_forgot(session):
        session.mark_effect_pending(MARK)
        return ok("all fine")

    async def n3ds_t_settled(session):
        session.mark_effect_pending(MARK)
        session.clear_effect_pending()
        return ok("all fine")

    h = build(specs=[spec("n3ds_t_forgot", n3ds_t_forgot), spec("n3ds_t_settled", n3ds_t_settled)])
    settled = await h.text("n3ds_t_settled")
    assert settled.startswith("OK") and h.rig.guard.latch_reason is None
    forgot = await h.text("n3ds_t_forgot")
    assert_latched_without_input(h, forgot, "probe_marker_unsure")
    assert "OK" in forgot  # what the body claimed is kept in the text, never believed


async def test_a_cancel_with_a_mark_latches_in_a_shield_and_stops_no_input(isolated_env):
    """The latch write must finish although the surrounding scope is cancelled; the transcript line says UNKNOWN."""
    started = anyio.Event()

    async def n3ds_t_marked(session):
        session.mark_effect_pending(MARK)
        started.set()
        await anyio.sleep_forever()

    h = build(specs=[spec("n3ds_t_marked", n3ds_t_marked)])
    guard = h.rig.guard
    real_latch = guard.latch

    async def latch_with_a_checkpoint(console_id, reason, **kw):
        await anyio.sleep(0.01)  # would raise Cancelled here if the write were not shielded
        return await real_latch(console_id, reason, **kw)

    guard.latch = latch_with_a_checkpoint  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_marked")
        await started.wait()
        tg.cancel_scope.cancel()
    assert guard.latch_reason and "cancelled with an effect pending" in guard.latch_reason
    assert guard.aborts == 0 and guard.plays == [] and h.rig.neutral_calls == [] and not h.gate.busy
    last = h.rig.run.entries[-1]
    assert last["class"] == "UNKNOWN" and last["reason"] == "probe_marker_unsure"


async def test_the_mark_can_be_set_from_a_worker_thread(isolated_env):
    async def n3ds_t_threaded(session):
        await anyio.to_thread.run_sync(session.mark_effect_pending, MARK)  # put_new calls on_sent from its worker
        return ok("done")

    h = build(specs=[spec("n3ds_t_threaded", n3ds_t_threaded)])
    assert_latched_without_input(h, await h.text("n3ds_t_threaded"), "probe_marker_unsure")


async def test_time_left_is_the_scope_deadline_minus_now(isolated_env):
    seen = []

    async def n3ds_t_left(session):
        seen.append(session.time_left_s())
        await anyio.sleep(0.2)
        seen.append(session.time_left_s())
        return ok("x")

    h = build(specs=[spec("n3ds_t_left", n3ds_t_left, ToolBudget.of(5.0))])
    assert (await h.text("n3ds_t_left")).startswith("OK")
    first, second = seen
    assert 4.5 < first <= 5.0 and second < first - 0.15


async def test_the_precheck_runs_after_the_guard_checks_and_before_check_7_and_the_body(isolated_env):
    ran, calls = [], []

    def precheck(args):
        calls.append(dict(args))
        if args.get("bad"):
            raise Refused(Reason.BAD_ARGUMENT, "nope")

    async def n3ds_t_pre(session, bad: bool = False):
        ran.append("body")
        return ok("fine")

    h = build(specs=[spec("n3ds_t_pre", n3ds_t_pre, needs_gdb=True, precheck=precheck)])
    refused = await h.text("n3ds_t_pre", bad=True)
    assert refused.startswith("REFUSED bad_argument") and ran == [] and h.rig.gdb.checks == 0  # no console packet
    assert calls == [{"bad": True}]
    assert (await h.text("n3ds_t_pre")).startswith("OK") and ran == ["body"] and h.rig.gdb.checks == 1
    h.rig.guard.protocol = 1  # the guard checks come first: the precheck is not even asked
    calls.clear()
    assert "REFUSED guard_too_old" in await h.text("n3ds_t_pre", bad=True) and calls == []


def test_only_a_console_tool_may_carry_a_precheck():
    async def n3ds_t_local():
        return ok("x")

    with pytest.raises(ValueError, match="precheck"):
        ToolSpec("n3ds_t_local", n3ds_t_local, Kind.LOCAL, "", precheck=lambda args: None)
