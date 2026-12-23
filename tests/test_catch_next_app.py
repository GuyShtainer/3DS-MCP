"""LF-4: a catch run on Luma's next-application port (BASE+3): no ``!``, no ``vKill``/``vAttach``/``vRun``, ``D;pid`` = ``OK`` + EOF,
a stopped app ended by APP_CLOSE then ``W``/``X`` (LAUNCH-FIX-PLAN section 5, B2)."""

from __future__ import annotations

import anyio
import pytest

from tests.next_app_support import next_app_rig
from threeds_mcp.gdb import catch as catch_mod
from threeds_mcp.gdb.catch import packet_allowed
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown

pytestmark = pytest.mark.anyio


def test_next_app_mode_drops_four_packets() -> None:
    for packet in ("!", "vKill;4d", "vAttach;4d", "vRun;3030;31", "vRun"):
        assert packet_allowed(packet), packet  # the BASE mode still allows each
        assert not packet_allowed(packet, mode="next_app"), packet
    for packet in ("?", "c", "g", "D;4d", "Hg-1", "qSupported:multiprocess+", "m100,4", "vCont;c"):
        assert packet_allowed(packet, mode="next_app"), packet


async def test_caught_launch_connects_after_the_frame_without_bang(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        proc = await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=rig.close_app())
        session = rig.client.catch_session
        assert proc.pid == 77 and session is not None and session.mode == "next_app" and session.state == "running"
        assert rig.order == ["frame", "connect"]  # B1(c): the connect only after the OK
        await anyio.sleep(0.05)
        heads = [p.split(":")[0] for p in rig.next.log]
        assert heads[0] == "qSupported" and heads[1] == "?" and "c" in heads and "!" not in rig.next.log
        assert rig.next.forbidden == []
        assert rig.next.sent("c") == ["c"]
        assert rig.latches == []


async def test_uncaught_frame_never_touches_the_next_app_port(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        proc = await rig.client.launch_app("0MCPTEST", catch=False, frame=rig.frame(caught=False), close_app=None)
        assert proc.pid == 77 and rig.client.catch_session is None
        assert rig.order == ["frame"] and rig.next.connections == 0


async def test_catch_asked_but_the_frame_says_not_caught_is_unknown_never_catch_off(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-6a step 1 (review lf-asbuilt finding 1): a catch launch never settles as "running, catch off" with no pid check."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        with pytest.raises(Unknown):
            await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(caught=False), close_app=None)
        assert rig.client.catch_session is None and "catch off" not in rig.client.catch_note and rig.next.connections == 0


async def test_done_ok_catch_with_the_pid_unknown_matches_the_stop_pid_against_osdata(isolated_env, tmp_path, monkeypatch) -> None:
    """OP_QUERY done-ok settles a catch with no reply: the hook answers caught with pid 0; the BASE+3 stop pid must be the title's osdata pid."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        proc = await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(pid=0, add_process=False, listed=77), close_app=rig.close_app())
        session = rig.client.catch_session
        assert proc.pid == 77 and session is not None and session.mode == "next_app" and rig.order == ["frame", "connect"]


async def test_done_ok_catch_whose_stop_pid_is_not_the_titles_osdata_pid_is_unknown(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        with pytest.raises(Unknown) as caught:
            await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(pid=0, add_process=False, listed=99), close_app=None)  # the stub stops pid 77
        assert "osdata" in str(caught.value) and rig.client.catch_session is None


async def test_done_ok_catch_with_the_title_not_listed_is_unknown(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        with pytest.raises(Unknown):
            await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(pid=0, add_process=False), close_app=None)
        assert rig.client.catch_session is None


async def test_stop_pid_mismatch_closes_the_socket_and_is_unknown(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        with pytest.raises(Unknown) as caught:
            await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(pid=99), close_app=None)  # the stub stops pid 77
        assert "not the module's pid" in str(caught.value)
        assert rig.client.catch_session is None
        with anyio.fail_after(2):
            while rig.next._streams:
                await anyio.sleep(0.01)


async def test_connect_before_debug_blocks_is_unknown_not_a_hang(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        rig.next.debug_ready = anyio.Event()  # the next-app context holds no debug handle yet: ``?`` blocks
        with anyio.fail_after(10), pytest.raises(Unknown):
            await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=None)
        assert rig.client.catch_session is None


async def test_end_running_session_is_a_clean_d_ok_eof(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=rig.close_app())
        how = await rig.client.end_catch()
        session = rig.client.catch_session
        assert how == "detached" and session is not None and session.ended is not None and session.ended.why == "asked"
        await anyio.sleep(0.1)
        assert rig.latches == [] and rig.closed == 0  # the EOF after OK is the detach, never a loss; a plain end does not close the app
        assert rig.next.sent("D;4d") == ["D;4d"] and rig.next.forbidden == []


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_kill_running_caught_app_detaches_then_closes(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=rig.close_app())
        assert await rig.client.kill_app("0MCPTEST", rig.close_app()) is True  # the live session's own close_app runs
        assert rig.closed == 1 and rig.next.sent("D;4d") == ["D;4d"] and rig.next.forbidden == [] and rig.latches == []


async def _stopped(rig, *, fault: bool, close_app=None):  # noqa: ANN001, ANN202
    """Launch a caught app on the rig and wait until its session is stopped by a fault or by a breakpoint (the app is pid 77)."""
    await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=close_app or rig.close_app())
    if fault:
        await rig.next.push_fault(pid=77)
    else:
        await rig.next.push_break(0x100010, pid=77)
    session = rig.client.catch_session
    with anyio.fail_after(5):
        while session.state != "stopped":
            await anyio.sleep(0.02)
    return session


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_stopped_app_is_detached_then_closed_by_kill_app(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        session = await _stopped(rig, fault=False)
        assert await rig.client.kill_app("0MCPTEST", rig.close_app()) is True
        assert session.ended is not None and session.ended.why == "killed"
        assert rig.closed == 1 and rig.next.sent("D;") == ["D;4d"] and rig.next.forbidden == []  # LF-7 Q2: detach first, then the close


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_faulted_app_is_never_detached_by_kill_app(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-7c1 A3 (Q2): a fault-stopped app is never detached (D would run the faulting instruction again) and never closed."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        session = await _stopped(rig, fault=True)
        with pytest.raises(Refused) as caught:
            await rig.client.kill_app("0MCPTEST", rig.close_app())
        assert caught.value.reason is Reason.CATCH_STOPPED and "HOME" in str(caught.value) and "POWER" in str(caught.value).upper()
        assert session.ended is None and session.state == "stopped"
        assert rig.next.sent("D") == [] and rig.closed == 0 and rig.next.forbidden == []


async def test_faulted_app_is_never_detached_by_end_catch_kill(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-7c1 A3 + B1: ``end_catch(kill=True)`` of a fault-stopped app is refused the same way: no D, no APP_CLOSE."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        session = await _stopped(rig, fault=True)
        with pytest.raises(Refused) as caught:
            await rig.client.end_catch(kill=True)
        assert caught.value.reason is Reason.CATCH_STOPPED
        assert session.ended is None and rig.next.sent("D") == [] and rig.closed == 0 and rig.next.forbidden == []


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_end_catch_kill_of_a_break_stop_detaches_then_closes(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-7c1 B1: ``end_catch(kill=True)`` goes the way ``n3ds_kill`` does: D first (the detach is on the wire when the close runs), then the close."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        seen: list[bool] = []
        inner = rig.close_app()

        async def close() -> None:
            seen.append(rig.next.sent("D;") != [])
            await inner()

        session = await _stopped(rig, fault=False, close_app=close)
        assert await rig.client.end_catch(kill=True) == "killed"
        assert seen == [True] and session.ended is not None and rig.next.sent("D;") == ["D;4d"] and rig.next.forbidden == []


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_end_catch_close_failure_after_the_detach_propagates(isolated_env, tmp_path, monkeypatch) -> None:
    """A close that fails after the detach raises (never a silent "killed"); the app is then loose, which the error says."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        err = Failed(Reason.LINK_ERROR, "APP_CLOSE: ns error")
        await _stopped(rig, fault=False, close_app=rig.close_app(error=err))
        with pytest.raises(Failed):
            await rig.client.end_catch(kill=True)
        assert rig.next.sent("D;") == ["D;4d"] and rig.next.forbidden == []


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_end_catch_uses_the_callers_close_not_the_launch_one(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-7c1 B2: the ``close_app`` handed to ``end_catch`` runs; the launch-time one is only a fallback."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        launch_calls: list[str] = []
        late = rig.close_app()

        async def launch_close() -> None:
            launch_calls.append("launch")

        await _stopped(rig, fault=False, close_app=launch_close)
        assert await rig.client.end_catch(kill=True, close_app=late) == "killed"
        assert launch_calls == [] and rig.closed == 1


async def test_stopped_end_without_kill_is_refused_as_before(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=rig.close_app())
        await rig.next.push_fault(pid=77)
        session = rig.client.catch_session
        with anyio.fail_after(5):
            while session.state != "stopped":
                await anyio.sleep(0.02)
        with pytest.raises(Refused):
            await rig.client.end_catch()
        assert rig.closed == 0


async def test_eof_right_after_d_ok_is_not_a_loss_even_when_the_finish_is_slow(isolated_env, tmp_path, monkeypatch) -> None:
    """Fails when the ``_eof_expected`` guard in the reader is removed: the session finishes late, so the reader sees the EOF first."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=rig.close_app())
        session = rig.client.catch_session
        real_finish = type(session)._finish

        async def slow_finish(self, *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            await anyio.sleep(0.4)  # the reader polls again and meets the closed socket before ``ended`` is set
            return await real_finish(self, *args, **kwargs)

        monkeypatch.setattr(type(session), "_finish", slow_finish)
        assert await rig.client.end_catch() == "detached"
        await anyio.sleep(0.2)
        assert rig.latches == [] and session.ended is not None and session.ended.why == "asked"
