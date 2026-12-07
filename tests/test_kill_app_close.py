"""LF-4: ``n3ds_kill`` on an application goes through APP_CLOSE, never ``k``/``vKill`` (LAUNCH-FIX-PLAN section 5, close state table)."""

from __future__ import annotations

import anyio
import pytest

from tests.fakes.gdb import StubProcess
from tests.next_app_support import TITLE, next_app_rig
from tests.test_launch_link import Man, counts, hooks
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.server.results import Failed, Reason, Refused

pytestmark = pytest.mark.anyio


async def test_uncaught_close_is_app_close_then_a_list_proof(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, caught=False))
        await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        assert await arming.kill(None, Man()) is True  # type: ignore[arg-type]
        assert c["close"] == [TITLE] and rig.g.stub.sent("vKill") == [] and rig.g.stub.sent("k") == [] and rig.g.stub.sent("vAttach") == []
        assert "0mcptest" not in rig.client._owned


async def test_app_close_ok_but_still_listed_is_false(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, caught=False))
        await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        stale = rig.close_app(remove=False)

        async def close_app(s, title):
            c["close"].append(title)
            await stale()

        h = hooks(rig, c)
        arming = LaunchArming(rig.client, type(h)(h.owned, h.arm, h.disarm, h.launch_app, close_app))
        assert await arming.kill(None, Man()) is False  # type: ignore[arg-type]  # a stale process the module cannot reach stays listed


async def test_close_error_propagates_and_keeps_ownership(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c, caught=False))
        await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        h = hooks(rig, c)

        async def close_app(s, title):
            raise Failed(Reason.LINK_ERROR, "APP_CLOSE: not found")

        arming = LaunchArming(rig.client, type(h)(h.owned, h.arm, h.disarm, h.launch_app, close_app))
        with pytest.raises(Failed):
            await arming.kill(None, Man())  # type: ignore[arg-type]
        assert "0mcptest" in rig.client._owned


async def test_close_of_a_process_this_server_did_not_launch_is_refused(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c))
        rig.g.stub.processes.append(StubProcess(55, "0MCPTEST"))
        with pytest.raises(Refused):
            await arming.kill(None, Man())  # type: ignore[arg-type]
        assert c["close"] == []


async def test_kill_of_a_caught_app_goes_through_its_session(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c))
        await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        await rig.next.push_break(0x100010, pid=77)
        session = rig.client.catch_session
        with anyio.fail_after(5):
            while session.state != "stopped":
                await anyio.sleep(0.02)
        assert await arming.kill(None, Man()) is True  # type: ignore[arg-type]
        assert c["close"] == [TITLE] and session.ended is not None and rig.next.forbidden == []


async def test_without_the_flag_the_client_refuses_app_close(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch, flag=False) as rig:
        with pytest.raises(Refused) as caught:
            await rig.client.kill_app("0MCPTEST", rig.close_app())
        assert caught.value.reason is Reason.FLAG_OFF


async def test_stopped_next_app_catch_is_detached_before_any_close_and_never_killed(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-7 ruling Q2 (review M2): ``D;pid`` goes out before the APP_CLOSE frame, and no ``vKill``/``k`` is sent anywhere."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        seen_before_close: list[bool] = []
        h = hooks(rig, c)

        async def close_app(s, title):
            seen_before_close.append(rig.next.sent("D;") != [])  # the detach is already on the wire when the close starts
            await h.close_app(s, title)

        arming = LaunchArming(rig.client, type(h)(h.owned, h.arm, h.disarm, h.launch_app, close_app))
        await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        await rig.next.push_break(0x100010, pid=77)
        session = rig.client.catch_session
        with anyio.fail_after(5):
            while session.state != "stopped":
                await anyio.sleep(0.02)
        assert await arming.kill(None, Man()) is True  # type: ignore[arg-type]
        assert seen_before_close == [True] and c["close"] == [TITLE]
        assert rig.next.forbidden == [] and rig.g.stub.sent("vKill") == [] and rig.g.stub.sent("k") == []


async def test_kill_of_a_fault_stopped_app_is_refused_with_no_detach_and_no_close(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-7c1 A3: a faulted app is never detached (D would resume the faulting thread) and never closed: 'close it from HOME, or hold POWER'."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, hooks(rig, c))
        await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        await rig.next.push_fault(pid=77)
        session = rig.client.catch_session
        with anyio.fail_after(5):
            while session.state != "stopped":
                await anyio.sleep(0.02)
        with pytest.raises(Refused) as caught:
            await arming.kill(None, Man())  # type: ignore[arg-type]
        assert caught.value.reason is Reason.CATCH_STOPPED and "HOME" in str(caught.value)
        assert c["close"] == [] and rig.next.sent("D") == [] and session.ended is None and rig.next.forbidden == []
