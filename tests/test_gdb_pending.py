"""DBG-1 (mcp-355): a control connection with an answer still owed is not used again.

A request that is cancelled leaves ``RspStream.pending`` set; the late answer would be read as the next request's. The
cancel here is fired by the stub itself once it has built the answer it then holds back, so no sleep is involved.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import anyio
import pytest

from tests.fakes.gdb import FakeRspStub, gdb_calibration, gdb_rig
from tests.test_gdb_prereview import intercept
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.client import GdbError

pytestmark = pytest.mark.anyio

LIST = b"qXfer:osdata:read:processes"


async def cancel_with_the_list_owed(stub: FakeRspStub, call: Callable[[], Awaitable[object]]) -> anyio.Event:
    """Run ``call`` and cancel it while the answer to its process list is held back; setting the event sends that answer."""
    release = anyio.Event()
    scope = anyio.CancelScope()
    held_once = False

    async def hold(payload, original, stream, held):
        nonlocal held_once
        result = await original(stream, payload, held)  # the answer is the list as it is NOW
        if payload.startswith(LIST) and not held_once:
            held_once = True
            scope.cancel()
            await release.wait()
        return result

    intercept(stub, hold)
    with anyio.fail_after(5):
        with scope:
            await call()
    assert scope.cancelled_caught and held_once
    return release


async def test_a_cancelled_list_is_not_answered_to_the_next_one(isolated_env):
    events: list[str] = []
    async with gdb_rig(state_dir(), on_event=lambda event, name: events.append(event)) as g:
        release = await cancel_with_the_list_owed(g.stub, g.client.processes)
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]  # the app exits
        release.set()
        assert [p.name for p in await g.client.processes()] == ["menu"]
        assert g.stub.connections == 2 and events == []


async def test_lists_that_were_not_cancelled_share_one_connection(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await g.client.processes()
        await g.client.processes()
        assert g.stub.connections == 1


async def test_a_failure_on_the_replacement_connection_is_not_a_lost_link(isolated_env):
    events: list[str] = []
    async with gdb_rig(state_dir(), on_event=lambda event, name: events.append(event)) as g:
        await cancel_with_the_list_owed(g.stub, g.client.processes)

        async def bad_list(payload, original, stream, held):
            return (b"E01", held) if payload.startswith(LIST) else await original(stream, payload, held)

        intercept(g.stub, bad_list)
        with pytest.raises(GdbError):
            await g.client.processes()
        assert events == [] and g.stub.connections == 2  # one new connection, no second try


async def test_check_replaces_a_connection_that_owes_an_answer(isolated_env):
    events: list[str] = []
    async with gdb_rig(state_dir(), on_event=lambda event, name: events.append(event)) as g:
        await cancel_with_the_list_owed(g.stub, g.client.processes)  # not released: nothing more arrives on it
        assert (await g.client.check()).ok
        assert g.stub.connections == 2 and events == []


async def test_a_running_read_after_a_cancelled_list_attaches_again(isolated_env):
    """``confirm_closed`` lists on the attached connection (``processes`` drops it first, so it cannot show this)."""
    flags = ("gdb_attach", "gdb_read_running", "link_launch_app")
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=flags)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.client._attached is not None
        await cancel_with_the_list_owed(g.stub, lambda: g.client.confirm_closed("0MCPTEST", "close it"))
        assert await g.client.read("0MCPTEST", "g_frame", 4) == (7).to_bytes(4, "little")
        assert g.stub.connections == 2 and g.stub.count("attach") == 2
        assert g.stub.count("resumed_on_close") == 1  # closing the old connection let the app go on
