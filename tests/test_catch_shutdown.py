"""Server exit and the idle end for a catch session (KIT-PLAN R1.6, R1.10)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_client, catch_rig, run_session
from threeds_mcp.gdb import catchrecord
from threeds_mcp.server.app import catch_idle_tick
from threeds_mcp.server.linkwatch import LinkWatch
from threeds_mcp.server.wiring import Wiring

pytestmark = pytest.mark.anyio


async def test_shutdown_stopped_latches_before_close(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:  # stopped at the entry
        await rig.session.shutdown()
        assert rig.latches and rig.latches[0][0].value == "catch_lost_stopped"
        assert "crash screen" in rig.latches[0][1]
        assert rig.session.ended is not None and rig.session.ended.latched
        assert catchrecord.read("n1", tmp_path) is None and not rig.stub.sent("D;")  # no detach under a stopped app


async def test_shutdown_running_detaches(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        await rig.session.shutdown()
        assert rig.stub.sent("D;") == [f"D;{rig.session.pid:x}"] and rig.latches == []
        assert rig.session.ended.why == "shutdown" and not rig.session.ended.latched


async def test_shutdown_unconfirmed_d_latches(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.pid += 1  # the stub answers the wrong pid with an error
        await rig.session.shutdown()
        assert rig.latches and rig.latches[0][0].value == "catch_lost"
        assert rig.session.ended is not None


async def test_shutdown_twice_is_quiet(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await rig.session.shutdown()
        await rig.session.shutdown()
        assert len(rig.latches) == 1


async def test_wiring_shutdown_clears_the_spawn(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        client = rig.g.client
        wiring = Wiring(console=None, link=LinkWatch())  # type: ignore[arg-type]
        wiring.client = client
        await client.launch(catch=True)
        assert client.catch_session.ended is None
        await wiring.shutdown_catch()
        assert client.catch_session.ended is not None and rig.g.stub.sent("D;")
        assert client._spawn is None  # noqa: SLF001 - a catch asked after the exit is REFUSED catch_unready


async def test_idle_tick_ends_running_not_stopped(isolated_env, tmp_path) -> None:
    from tests.server_helpers import build

    h = build()
    async with catch_client(tmp_path) as rig:
        client = rig.g.client
        wiring = Wiring(console=None, link=LinkWatch())  # type: ignore[arg-type]
        wiring.client = client
        await client.launch(catch=True)
        session = client.catch_session
        assert not await catch_idle_tick(h.gate, wiring, now=session.last_used + 10)
        async with h.gate._mutex:  # noqa: SLF001 - a tool holds the mutex: the tick is skipped
            assert not await catch_idle_tick(h.gate, wiring, now=session.last_used + 99999)
        assert session.ended is None
        with anyio.fail_after(5):
            assert await catch_idle_tick(h.gate, wiring, now=session.last_used + 99999)
        assert session.ended.why == "idle 30 min"
