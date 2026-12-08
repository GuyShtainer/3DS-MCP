"""K6-H1: a stop that answers a sent Z, z, D or vKill is FAILED or a latched UNKNOWN, never REFUSED and never a silent table drift."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_rig, run_session
from tests.h1_support import fault_reply, reply_once
from threeds_mcp.server.results import Reason, Unknown

pytestmark = pytest.mark.anyio


async def _latched(rig) -> None:
    with anyio.fail_after(3):
        while not rig.latches:
            await anyio.sleep(0.02)
    assert rig.latches[0][0] in (Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED)  # the stop from the fault makes it the stopped flavour


async def test_set_point_stop_mid_z_latches(tmp_path) -> None:
    """H1-6: a fault answers the ``Z``: the stub may hold the point while the table does not, so UNKNOWN with the latch."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.allow_breaks = True  # as the break tools do
        reply_once(rig.stub, b"Z0,", fault_reply(rig.session.pid))
        with pytest.raises(Unknown) as exc:
            await rig.session.set_point(0, 0x100004, 4)
        assert exc.value.reason is Reason.CATCH_LOST
        await _latched(rig)
        assert rig.session.ended is not None and (0, 0x100004, 4) not in rig.session.points


async def test_clear_point_stop_mid_z_latches(tmp_path) -> None:
    """H1-6: a fault answers the ``z``: the table keeps a point the stub may have dropped, so UNKNOWN with the latch (never reconciled)."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.allow_breaks = True  # as the break tools do
        await rig.session.set_point(0, 0x100004, 4)
        reply_once(rig.stub, b"z0,", fault_reply(rig.session.pid))
        with pytest.raises(Unknown) as exc:
            await rig.session.clear_point(0, 0x100004, 4)
        assert exc.value.reason is Reason.CATCH_LOST
        await _latched(rig)
        assert (0, 0x100004, 4) in rig.session.points


async def test_detach_stop_mid_d_latches(tmp_path) -> None:
    """H1-6: a fault answers the ``D``: whether the stub detached is unknown, so UNKNOWN with the latch."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        reply_once(rig.stub, b"D;", fault_reply(rig.session.pid))
        with pytest.raises(Unknown) as exc:
            await rig.session.end()
        assert exc.value.reason is Reason.CATCH_LOST
        await _latched(rig)


async def test_exit_mid_z_is_failed_not_latched(tmp_path) -> None:
    """H1-6 edge: the process exits (``W``) as the ``Z`` answers: the app is gone, the catch ended as exited, FAILED and no latch (K6-G)."""
    from threeds_mcp.server.results import Failed

    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.allow_breaks = True  # as the break tools do
        reply_once(rig.stub, b"Z0,", b"W00")
        with pytest.raises(Failed) as exc:
            await rig.session.set_point(0, 0x100004, 4)
        assert exc.value.reason is Reason.CATCH_STOPPED
        assert rig.session.ended is not None and rig.session.ended.why == "exited" and rig.latches == []


async def test_exit_mid_vkill_ends_as_exited(tmp_path) -> None:
    """H1-7: a ``W`` answers ``vKill`` in end(): the K6-G path (the Failed is swallowed, the catch is already over): killed, no latch."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.stub.push_fault()
        with anyio.fail_after(3):
            while rig.session.stops_collected == 0:
                await anyio.sleep(0.02)
        reply_once(rig.stub, b"vKill;", b"W00")
        assert await rig.session.end(kill_if_stopped=True) == "killed"
        assert rig.session.ended is not None and rig.session.ended.why == "exited" and rig.latches == []
