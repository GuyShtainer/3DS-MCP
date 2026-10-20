"""Wiring must-fix rows for the gate (WIRING-NOTES, lane G fix round):

* the gate latches when ``GdbClient.unconfirmed_halts`` grows during a call (a cancel or deadline mid-halt);
* a raw ``HaltExpired`` / ``GdbError`` that reaches the gate is never a text-less ``FAILED internal``.
"""

import anyio
import pytest

from tests.fakes.gdb import GdbRig, gdb_calibration, gdb_rig
from tests.server_helpers import Harness, build
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.client import GdbError, HaltExpired
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession, ServerIdentity
from threeds_mcp.server.results import Reason, ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio


async def n3ds_t_facade_read(session: GateSession) -> ToolResult:
    """A facade caller (like lane V's g_frame check): reads through console.gdb and maps nothing itself."""
    await session.require_gdb()
    data = await session.console.gdb.read("0MCPTEST", "g_frame", 4)
    return ok(data.hex())


def short_read_harness(g: GdbRig, deadline_s: float) -> Harness:
    spec = ToolSpec("n3ds_t_facade_read", n3ds_t_facade_read, Kind.CONSOLE, "read", ToolBudget.of(deadline_s))
    registry, gate = assemble(
        g.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=[spec], directory=state_dir()
    )
    return Harness(g.rig, registry, gate, registry.build_mcp())


async def test_a_gate_deadline_mid_halt_is_unknown_and_latches(isolated_env):
    """The tool's deadline (0.3 s) falls inside a 2 s halt whose m never answers: the client cannot raise
    Unknown on a cancel, so it counts an unconfirmed halt; the gate must turn the FAILED deadline into UNKNOWN."""
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0)) as g:
        g.stub.stall_m = True
        text = await short_read_harness(g, 0.3).text("n3ds_t_facade_read")
        assert "UNKNOWN deadline" in text and "left halted" in text, text
        assert g.rig.guard.latch_calls and g.client.unconfirmed_halts == 1


async def test_a_cancel_mid_halt_latches_before_the_cancel_propagates(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0)) as g:
        g.stub.stall_m = True
        h = short_read_harness(g, 5.0)
        with anyio.move_on_after(0.4):
            await h.call("n3ds_t_facade_read")
        assert g.rig.guard.latch_calls, "a cancel inside a halt must latch"
        assert "left halted" in g.rig.guard.latch_calls[0]


async def test_a_stale_unconfirmed_halt_does_not_latch_the_next_call(isolated_env):
    """The count, not the text, decides: after the latch is cleared a non-GDB call must not re-latch."""
    h = build()
    h.rig.console.gdb.unconfirmed_halt, h.rig.console.gdb.unconfirmed_halts = "old note", 3
    text = await h.text("n3ds_t_press")
    assert text.startswith("OK") and h.rig.guard.latch_calls == []


async def _raiser(exc: BaseException):
    async def n3ds_t_raises(session: GateSession) -> ToolResult:
        raise exc

    return build(specs=[ToolSpec("n3ds_t_raises", n3ds_t_raises, Kind.CONSOLE, "raises", ToolBudget.of(4.0))])


async def test_a_raw_halt_expired_is_unknown_with_text_and_latches(isolated_env):
    h = await _raiser(HaltExpired(2.1, True))
    text = await h.text("n3ds_t_raises")
    assert "UNKNOWN deadline" in text and "halt budget exceeded" in text and "not proven" in text, text
    assert h.rig.guard.latch_calls


async def test_a_raw_gdb_error_keeps_its_reason_and_text(isolated_env):
    h = await _raiser(GdbError("osdata failed: broken pipe", Reason.GDB_UNAVAILABLE))
    text = await h.text("n3ds_t_raises")
    assert text.startswith("FAILED gdb_unavailable") and "osdata failed" in text, text
    assert h.rig.guard.latch_calls == []
