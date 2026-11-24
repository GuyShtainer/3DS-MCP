"""A live catch session keeps the machine lock (KIT-PLAN R1.5)."""

from __future__ import annotations

import pytest

from tests.catch_support import catch_client
from tests.server_helpers import build
from threeds_mcp.server.linkwatch import LinkWatch
from threeds_mcp.server.machinelock import LOCK_IDLE_RELEASE_S
from threeds_mcp.server.wiring import Wiring

pytestmark = pytest.mark.anyio


async def test_lock_kept_while_catch_live(isolated_env, tmp_path) -> None:
    h = build()
    gate = h.gate
    assert not gate.busy  # no probe set: never busy for a catch
    async with catch_client(tmp_path) as rig:
        client = rig.g.client
        wiring = Wiring(console=None, link=LinkWatch())  # type: ignore[arg-type]
        wiring.client = client
        wiring._configure_catch(gate)  # noqa: SLF001
        gate.lock.acquire()
        try:
            assert not gate.busy
            await client.launch(catch=True)
            assert gate.busy
            gate.lock._clock = lambda: 1e12  # noqa: SLF001 - far past the idle limit
            assert LOCK_IDLE_RELEASE_S > 0 and not gate.lock.release_if_idle(gate.busy)
            assert gate.lock.holder() is not None and gate.lock.holder().is_self
            await client.catch_session.end()
            gate.lock._clock = lambda: 2e12  # noqa: SLF001 - the end touched the lock; idle again
            assert not gate.busy and gate.lock.release_if_idle(gate.busy)  # the end frees the lock for the idle release
        finally:
            gate.lock.release()


async def test_probe_is_read_each_time(isolated_env) -> None:
    gate = build().gate
    live = [True]
    gate.set_catch_probe(lambda: live[0])
    assert gate.busy
    live[0] = False
    assert not gate.busy


async def test_idle_catch_guard_holds_the_mutex_and_never_waits(isolated_env) -> None:
    """Open point 4: the idle tick takes the gate's mutex through ``idle_catch_guard``, and skips the tick (False) when a tool holds it."""
    import inspect

    from threeds_mcp.server import app

    gate = build().gate
    async with gate.idle_catch_guard() as free:
        assert free is True and gate.busy  # the mutex is held: the machine lock is not released under the tick
        async with gate.idle_catch_guard() as second:
            assert second is False  # a second taker never waits
    assert not gate.busy
    assert "_mutex" not in inspect.getsource(app)
