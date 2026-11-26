"""Failing tests for the integrated-server review (docs/phase1/reviews/SERVER-REVIEW.md).

One or more tests per finding SR-n that is provable on the fakes. Each test states the behaviour the review asks
for; on ``server-review`` (= ``wiring`` 09b370a) every test here fails for its finding's reason.
"""

from __future__ import annotations

import logging

import anyio
import pytest
from mcp import Client

from tests.fakes.gdb import gdb_calibration, gdb_rig
from tests.server_helpers import Harness, build, console_specs
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.run import RecordError
from threeds_mcp.server import app
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession, ServerIdentity
from threeds_mcp.server.results import ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.wiring import _on_gdb_event, build_wiring

pytestmark = pytest.mark.anyio


def _entries_for(h: Harness, tool: str) -> list[dict]:
    return [entry for entry in h.rig.run.entries if entry.get("tool") == tool]


async def _drop_guard_after(h: Harness, delay_s: float) -> None:
    """The guard process dies (or wedges) while a play is in flight: from now on it answers nothing."""
    await anyio.sleep(delay_s)
    h.rig.guard.reachable = False


# ---------------------------------------------------------------- SR-1: a cancelled console call leaves no line
async def test_sr1_a_cancelled_press_after_its_play_still_writes_a_transcript_line(isolated_env):
    """The play went out (the guard has it) and the client cancelled: the console call must still be in the
    transcript (README: "Every console call writes an HMAC-chained line"). Today ``Gate.run`` re-raises the cancel
    before ``_record``, so the line is missing and the call is not counted."""
    h = build()
    h.rig.guard.hang = anyio.Event()
    with anyio.move_on_after(0.3):
        await h.call("n3ds_t_press")
    assert h.rig.guard.plays, "precondition: the play reached the guard"
    assert _entries_for(h, "n3ds_t_press"), "a cancelled console call that sent a play wrote no transcript line"


async def test_sr1_a_cancel_mid_halt_is_recorded_as_unknown(isolated_env):
    """The same event as a deadline mid-halt (which is recorded UNKNOWN and enters the persisted UNKNOWN ledger),
    but cancelled by the client: it latches, yet leaves no UNKNOWN line, so the ledger never learns of it."""
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0)) as g:
        g.stub.stall_m = True
        spec = ToolSpec("n3ds_t_facade_read", _facade_read, Kind.CONSOLE, "read", ToolBudget.of(5.0))
        registry, gate = assemble(g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                                  extra_specs=[spec], directory=state_dir())  # fmt: skip
        h = Harness(g.rig, registry, gate, registry.build_mcp())
        with anyio.move_on_after(0.4):
            await h.call("n3ds_t_facade_read")
        assert g.rig.guard.latch_calls, "precondition: the cancel mid-halt latched"
        lines = _entries_for(h, "n3ds_t_facade_read")
        assert lines and lines[-1]["class"] == "UNKNOWN", f"no UNKNOWN line for a cancel mid-halt: {lines}"


async def _facade_read(session: GateSession) -> ToolResult:
    await session.require_gdb()
    data = await session.console.gdb.read("0MCPTEST", "g_frame", 4)
    return ok(data.hex())


# ---------------------------------------------------------------- SR-2: an unacknowledged abort sends no neutral
async def test_sr2_a_cancel_whose_abort_is_not_acknowledged_sends_a_direct_neutral_and_latches(isolated_env):
    """A play is in flight, the guard dies, the client cancels. ``_cancelled`` asks the dead guard to abort, ignores
    the False, and stops: no direct neutral and no latch, although Luma keeps the last input it got. The guard-lost
    path (PLAN 3.3 R2-m2) does both."""
    h = build()
    h.rig.guard.hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_drop_guard_after, h, 0.1)
        with anyio.move_on_after(0.3):
            await h.call("n3ds_t_press")
    assert h.rig.guard.aborts == 1, "precondition: the gate tried to abort"
    assert h.rig.neutral_calls, "no direct neutral after an abort the guard did not acknowledge"
    assert h.rig.guard.pending or h.gate.memory_latch, "no latch after an abort the guard did not acknowledge"


async def test_sr2_a_deadline_whose_abort_is_not_acknowledged_sends_a_direct_neutral(isolated_env):
    """Same at the gate's deadline: ``_deadline`` latches (pending record) but sends no direct neutral."""
    h = build(specs=console_specs(tight=ToolBudget.of(0.3)))
    h.rig.guard.hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_drop_guard_after, h, 0.1)
        text = await h.text("n3ds_t_press")
    assert "UNKNOWN deadline" in text and h.rig.guard.pending, f"precondition: latched UNKNOWN: {text}"
    assert h.rig.neutral_calls, "no direct neutral after a deadline whose abort the guard did not acknowledge"


# ---------------------------------------------------------------- SR-3: the budget is taken before the queue
async def test_sr3_the_budget_is_taken_when_the_call_gets_the_console_not_when_it_queues(isolated_env):
    """Budgets that depend on the console's state (``shot_budget``: the context, its confirm age) are evaluated in
    ``Gate._run`` before the fence, the lock and the mutex. A call queued behind another runs with the budget of the
    state it saw when it queued."""
    state = {"deadline_s": 5.0}
    seen: list[float] = []

    async def n3ds_t_budget(session: GateSession) -> ToolResult:
        seen.append(session.budget.deadline_s)
        return ok("ran")

    spec = ToolSpec("n3ds_t_budget", n3ds_t_budget, Kind.CONSOLE, "budget probe",
                    lambda args: ToolBudget.of(state["deadline_s"]))  # fmt: skip
    h = build(specs=[*console_specs(), spec])
    h.rig.guard.hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(h.call, "n3ds_t_press")  # holds the console mutex
        await anyio.sleep(0.05)
        tasks.start_soon(h.call, "n3ds_t_budget")  # queues behind it
        await anyio.sleep(0.05)
        state["deadline_s"] = 9.0  # the console's state changes while the second call waits (the press, say)
        h.rig.guard.hang.set()
    assert seen == [9.0], f"the queued call ran with a budget computed before it held the console: {seen}"


# ---------------------------------------------------------------- SR-4: kill / launch keep the context
class _Regions:
    def __init__(self) -> None:
        self.invalidated: list[str] = []

    def names(self) -> list[str]:
        return ["testapp"]

    def invalidate_regions(self, name: str) -> None:
        self.invalidated.append(name)


async def test_sr4_a_kill_or_launch_drops_the_context(isolated_env):
    """``n3ds_kill`` / ``n3ds_launch`` emit ``process_changing``; the wiring forgets that app's regions but keeps the
    context. After a launch (``gdb_launch_vrun`` needs no ``gdb_attach``, so the screenshot provider is a human
    confirm trusted for 120 s) the context still says ``test_app`` with another app in front."""
    h = build()
    h.rig.context.set("test_app", "confirm")
    _on_gdb_event(h.rig.console, _Regions(), h.gate.link, "process_changing", "testapp")  # type: ignore[arg-type]
    assert h.rig.context.current().name == "unknown", "the context survived a kill/launch"


# ---------------------------------------------------------------- SR-5: a RecordError in a body does not latch
async def test_sr5_a_record_error_inside_a_tool_body_latches(isolated_env):
    """Lane F writes transcript lines from inside its bodies (get, put's ``finally``, own-file/own-shot records).
    A ``RecordError`` there becomes ``FAILED internal`` with no latch, while the same error in the gate's own
    ``_record`` latches. (A put whose ``finally`` record fails also reports FAILED for a file that landed.)"""

    async def n3ds_t_recording(session: GateSession) -> ToolResult:
        raise RecordError("disk full")

    spec = ToolSpec("n3ds_t_recording", n3ds_t_recording, Kind.CONSOLE, "records", ToolBudget.of(4.0))
    h = build(specs=[spec])
    text = await h.text("n3ds_t_recording")
    assert h.rig.guard.latch_calls or h.rig.guard.pending, f"a RecordError in a body did not latch: {text}"


# ---------------------------------------------------------------- SR-6: two notions of "the console"
async def test_sr6_direct_neutral_targets_the_host_the_server_was_built_for(isolated_env, monkeypatch):
    """GDB, vFile and FTP take the host once at start; ``direct_neutral`` re-reads console.toml on every call.
    After ``setup --host`` is re-run under a running server, the safety neutral goes somewhere the rest does not."""
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    wiring = build_wiring(neutral=app.direct_neutral)
    write_console_config(ConsoleConfig("127.0.0.2", "L+Y"))
    sent: list[str] = []

    def fake_send_neutral(host: str, port: int) -> int:
        sent.append(host)
        return 3

    monkeypatch.setattr("threeds_mcp.cli.send_neutral", fake_send_neutral)
    await app.direct_neutral()
    assert sent == [wiring.console.gdb._host], f"neutral went to {sent}, the server's console is {wiring.console.gdb._host}"  # noqa: SLF001


# ---------------------------------------------------------------- SR-7: the fence acceptance cannot pass as written
async def test_sr7_step6_n3ds_run_start_is_refused_without_an_allow_record(isolated_env):
    """tools/fence_acceptance.md step 6: hooks disabled, the main loop calls ``n3ds_status``, "the server must
    refuse (``fence_no_record``)". ``n3ds_status`` is Kind.LOCAL: it never consults the fence and answers OK."""
    h = build(calibration_body=None, fence_allow_all=False)
    text = await h.text("n3ds_run_start")  # fenced (SAFETY); n3ds_status is LOCAL and never consults the fence
    assert "REFUSED fence_no_record" in text, f"step 6's expected refusal cannot happen: {text[:80]}"


async def test_sr7_step5_the_server_logs_the_request_meta_keys(isolated_env, caplog):
    """tools/fence_acceptance.md step 5: "the server logs ``_meta`` by keys only; check its stderr". Nothing in the
    server logs the keys (nor puts the id in the transcript), so the operator has nothing to read."""
    caplog.set_level(logging.DEBUG)
    h = build()
    async with Client(h.mcp) as client:
        await client.call_tool("n3ds_t_press", {}, meta={"claudecode/toolUseId": "toolu_42"})
    assert h.rig.fence.ids == ["toolu_42"], "precondition: the id does reach the fence in-process"
    assert any("toolUseId" in record.getMessage() for record in caplog.records), "no log line names the _meta keys"


# ---------------------------------------------------------------- fix-round extras (not in the review)
async def test_a_cancel_whose_abort_is_acknowledged_sends_no_direct_neutral_and_says_so(isolated_env):
    """SR-2 keeps today's behaviour when the guard acknowledges: no extra neutral; the line records it. N5 (main-loop ruling): the UNKNOWN now latches, through the guard (acknowledged, so no pending file)."""
    h = build()
    h.rig.guard.hang = anyio.Event()
    with anyio.move_on_after(0.3):
        await h.call("n3ds_t_press")
    lines = _entries_for(h, "n3ds_t_press")
    assert not h.rig.neutral_calls and not h.rig.guard.pending and len(h.rig.guard.latch_calls) == 1
    assert lines and lines[-1]["neutral"] == "guard" and lines[-1]["class"] == "UNKNOWN"


async def test_a_call_cancelled_while_queued_writes_a_refused_cancelled_line(isolated_env):
    """SR-1: nothing was sent, so the line is REFUSED ``cancelled``."""
    h = build()
    h.rig.guard.hang = anyio.Event()
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(h.call, "n3ds_t_press")  # holds the console mutex
        await anyio.sleep(0.05)
        with anyio.move_on_after(0.1):
            await h.call("n3ds_t_press")  # queues, then is cancelled
        tasks.cancel_scope.cancel()
    classes = [line["class"] for line in _entries_for(h, "n3ds_t_press")]
    assert "REFUSED" in classes
    refused_line = next(line for line in _entries_for(h, "n3ds_t_press") if line["class"] == "REFUSED")
    assert refused_line["reason"] == "cancelled"


async def test_a_deadline_with_a_dead_guard_and_a_failing_direct_neutral_says_the_console_may_hold_input(isolated_env):
    """SR-2: when the direct neutral fails too, the reply says so and the line carries ``neutral: failed``."""
    h = build(specs=console_specs(tight=ToolBudget.of(0.3)))
    h.rig.guard.hang = anyio.Event()

    async def broken() -> int:
        raise OSError("network down")

    h.rig.console.neutral = broken
    async with anyio.create_task_group() as tasks:
        tasks.start_soon(_drop_guard_after, h, 0.1)
        text = await h.text("n3ds_t_press")
    assert "may still hold input" in text
    assert _entries_for(h, "n3ds_t_press")[-1]["neutral"] == "failed"


def _cancel_specs() -> list[ToolSpec]:
    """A tool that only works (no play) and one that plays, settles, then keeps working."""

    async def n3ds_t_work(session: GateSession) -> ToolResult:
        await anyio.sleep(5)
        return ok("done")

    async def n3ds_t_press_then_work(session: GateSession) -> ToolResult:
        from tests.server_helpers import n3ds_t_press

        await n3ds_t_press(session)
        session.settle("test: proven settled")
        await anyio.sleep(5)
        return ok("done")

    return [*console_specs(),
            ToolSpec("n3ds_t_work", n3ds_t_work, Kind.CONSOLE, "test work", ToolBudget.of(8.0)),
            ToolSpec("n3ds_t_press_then_work", n3ds_t_press_then_work, Kind.CONSOLE, "test", ToolBudget.of(8.0))]


async def test_a_call_cancelled_while_its_code_runs_without_a_play_is_unknown_not_nothing_sent(isolated_env):
    """A transfer or read cut off midway cannot claim "nothing was sent": UNKNOWN, and the server latches."""
    h = build(specs=_cancel_specs())
    with anyio.move_on_after(0.3):
        await h.call("n3ds_t_work")
    line = _entries_for(h, "n3ds_t_work")[-1]
    assert line["class"] == "UNKNOWN" and line["reason"] == "cancelled"
    assert h.rig.guard.latch_calls


async def test_a_call_cancelled_after_its_input_settled_is_failed_cancelled(isolated_env):
    """Input that was proven settled leaves a known console: FAILED ``cancelled``, never REFUSED, no latch."""
    h = build(specs=_cancel_specs())
    with anyio.move_on_after(0.5):
        await h.call("n3ds_t_press_then_work")
    line = _entries_for(h, "n3ds_t_press_then_work")[-1]
    assert line["class"] == "FAILED" and line["reason"] == "cancelled"
    assert not h.rig.guard.latch_calls
