"""Every kit latch names its console (KIT-PLAN R1.14, S7): the id on the guard's latch calls and ``Gate.latch_from_task``."""

import pytest

from tests.server_helpers import build
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_latch, write_pending
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio


async def test_latch_from_task_passes_console_id(isolated_env):
    """One console: the guard receives ``n1`` with the reason and the text; the note and the record follow."""
    h = build()
    guard = h.rig.guard
    assert h.gate.console_id == "n1"
    await h.gate.latch_from_task("n1", Reason.INTERNAL, "the debugger connection was lost")
    assert guard.latch_calls == ["internal: the debugger connection was lost"]
    assert guard.latch_ids == ["n1"]


async def test_latch_from_task_falls_back_to_the_pending_record(isolated_env):
    """The guard unreachable: the pending record for ``n1`` is written, with today's file name."""
    h = build()
    h.rig.guard.reachable = False
    await h.gate.latch_from_task("n1", "catch_lost", "x")
    assert h.rig.guard.pending_ids == ["n1"] and h.rig.guard.pending == ["catch_lost: x"]


async def test_other_id_refused_with_one_slot(isolated_env):
    h = build()
    with pytest.raises(ValueError):
        await h.gate.latch_from_task("n2", Reason.INTERNAL, "x")
    assert h.rig.guard.latch_calls == []
    with pytest.raises(ValueError):
        AsyncGuard().latch_pending("n2", "x")
    with pytest.raises(ValueError):
        write_pending("x", console_id="n2")
    assert read_latch() is None


async def test_n1_writes_todays_file(isolated_env):
    """Nothing on disk moves with one slot: ``n1`` is ``latch-pending.json``."""
    AsyncGuard().latch_pending("n1", "first")
    from threeds_mcp.config import state_dir

    assert (state_dir() / PENDING_LATCH_FILE).is_file() and read_latch() == "first"


@pytest.mark.skip(reason="needs MC-1b1's slots")
async def test_catch_loss_latches_its_own_slot(isolated_env):
    """Two fake consoles; a loss on the second latches only its slot (until MC-1b1 merges, nothing to run on)."""


async def test_any_guard_exception_falls_back_to_pending_then_memory(isolated_env):
    """S8: a guard that raises something other than OSError/TimeoutError still gets the pending record; when that fails too, the gate
    keeps the latch in memory."""
    h = build()

    async def boom(console_id, reason):
        raise RuntimeError("guard blew up")

    h.rig.guard.latch = boom  # type: ignore[method-assign]
    await h.gate.latch_from_task("n1", "catch_lost", "x")
    assert h.rig.guard.pending == ["catch_lost: x"] and h.gate.memory_latch is None

    def pending_boom(console_id, reason):
        raise OSError("disk full")

    h.rig.guard.latch_pending = pending_boom  # type: ignore[method-assign]
    await h.gate.latch_from_task("n1", "catch_lost", "y")
    assert h.gate.memory_latch == "catch_lost: y"


async def test_wiring_latch_passes_the_sessions_console_id(isolated_env, tmp_path):
    """N1: the catch deps' latch hands the session's own console id on (the one-slot gate refuses ``n2``); it used to substitute the gate's."""
    from tests.catch_support import catch_client
    from threeds_mcp.server.linkwatch import LinkWatch
    from threeds_mcp.server.wiring import Wiring

    h = build()
    async with catch_client(tmp_path) as rig:
        wiring = Wiring(console=None, link=LinkWatch())  # type: ignore[arg-type]
        wiring.client = rig.g.client
        wiring._configure_catch(h.gate)  # noqa: SLF001
        deps = rig.g.client._catch_deps  # noqa: SLF001
        await deps.latch("n1", Reason.CATCH_LOST, "x")
        assert h.rig.guard.latch_ids == ["n1"]
        with pytest.raises(ValueError):
            await deps.latch("n2", Reason.CATCH_LOST, "x")
