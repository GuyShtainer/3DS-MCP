"""Wiring rows for lane W2 (WIRING-NOTES, "Lane W2 fix round"):

* ``Gate._record`` latches on ``RecordError`` and the reply says so;
* the gate tells the run about every latch (``run.note_latch``);
* call lines of non-CONSOLE tools carry ``console: False``; CONSOLE lines carry the call anchor;
* ``Gate.in_flight`` feeds ``RunStore(inflight=)``: PASS is refused while a console call runs or waits;
* ``n3ds_status`` shows ``run.unknown_pending()``;
* lane F reads its own records through ``run.records()``; a broken transcript means nothing is ours.
"""

from __future__ import annotations

import dataclasses
from pathlib import Path

import anyio
import pytest

from tests.fakes.clock import FakeClock
from tests.fakes.files import FakeLister, FakeVFileStub
from tests.server_helpers import PRESS, Harness, build, console_specs
from threeds_mcp.config import state_dir
from threeds_mcp.files.records import run_record_reader
from threeds_mcp.files.service import SdFiles
from threeds_mcp.run import RecordError, RunStore
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import input_budget
from threeds_mcp.server.gate import GateSession, ServerIdentity
from threeds_mcp.server.results import Reason, Refused, ToolResult, ok, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

OWN = "sdmc:/3ds-mcp/notes.txt"


class FailingRun:
    """A run whose every ``record`` fails like a full disk."""

    def __init__(self, inner) -> None:
        self._inner = inner

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def record(self, entry) -> None:
        raise RecordError("disk full")


def rebuild(rig, specs: list[ToolSpec]) -> Harness:
    """A harness over ``rig`` after its console was replaced (a different run)."""
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=specs,
                              directory=state_dir())  # fmt: skip
    return Harness(rig, registry, gate, registry.build_mcp())


async def test_a_record_error_latches_and_the_reply_says_so(isolated_env):
    rig = build().rig
    rig.console = dataclasses.replace(rig.console, run=FailingRun(rig.run))
    text = await rebuild(rig, console_specs()).text("n3ds_t_press")
    assert "LATCH SET" in text and "transcript write failed" in text, text
    assert rig.guard.latch_calls and "transcript write failed" in rig.guard.latch_calls[0]
    assert rig.run.latches and "transcript write failed" in rig.run.latches[0]


async def n3ds_t_unknown(session: GateSession) -> ToolResult:
    await session.play(PRESS)
    return unknown(Reason.DEADLINE, "no answer")


async def test_every_latch_is_told_to_the_run(isolated_env):
    h = build(specs=[ToolSpec("n3ds_t_unknown", n3ds_t_unknown, Kind.CONSOLE, "unknown", input_budget(100))])
    text = await h.text("n3ds_t_unknown")
    assert "UNKNOWN deadline" in text
    assert h.rig.run.latches, "the run was not told about the latch"


async def test_call_lines_mark_non_console_tools_and_anchor_console_ones(isolated_env):
    h = build()
    assert (await h.text("n3ds_t_press")).startswith("OK")
    assert (await h.text("n3ds_run_start", label="w")).startswith("OK")
    console_line = next(e for e in h.rig.run.entries if e.get("tool") == "n3ds_t_press")
    safety_line = next(e for e in h.rig.run.entries if e.get("tool") == "n3ds_run_start")
    assert "console" not in console_line and console_line["call_id"] and console_line["sent_ms"]
    assert safety_line["console"] is False


async def test_status_shows_the_pending_unknowns(isolated_env):
    h = build()
    h.rig.run.pending = "2 UNKNOWN call(s) not yet cleared: run unknowns --clear"
    text = await h.text("n3ds_status")
    assert "UNKNOWN call(s) not yet cleared" in text, text


async def test_pass_is_refused_while_a_console_call_is_in_flight(isolated_env):
    entered, release = anyio.Event(), anyio.Event()

    async def n3ds_t_slow(session: GateSession) -> ToolResult:
        await session.play(PRESS)
        entered.set()
        await release.wait()
        return ok("slow done")

    slow = ToolSpec("n3ds_t_slow", n3ds_t_slow, Kind.CONSOLE, "slow", input_budget(100))
    rig = build().rig
    gates: list = []
    store = RunStore(state_dir(), FakeClock(), inflight=lambda: gates[0].in_flight)
    rig.console = dataclasses.replace(rig.console, run=store)
    h2 = rebuild(rig, [slow])
    gate = h2.gate
    gates.append(gate)
    assert (await h2.text("n3ds_run_start", label="pass")).startswith("OK")
    async with anyio.create_task_group() as tg:
        tg.start_soon(h2.call, "n3ds_t_slow")
        await entered.wait()
        assert gate.in_flight == 1
        refused = await h2.text("n3ds_run_end", verdict="PASS")
        assert refused.startswith("REFUSED") and "still running" in refused, refused
        release.set()
    assert gate.in_flight == 0
    assert (await h2.text("n3ds_run_end", verdict="PASS")).startswith("OK")


async def test_a_queued_console_call_counts_as_in_flight(isolated_env):
    entered, release = anyio.Event(), anyio.Event()

    async def n3ds_t_hold(session: GateSession) -> ToolResult:
        entered.set()
        await release.wait()
        return ok("held")

    h = build(specs=[ToolSpec("n3ds_t_hold", n3ds_t_hold, Kind.CONSOLE, "hold", input_budget(100))])
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_hold")
        await entered.wait()
        tg.start_soon(h.call, "n3ds_t_hold")  # waits on the mutex
        await anyio.sleep(0.05)
        assert h.gate.in_flight == 2
        release.set()
    assert h.gate.in_flight == 0


# ---------------------------------------------------------------- lane F reads through run.records()
def sdfiles(rig, store: RunStore, stub: FakeVFileStub) -> SdFiles:
    return SdFiles("127.0.0.1", manifests=rig.manifests, run=store, gdb=rig.gdb, calibration=rig.console.calibration,
                   connect=stub.connect, read_paths=lambda: (), lister=FakeLister(), pause_s=0.0,
                   record_reader=run_record_reader(store))  # fmt: skip


async def test_own_files_come_from_verified_records_and_a_broken_transcript_owns_nothing(isolated_env, tmp_path):
    h = build()
    stub = FakeVFileStub({})
    store = RunStore(tmp_path / "state", FakeClock(), inflight=lambda: 0)
    try:
        info = store.start("files")
        sd = sdfiles(h.rig, store, stub)
        await sd.put(OWN, b"ours")
        assert sd.records.is_own_file(OWN)
        transcript = Path(info.folder) / "transcript.jsonl"
        lines = transcript.read_bytes().splitlines(keepends=True)
        transcript.write_bytes(b"".join(lines[:-1]))  # cut off the own_file line: the tail no longer matches
        with pytest.raises(Refused, match="cannot be trusted"):
            await sd.rm(OWN)
        assert OWN in stub.files, "a file the server cannot prove it created must stay"
    finally:
        stub.close()


async def test_a_fresh_store_after_a_restart_owns_nothing(isolated_env, tmp_path):
    """The HMAC key dies with the process: a new store's open run has none of the old lines."""
    h = build()
    stub = FakeVFileStub({OWN: b"left over"})
    store = RunStore(tmp_path / "state", FakeClock(), inflight=lambda: 0)
    try:
        store.start("new")
        sd = sdfiles(h.rig, store, stub)
        with pytest.raises(Refused, match="not created"):
            await sd.rm(OWN)
    finally:
        stub.close()
