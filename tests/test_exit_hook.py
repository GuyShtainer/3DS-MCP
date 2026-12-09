"""The folder-copy exit hook at its real call site, ``server.app._serve_async`` (M6 notes N4). The ``test_n8_*`` tests call
``Wiring.shutdown_jobs`` directly; these two pin that the server calls it, through the loop hop, before the guard is closed."""

import logging
import os

import anyio
import pytest

from tests.link.test_m6c import FakeClock, StuckSd, make_tree, new_job
from threeds_mcp.config import state_dir
from threeds_mcp.files.treejob import scan_tree
from threeds_mcp.server import app, slots
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.registry import Registry

pytestmark = pytest.mark.anyio


async def _refuse(console):
    return False


def _grab_wiring(monkeypatch):
    """Wrap ``assemble_wiring`` so a test can reach the wiring and the gate that ``_serve_async`` builds."""
    seen = {}
    real = app.assemble_wiring

    def grab(wiring, **kw):
        registry, gate = real(wiring, **kw)
        seen["wiring"], seen["gate"] = wiring, gate
        return registry, gate

    monkeypatch.setattr(app, "assemble_wiring", grab)
    return seen


async def test_n4_the_server_exit_latches_a_job_stuck_in_a_change_through_the_real_loop_hop(isolated_env, monkeypatch, tmp_path):
    seen = _grab_wiring(monkeypatch)
    monkeypatch.setattr(app, "accept_calibration", _refuse)
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    sd = StuckSd(FakeClock())
    jobs = []

    async def serve_with_a_stuck_job(server):
        wiring, gate = seen["wiring"], seen["gate"]
        gate._token = anyio.lowlevel.current_token()  # the loop hop production uses (the gate keeps the loop after its first call)
        job = new_job(plan, sd, FakeClock(), on_unknown=wiring.job_latch, latched=wiring.job_latched)
        jobs.append(job)
        wiring.jobs.start(job)
        assert await anyio.to_thread.run_sync(sd.inside.wait, 10)

    monkeypatch.setattr(Registry, "serve_stdio", staticmethod(serve_with_a_stuck_job))
    try:
        await app._serve_async()
    finally:
        sd.release.set()
    reason = read_latch(state_dir())
    assert reason is not None and jobs[0].job_id in reason and "half change" in reason, reason
    assert jobs[0]._stop.is_set()


async def test_n4_the_exit_hook_runs_before_the_guard_closes_and_a_failing_hook_is_logged_not_fatal(isolated_env, monkeypatch, caplog):
    monkeypatch.setattr(app, "accept_calibration", _refuse)
    order: list[str] = []
    real_build = slots.build_wiring

    def build(guard, **kw):
        wiring = real_build(guard, **kw)

        def shutdown_jobs(wait_s: float = 3.0):
            order.append("shutdown_jobs")
            raise ValueError("hook broke")

        wiring.shutdown_jobs = shutdown_jobs
        return wiring

    real_aclose = AsyncGuard.aclose

    async def aclose(self):
        order.append("aclose")
        await real_aclose(self)

    async def client_gone(server):
        raise RuntimeError("client gone")

    monkeypatch.setattr(slots, "build_wiring", build)  # S8: build_slots (MC-1b1) imports it from wiring, so app.build_wiring is no longer called
    monkeypatch.setattr(AsyncGuard, "aclose", aclose)
    monkeypatch.setattr(Registry, "serve_stdio", staticmethod(client_gone))
    with caplog.at_level(logging.ERROR):
        with pytest.raises(BaseException) as raised:
            await app._serve_async()
    errors = list(raised.value.exceptions) if isinstance(raised.value, BaseExceptionGroup) else [raised.value]
    assert [type(error) for error in errors] == [RuntimeError], errors  # the client's error is what leaves, not the hook's
    assert order[-2:] == ["shutdown_jobs", "aclose"], order  # the guard closes after the hook; aclose also runs earlier in the start path
    assert order.count("shutdown_jobs") == 1, order  # one slot, one hook run
    assert "folder copy shutdown failed" in caplog.text
