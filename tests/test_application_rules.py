"""LF-6a steps 2 and 3 (review lf-asbuilt findings 2 and 3): vRun, ``k`` and ``vKill`` are never used on an SD application (title high word
00040000). ``link_launch_app`` does not open the vRun route (only the retired ``gdb_launch_vrun`` does, and never for an application), and
an application is closed through APP_CLOSE. The conftest fixture that lets the older mechanics tests drive the test app is off here."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.catch_support import catch_client
from tests.next_app_support import TITLE, next_app_rig
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.client import GdbClient
from threeds_mcp.gdb.tools import LinkHooks, kill_allowed
from threeds_mcp.server.results import Reason, Refused

pytestmark = [pytest.mark.anyio, pytest.mark.application_rules]


class Man:
    name, process_name, title_id = "testapp", "0MCPTEST", TITLE


def no_link_hooks(closed: list[str]) -> LinkHooks:
    async def owned(s, t):
        return True

    async def arm(s):
        return False

    async def disarm(s):
        return ""

    async def launch_app(s, title, catch):
        raise AssertionError("not reached")

    async def close_app(s, title):
        closed.append(title)

    return LinkHooks(owned, arm, disarm, launch_app, close_app)


async def test_link_launch_app_alone_never_opens_vrun(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach",)) as rig:  # no link flag, no vRun flag
        with pytest.raises(Refused) as err:
            await rig.g.client.launch("0MCPTEST")
        assert err.value.reason is Reason.FLAG_OFF and rig.g.stub.sent("vRun") == []
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill", "link_launch_app")) as rig:  # the helper adds the vRun flag; take it away again
        rig.g.client._calibration = SimpleNamespace(flag=lambda n: n != "gdb_launch_vrun", param=rig.g.client._calibration.param)
        with pytest.raises(Refused) as err:
            await rig.g.client.launch("0MCPTEST")
        assert err.value.reason is Reason.FLAG_OFF and "gdb_launch_vrun" in str(err.value) and rig.g.stub.sent("vRun") == []


async def test_vrun_of_an_application_is_refused_even_with_its_flag(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_launch_vrun")) as rig:
        with pytest.raises(Refused) as err:
            await rig.g.client.launch("0MCPTEST", catch=True)
        assert err.value.reason is Reason.LINK_UNSUPPORTED and rig.g.stub.sent("vRun") == []


async def test_arming_falls_back_to_vrun_for_no_hooks_and_is_refused_for_an_application(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_launch_vrun")) as rig:  # link flag off: the route is off, vRun is the fallback
        arming = LaunchArming(rig.g.client, no_link_hooks([]))
        assert arming.link_route(Man()) is False
        with pytest.raises(Refused) as err:
            await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        assert err.value.reason is Reason.LINK_UNSUPPORTED and rig.g.stub.sent("vRun") == []


async def test_k_of_an_application_is_refused_before_any_packet(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill")) as rig:  # n3ds_kill with the link flag off
        rig.g.client._owned.add("0mcptest")
        with pytest.raises(Refused) as err:
            await rig.g.client.kill("testapp")
        assert err.value.reason is Reason.FLAG_OFF and "closes are refused" in str(err.value) and "close it from HOME" in str(err.value)
        assert rig.g.stub.sent("vAttach") == [] and rig.g.stub.sent("vKill") == [] and rig.g.stub.sent("k") == []


async def vrun_session(rig, monkeypatch):
    """A caught vRun session of the test app (the legacy launch, with the application rule lifted for it), then the rule back on."""
    with monkeypatch.context() as legacy:
        legacy.setattr(GdbClient, "_is_application", staticmethod(lambda manifest: False))
        await rig.g.client.launch("0MCPTEST", catch=True)
    session = rig.g.client.catch_session
    assert session is not None and session.mode == "vrun"
    session.application = True
    return session


async def test_kill_of_a_running_vrun_application_session_detaches_then_closes_never_vkill(isolated_env, tmp_path, monkeypatch) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill", "gdb_launch_vrun")) as rig:
        await vrun_session(rig, monkeypatch)
        closed: list[str] = []

        async def close_app() -> None:
            closed.append("close")
            rig.g.stub.processes[:] = [p for p in rig.g.stub.processes if p.name != "0MCPTEST"]

        assert await rig.g.client._kill_caught(rig.g.client.catch_session, rig.g.client.resolve_target("testapp"), close_app) is True
        assert closed == ["close"] and rig.g.stub.sent("vKill") == [] and rig.g.stub.sent("k") == []
        assert rig.g.stub.sent("D") != []  # the checked detach came first


async def test_kill_of_a_vrun_application_session_without_close_app_is_refused(isolated_env, tmp_path, monkeypatch) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill", "gdb_launch_vrun")) as rig:
        session = await vrun_session(rig, monkeypatch)
        with pytest.raises(Refused):
            await rig.g.client._kill_caught(session, rig.g.client.resolve_target("testapp"))
        assert rig.g.stub.sent("vKill") == []


async def test_catch_end_kill_is_not_allowed_for_a_vrun_application_but_is_for_a_next_app_one(isolated_env, tmp_path, monkeypatch) -> None:
    calibration = SimpleNamespace(flag=lambda name: True)
    assert kill_allowed(SimpleNamespace(application=True, mode="vrun"), calibration) is False
    assert kill_allowed(SimpleNamespace(application=True, mode="next_app"), calibration) is True  # APP_CLOSE, never vKill
    assert kill_allowed(SimpleNamespace(application=False, mode="vrun"), calibration) is True
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill", "gdb_launch_vrun")) as rig:
        await vrun_session(rig, monkeypatch)
        with pytest.raises(Refused):
            await rig.g.client.end_catch(kill=True)
        assert rig.g.stub.sent("vKill") == []


async def test_kill_of_a_next_app_session_still_goes_through_close_app(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        await rig.client.launch_app("0MCPTEST", catch=True, frame=rig.frame(), close_app=rig.close_app())
        assert await rig.client.kill_app("0MCPTEST", rig.close_app()) is True
        assert rig.closed == 1 and rig.next.forbidden == []


async def test_a_not_listed_handover_of_a_vrun_application_session_sends_no_vkill(isolated_env, tmp_path, monkeypatch) -> None:
    """C1-E 6 (the LF-6a residual): ``_handover``'s "not listed" path ended the session with ``kill_if_stopped``, which sent ``vKill``."""
    from threeds_mcp.gdb.catch import CatchSession
    from threeds_mcp.server.results import Unknown

    calls = {"n": 0}

    def application_after_the_launch_check(manifest) -> bool:  # type: ignore[no-untyped-def]
        calls["n"] += 1
        return calls["n"] > 1  # launch()'s own refusal sees False; the handover's ``session.application`` sees True

    async def empty_osdata(self, annex: str = "processes") -> str:  # type: ignore[no-untyped-def]
        return '<osdata type="processes"></osdata>'  # the app is not in the stopped session's process list

    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill", "gdb_launch_vrun")) as rig:
        monkeypatch.setattr(GdbClient, "_is_application", staticmethod(application_after_the_launch_check))
        monkeypatch.setattr(CatchSession, "osdata", empty_osdata)
        rig.g.stub.processes[:] = [p for p in rig.g.stub.processes if p.name != "0MCPTEST"]
        with pytest.raises(Unknown):  # the app may be stopped under a lost session: UNKNOWN, never a plain error
            await rig.g.client.launch("0MCPTEST", catch=True)
        assert rig.g.stub.sent("vKill") == [] and rig.g.stub.sent("k") == [], "an application is never vKilled"
