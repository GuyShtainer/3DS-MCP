"""KIT-K3B: the K3 recheck's carries. A cancelled interrupt never leaves the app halted (S-new), a stop seen while the thread list is
read is the news (N-a), the bounds K3 added bite (N-b), a loss during the watch is UNKNOWN (N-c), and the shot sources add their deadlines
to the tool's budget."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import anyio
import pytest

from tests.catch_support import STACK_BASE, catch_client
from tests.test_appprobe_service import Rig as ProbeRig
from tests.test_hang_check import SPIN_PC, caught, record_sends
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.hang import HangDeps, watch_probe
from threeds_mcp.server.results import Reason, Refused, ResultClass, Unknown

pytestmark = pytest.mark.anyio


async def frozen_rig(rig):
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    specs, session = await caught(rig, probe=probe)
    rig.g.stub.set_threads(session.pid, [SPIN_PC])
    return specs, session


# ---- S-new --------------------------------------------------------------------------------------------------------------------------
async def test_a_cancel_behind_the_interrupt_still_resumes_the_app(isolated_env, tmp_path) -> None:
    """Reverting the shielded wait in ``interrupt_and_wait`` leaves no ``c``: the app halts under a "running" state."""
    async with catch_client(tmp_path) as rig:
        _specs, session = await frozen_rig(rig)
        rig.g.stub.interrupt_delay_s = 0.4  # the stop reply comes after the cancel
        sent = record_sends(session)
        with anyio.move_on_after(0.1) as scope:
            await session.interrupt_and_wait()
        assert scope.cancelled_caught
        assert "\x03" in sent and "c" in sent  # the c followed the late stop reply
        assert session.state == "running" and session.ended is None


async def test_a_cancel_and_a_stop_reply_that_never_comes_loses_the_session(isolated_env, tmp_path) -> None:
    """A missed ``halt_budget`` latches UNKNOWN ``catch_lost`` (the session is lost), never a silent halt."""
    async with catch_client(tmp_path) as rig:
        _specs, session = await frozen_rig(rig)
        rig.g.stub.interrupt_delay_s = 30.0
        with anyio.fail_after(5), anyio.move_on_after(0.1):
            await session.interrupt_and_wait()
        assert session.ended is not None and session.ended.why.startswith("lost")


async def test_a_fault_reply_after_a_cancel_is_collected_outside_the_shield(isolated_env, tmp_path) -> None:
    """S-1: reverting ``from_reader=True`` in the settle runs the fault's collect inline in the shield, past the halt budget."""
    async with catch_client(tmp_path) as rig:
        _specs, session = await frozen_rig(rig)
        rig.g.stub.interrupt_delay_s = 0.4
        rig.g.stub.interrupt_reply = b"T0bthread:p1.1;"  # a fault, not our interrupt
        collected: list[str] = []

        async def slow_collect(kind: str, _stop: Any, _serial: int) -> None:
            collected.append(kind)
            await anyio.sleep(3.0)

        session.collect = slow_collect  # type: ignore[method-assign]
        started = anyio.current_time()
        with anyio.move_on_after(0.1) as scope:
            await session.interrupt_and_wait()
        assert scope.cancelled_caught
        assert anyio.current_time() - started < 1.5  # the collect is spawned, not awaited
        assert session.state == "stopped" and session.ended is None
        with anyio.fail_after(2):
            while not collected:
                await anyio.sleep(0.02)


# ---- N-a ----------------------------------------------------------------------------------------------------------------------------
async def test_a_stop_during_the_thread_list_is_raised_under_halt_on_stop(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        _specs, session = await frozen_rig(rig)
        stop = SimpleNamespace(thread="p1.1", registers={})

        async def stopped() -> list[str]:
            raise Refused(Reason.CATCH_STOPPED, "stopped")

        session._threads = stopped  # type: ignore[method-assign]
        with pytest.raises(Refused):
            await session.read_threads(stop, halt_on_stop=True)  # type: ignore[arg-type]
        assert isinstance(await session.read_threads(stop, halt_on_stop=False), list)  # type: ignore[arg-type]


async def test_the_tool_fails_when_the_session_sits_stopped_after_the_snapshot(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, session = await frozen_rig(rig)

        async def snapshot() -> tuple[Any, list[Any]]:
            session.state, session.kind = "stopped", "fault"
            return SimpleNamespace(thread="p1.1", registers={}), []

        session.snapshot_interrupted = snapshot  # type: ignore[method-assign]
        result = await specs["n3ds_hang_check"](None, 5, "probe")  # H2-3: the \x03 went out, so FAILED, never REFUSED
        assert result.cls is ResultClass.FAILED and result.reason is Reason.CATCH_STOPPED


# ---- N-b ----------------------------------------------------------------------------------------------------------------------------
async def test_a_continue_that_blocks_is_bounded_by_the_request_timeout(isolated_env, tmp_path) -> None:
    """Reverting ``move_on_after`` in ``_resume_after_interrupt`` fails here by assertion (S-2): the ``c`` comes late, not never."""
    async with catch_client(tmp_path) as rig:
        _specs, session = await frozen_rig(rig)
        real = session.continue_
        late = 4 * session._timeout

        async def slow_continue() -> None:
            await anyio.sleep(late)
            await real()

        session.continue_ = slow_continue  # type: ignore[method-assign]
        started = anyio.current_time()
        with pytest.raises(Unknown) as why:
            await session.read(STACK_BASE, 16)
        assert why.value.reason is Reason.CATCH_LOST and session.ended is not None
        assert anyio.current_time() - started < 3 * session._timeout


async def test_osdata_cancelled_mid_read_still_sends_the_continue(isolated_env, tmp_path) -> None:
    """Reverting the ``finally`` of ``osdata`` leaves the app halted after a cancelled read."""
    async with catch_client(tmp_path) as rig:
        _specs, session = await frozen_rig(rig)
        real = session.request

        async def slow(packet: str, *args: Any, **kw: Any) -> bytes:
            if packet.startswith("qXfer:osdata"):
                await anyio.sleep_forever()
            return await real(packet, *args, **kw)

        session.request = slow  # type: ignore[method-assign]
        sent = record_sends(session)
        with anyio.move_on_after(0.3) as scope:
            await session.osdata()
        assert scope.cancelled_caught and "c" in sent


async def probe_verdict(frames: tuple[int, int], count: tuple[int, int], last: int):
    answers = iter([{"frames": frames[0], "gpu_hang_count": count[0], "gpu_hang_frame": 0}, {"frames": frames[1], "gpu_hang_count": count[1], "gpu_hang_frame": last}])

    async def counters(_session: Any, _name: str) -> dict[str, Any]:
        return next(answers)

    async def no_sleep(_seconds: float) -> None:
        return None

    return await watch_probe(HangDeps(counters=counters, sleep=no_sleep), None, "x", 5)


async def test_a_gpu_marker_at_exactly_the_newest_frame_is_hung() -> None:
    """Reverting ``last >= f1`` to ``last > f1`` calls this alive."""
    hung = await probe_verdict((5, 9), (0, 1), last=9)
    assert hung.alive is False and "GPU is hung" in hung.text
    assert (await probe_verdict((5, 9), (0, 1), last=8)).alive is True  # one frame behind: a recovered stall


# ---- N-c ----------------------------------------------------------------------------------------------------------------------------
async def test_a_loss_during_the_watch_is_unknown_catch_lost(isolated_env, tmp_path) -> None:
    """Reverting the new branch answers REFUSED ``catch_stopped``."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        real = probe.service.counters

        async def counters_then_lose(name: str, effect: Any) -> dict[str, Any]:
            got = await real(name, effect)
            session.ended = SimpleNamespace(why="lost: the socket closed", result="unknown", latched=True)  # type: ignore[assignment]
            return got

        probe.service.counters = counters_then_lose  # type: ignore[method-assign]
        with pytest.raises(Unknown) as why:
            await specs["n3ds_hang_check"](None, 5, "probe")
        assert why.value.reason is Reason.CATCH_LOST


# ---- budget -------------------------------------------------------------------------------------------------------------------------
async def test_the_budget_adds_two_shot_deadlines_for_the_shot_sources(isolated_env, tmp_path) -> None:
    """Reverting the ``shots`` term in ``hang_budget`` gives ``seconds + 30`` for every source."""
    async with catch_client(tmp_path) as rig:
        deps = HangDeps(shot_deadline_s=lambda: 15.0)
        spec = next(s for s in build_gdb_tools(rig.g.rig.console, rig.g.client, hang=deps) if s.name == "n3ds_hang_check")
        for source, extra in (("auto", 30.0), ("shots", 30.0), ("probe", 0.0), ("stream", 0.0)):
            assert spec.budget({"seconds": 10, "source": source}).deadline_s == 10 + 30 + extra, source
        assert spec.budget({"seconds": 10}).deadline_s == 70.0  # the default source is auto
