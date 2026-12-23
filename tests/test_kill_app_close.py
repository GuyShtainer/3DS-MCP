"""LF-4: ``n3ds_kill`` on an application goes through APP_CLOSE, never ``k``/``vKill`` (LAUNCH-FIX-PLAN section 5, close state table)."""

from __future__ import annotations

import dataclasses

import anyio
import pytest

from tests.fakes.gdb import StubProcess
from tests.next_app_support import TITLE, next_app_rig
from tests.test_launch_link import Man, counts, hooks
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.tools import end_catch_checked
from threeds_mcp.install.link_launch import CLOSE_FROM_HOME_TEXT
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


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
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


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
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


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_without_the_flag_the_client_refuses_app_close(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch, flag=False) as rig:
        with pytest.raises(Refused) as caught:
            await rig.client.kill_app("0MCPTEST", rig.close_app())
        assert caught.value.reason is Reason.FLAG_OFF


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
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


# LF-CLOSE: keeps the old detach-then-close mechanics alive with a fake hook; no real console route reaches it (the module refuses every close).
async def test_catch_end_close_runs_on_the_calling_tools_session_not_the_launch_one(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-7c1 B2: the close of ``n3ds_catch_end(kill_if_stopped)`` gets the END call's GateSession (its effect mark, HOME press and deadline), never the finished launch one."""
    from threeds_mcp.gdb.tools import end_catch_checked  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        seen: list[object] = []
        h = hooks(rig, c)

        async def close_app(s, title):
            seen.append(s)
            await h.close_app(s, title)

        arming = LaunchArming(rig.client, type(h)(h.owned, h.arm, h.disarm, h.launch_app, close_app))
        launch_session, end_session = object(), object()
        await arming.launch(launch_session, Man(), catch=True)  # type: ignore[arg-type]
        await rig.next.push_break(0x100010, pid=77)
        session = rig.client.catch_session
        with anyio.fail_after(5):
            while session.state != "stopped":
                await anyio.sleep(0.02)
        result = await end_catch_checked(rig.client, arming, end_session, kill_if_stopped=True)  # type: ignore[arg-type]
        assert not result.is_error and seen == [end_session] and c["close"] == [TITLE]


async def test_n3ds_kill_budget_covers_two_closes_and_the_home_press(isolated_env, tmp_path) -> None:
    """LF-7c1 m5: on the link route the deadline is >= detach + two APP_CLOSE calls + a HOME press + the list proof + the DISARM step; stock stays 4 RSP timeouts."""
    from tests.catch_support import catch_client  # noqa: PLC0415
    from threeds_mcp.gdb import build_gdb_tools  # noqa: PLC0415
    from threeds_mcp.gdb import tools as gdb_tools  # noqa: PLC0415
    from threeds_mcp.link import client as link_client  # noqa: PLC0415
    from threeds_mcp.server.linkrun import FILE_MARGIN_S  # noqa: PLC0415

    assert gdb_tools.APP_CLOSE_STEP_S >= link_client.APP_CLOSE_ASK_S + FILE_MARGIN_S  # the copied numbers keep up with their sources
    assert gdb_tools.HOME_STEP_S >= 1.5 + 3.0  # the formula keeps its HOME term (the touch route needs it)
    async with catch_client(tmp_path) as rig:
        console, rsp = rig.g.rig.console, rig.g.rig.console.calibration.param("rsp_timeout_s")
        linked = {s.name: s for s in build_gdb_tools(console, rig.g.client, link_hooks=gdb_tools.LinkHooks(None, None, None))}  # type: ignore[arg-type]
        stock = {s.name: s for s in build_gdb_tools(console, rig.g.client)}
        need = 3 * rsp + 2 * (link_client.APP_CLOSE_ASK_S + FILE_MARGIN_S) + gdb_tools.HOME_STEP_S + gdb_tools.LINK_STEP_S
        assert linked["n3ds_kill"].budget({}).deadline_s >= need
        assert stock["n3ds_kill"].budget({}).deadline_s == 4 * rsp


async def test_a_deadline_inside_the_catch_end_close_is_unknown_and_latched_never_failed(isolated_env, tmp_path, monkeypatch) -> None:
    """LF-9 step 3 (LF-7 B2): the close of ``n3ds_catch_end(kill_if_stopped)`` runs on the calling tool's own GateSession, so its effect
    mark is on the session the gate is watching: a real deadline in the close answers UNKNOWN (latched), never FAILED deadline. This
    already held after LF-7c1 B2 (the close hook gets the end call's session); the test pins it."""
    from tests.server_helpers import build  # noqa: PLC0415
    from threeds_mcp.gdb.tools import end_catch_forced  # noqa: PLC0415
    from threeds_mcp.server.deadlines import ToolBudget  # noqa: PLC0415
    from threeds_mcp.server.spec import Kind, ToolSpec  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        h = hooks(rig, c)
        launch_session = object()

        async def close_app(s, title):
            c["close"].append(title)
            s.mark_effect_pending("APP_CLOSE may be under way")  # what the real close hook does on the session it is given
            await anyio.sleep_forever()  # ... and the console never answers: the call's deadline fires

        arming = LaunchArming(rig.client, type(h)(h.owned, h.arm, h.disarm, h.launch_app, close_app))
        await arming.launch(launch_session, Man(), catch=True)  # type: ignore[arg-type]
        await rig.next.push_break(0x100010, pid=77)
        live = rig.client.catch_session
        with anyio.fail_after(5):
            while live.state != "stopped":
                await anyio.sleep(0.02)

        async def n3ds_t_catch_end(session):
            return await end_catch_forced(rig.client, arming, session, kill_if_stopped=True)

        gate = build(specs=[ToolSpec("n3ds_t_catch_end", n3ds_t_catch_end, Kind.CONSOLE, "", ToolBudget(0.3, 1.0))])
        text = await gate.text("n3ds_t_catch_end")
        assert c["close"] == [TITLE]
        assert text.startswith("LATCH SET") and "UNKNOWN" in text and "FAILED deadline" not in text, text
        assert gate.rig.guard.latch_reason, "the latch was not written"


# ---- LF-CLOSE: the hooks carry a close refusal; n3ds_kill sends nothing and reads the process list ------------------------------
def refusing(rig, c, **kw):
    """The rig's hooks with the real refusal text set (the field the real ``build_link_hooks`` fills)."""
    return dataclasses.replace(hooks(rig, c, **kw), close_refusal=CLOSE_FROM_HOME_TEXT)


async def wait_stopped(session) -> None:
    with anyio.fail_after(5):
        while session.state != "stopped":
            await anyio.sleep(0.02)


async def test_kill_with_a_close_refusal_and_the_app_listed_is_refused_and_sends_nothing(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, refusing(rig, c, caught=False))
        await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        with pytest.raises(Refused) as caught:
            await arming.kill(None, Man())  # type: ignore[arg-type]
        assert caught.value.reason is Reason.CLOSE_FROM_HOME and "HOME" in str(caught.value)
        assert c["close"] == [] and rig.closed == 0 and rig.g.stub.sent("D") == [] and rig.g.stub.sent("vKill") == [] and rig.g.stub.sent("k") == []
        assert "0mcptest" in rig.client._owned and any(p.name == "0MCPTEST" for p in rig.g.stub.processes)


async def test_kill_with_a_close_refusal_and_the_title_not_listed_is_ended(isolated_env, tmp_path, monkeypatch) -> None:
    """The kit undo's "not listed => ended" path on the real arming and client: the human closed it from HOME, nothing is sent."""
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, refusing(rig, c, caught=False))
        await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        rig.g.stub.processes[:] = [p for p in rig.g.stub.processes if p.name != "0MCPTEST"]  # the hand close
        assert await arming.kill(None, Man()) is True  # type: ignore[arg-type]
        assert "0mcptest" not in rig.client._owned and c["close"] == [] and rig.closed == 0 and rig.g.stub.sent("D") == []


async def test_kill_with_a_close_refusal_and_a_live_catch_of_it_is_refused_and_keeps_the_catch(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, refusing(rig, c))
        await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        session = rig.client.catch_session
        with pytest.raises(Refused) as caught:
            await arming.kill(None, Man())  # type: ignore[arg-type]
        assert caught.value.reason is Reason.CLOSE_FROM_HOME and "n3ds_catch_end" in str(caught.value)
        assert session.ended is None and rig.client.catch_session is session and rig.next.sent("D") == [] and c["close"] == []


async def test_catch_end_kill_if_stopped_on_a_breakpoint_with_a_close_refusal_refuses_before_the_detach(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, refusing(rig, c))
        await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        await rig.next.push_break(0x100010, pid=77)
        session = rig.client.catch_session
        await wait_stopped(session)
        with pytest.raises(Refused) as caught:
            await end_catch_checked(rig.client, arming, object(), kill_if_stopped=True)  # type: ignore[arg-type]
        text = str(caught.value)
        assert caught.value.reason is Reason.CLOSE_FROM_HOME and "n3ds_continue" in text and "n3ds_step_over_break" in text
        assert rig.next.sent("D") == [] and session.state == "stopped" and session.ended is None
        assert c["disarm"] == 0 and c["close"] == []  # no DISARM, no close


async def test_catch_end_kill_if_stopped_on_a_fault_is_still_catch_stopped(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, refusing(rig, c))
        await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        await rig.next.push_fault(pid=77)
        session = rig.client.catch_session
        await wait_stopped(session)
        with pytest.raises(Refused) as caught:
            await end_catch_checked(rig.client, arming, object(), kill_if_stopped=True)  # type: ignore[arg-type]
        assert caught.value.reason is Reason.CATCH_STOPPED  # the new guard did not fire
        assert rig.next.sent("D") == [] and session.ended is None and c["close"] == []


async def test_catch_end_of_a_running_next_app_with_a_close_refusal_still_detaches(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        c = counts()
        arming = LaunchArming(rig.client, refusing(rig, c))
        await arming.launch(None, Man(), catch=True)  # type: ignore[arg-type]
        result = await end_catch_checked(rig.client, arming, object(), kill_if_stopped=True)  # type: ignore[arg-type]
        assert not result.is_error and result.text.startswith("catch ended")
        assert rig.next.sent("D") != [] and c["close"] == [] and rig.closed == 0


# ---- CLOSE-SWITCH part B: the effect mark around the hand close -------------------------------------------------------------
class MarkSession:
    """Stands in for the gate session: records the effect mark that ``close_by_hand`` sets and clears."""

    def __init__(self) -> None:
        self.effect_pending: str | None = None
        self.marks: list[tuple[str, object]] = []

    def mark_effect_pending(self, text: str, reason=None) -> None:
        self.effect_pending = text
        self.marks.append((text, reason))

    def clear_effect_pending(self) -> None:
        self.effect_pending = None


async def _hand_arming(rig, hand_close):
    arming = LaunchArming(rig.client, dataclasses.replace(refusing(rig, counts(), caught=False), hand_close=hand_close))
    await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
    return arming


async def test_close_by_hand_marks_after_the_order_and_clears_only_when_the_fresh_list_was_read(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        session = MarkSession()
        seen: list[str | None] = []
        leave = rig.close_app()

        async def hand_close(s, title):
            seen.append(s.effect_pending)  # nothing is marked before the order is accepted
            await leave()

        arming = await _hand_arming(rig, hand_close)
        assert await arming.close_by_hand(session, Man()) == "closed"  # type: ignore[arg-type]
        assert seen == [None] and len(session.marks) == 1 and session.effect_pending is None


async def test_close_by_hand_with_the_app_still_listed_answers_listed_and_clears_the_mark(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        session = MarkSession()

        async def hand_close(s, title):
            return None  # the order was accepted, the app stays

        arming = await _hand_arming(rig, hand_close)
        assert await arming.close_by_hand(session, Man()) == "listed"  # type: ignore[arg-type]
        assert len(session.marks) == 1 and session.effect_pending is None


async def test_close_by_hand_with_an_unreadable_second_list_is_unknown_and_the_mark_stays(isolated_env, tmp_path, monkeypatch) -> None:
    from threeds_mcp.gdb.client import GdbError  # noqa: PLC0415
    from threeds_mcp.server.results import Unknown  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        session = MarkSession()

        async def hand_close(s, title):
            async def unreadable():
                raise GdbError("the list cannot be read")

            rig.client._list = unreadable  # type: ignore[method-assign]

        arming = await _hand_arming(rig, hand_close)
        with pytest.raises(Unknown):
            await arming.close_by_hand(session, Man())  # type: ignore[arg-type]
        assert session.effect_pending is not None


async def test_a_deadline_between_the_close_order_and_the_fresh_list_is_unknown_and_latched_never_failed(isolated_env, tmp_path, monkeypatch) -> None:
    from tests.server_helpers import build  # noqa: PLC0415
    from threeds_mcp.server.deadlines import ToolBudget  # noqa: PLC0415
    from threeds_mcp.server.spec import Kind, ToolSpec  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:

        async def hand_close(s, title):
            async def hangs():
                await anyio.sleep_forever()

            rig.client._list = hangs  # type: ignore[method-assign]  # the order was accepted, then the list never comes

        arming = await _hand_arming(rig, hand_close)

        async def n3ds_t_hand(session):
            return await arming.close_by_hand(session, Man())  # type: ignore[arg-type]

        gate = build(specs=[ToolSpec("n3ds_t_hand", n3ds_t_hand, Kind.CONSOLE, "", ToolBudget(0.3, 1.0))])
        text = await gate.text("n3ds_t_hand")
        assert text.startswith("LATCH SET") and "UNKNOWN" in text and "FAILED deadline" not in text, text
        assert gate.rig.guard.latch_reason, "the latch was not written"


# ---- CLOSE-SWITCH part B: only the client's own n3ds_kill call may send the close --------------------------------------------
class CallSession(MarkSession):
    """A gate session reduced to what ``n3ds_kill`` reads: its spec name and the call's ``by_client`` marker."""

    def __init__(self, name: str, by_client: bool) -> None:
        super().__init__()
        from types import SimpleNamespace  # noqa: PLC0415

        self.spec, self.call = SimpleNamespace(name=name), SimpleNamespace(by_client=by_client)


async def _kill_as(rig, session) -> tuple[object, list[str]]:
    from threeds_mcp.gdb import build_gdb_tools  # noqa: PLC0415

    sent: list[str] = []
    leave = rig.close_app()

    async def hand_close(s, title):
        sent.append(title)
        await leave()

    arming = await _hand_arming(rig, hand_close)
    specs = {s.name: s for s in build_gdb_tools(rig.g.rig.console, rig.client, link_hooks=arming._hooks, arming=arming)}
    return await specs["n3ds_kill"].fn(session, target="testapp"), sent


async def test_n3ds_kill_sends_the_close_only_for_the_clients_own_call(isolated_env, tmp_path, monkeypatch) -> None:
    from threeds_mcp.server.results import CLOSED_CARD_TEXT  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        result, sent = await _kill_as(rig, CallSession("n3ds_kill", True))
        assert not result.is_error and CLOSED_CARD_TEXT in result.text and sent == [TITLE]  # type: ignore[attr-defined]


@pytest.mark.parametrize(("name", "by_client"), [("n3ds_kill", False), ("n3ds_t_borrow", True)])
async def test_n3ds_kill_refuses_a_call_that_is_not_the_clients_own_and_sends_nothing(isolated_env, tmp_path, monkeypatch, name, by_client) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        with pytest.raises(Refused) as caught:
            await _kill_as(rig, CallSession(name, by_client))
        assert caught.value.reason is Reason.CLOSE_FROM_HOME and rig.closed == 0


# ---- AU4FIX M4: a close we ordered is on record; an app gone after it is not "closed from HOME" ------------------------------
async def _kill_twice(rig, first_exc, second: CallSession, *, leave_after_first: bool = True):
    """First direct kill: ``hand_close`` ends the app (when asked) and raises ``first_exc``. Then ``second`` calls ``n3ds_kill``."""
    from threeds_mcp.gdb import build_gdb_tools  # noqa: PLC0415

    leave = rig.close_app()

    async def hand_close(s, title):
        if leave_after_first:
            await leave()
        if first_exc is not None:
            raise first_exc

    arming = await _hand_arming(rig, hand_close)
    specs = {s.name: s for s in build_gdb_tools(rig.g.rig.console, rig.client, link_hooks=arming._hooks, arming=arming)}
    with pytest.raises(type(first_exc)):
        await specs["n3ds_kill"].fn(CallSession("n3ds_kill", True), target="testapp")
    return await specs["n3ds_kill"].fn(second, target="testapp"), specs, arming


async def test_m4a_a_close_that_failed_after_the_app_left_is_not_reported_as_closed_from_home(isolated_env, tmp_path, monkeypatch) -> None:
    from threeds_mcp.server.results import CLOSED_CARD_TEXT  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        result, _, _ = await _kill_twice(rig, Failed(Reason.LINK_ERROR, "APP_CLOSE: 0x4503"), CallSession("n3ds_kill", True))
        assert not result.is_error and CLOSED_CARD_TEXT in result.text and "closed from HOME" not in result.text, result.text  # type: ignore[attr-defined]


async def test_m4b_the_same_when_the_order_was_answered_but_the_list_still_showed_the_app(isolated_env, tmp_path, monkeypatch) -> None:
    from threeds_mcp.server.results import CLOSED_CARD_TEXT  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        leave = rig.close_app()

        async def hand_close(s, title):
            return None  # accepted; the app is still listed (a slow exit)

        from threeds_mcp.gdb import build_gdb_tools  # noqa: PLC0415

        arming = await _hand_arming(rig, hand_close)
        specs = {s.name: s for s in build_gdb_tools(rig.g.rig.console, rig.client, link_hooks=arming._hooks, arming=arming)}
        first = await specs["n3ds_kill"].fn(CallSession("n3ds_kill", True), target="testapp")
        assert first.is_error  # type: ignore[attr-defined]  # "listed"
        await leave()  # it ended a moment later
        result = await specs["n3ds_kill"].fn(CallSession("n3ds_kill", True), target="testapp")
        assert not result.is_error and CLOSED_CARD_TEXT in result.text and "closed from HOME" not in result.text, result.text  # type: ignore[attr-defined]


async def test_m4c_the_second_call_from_an_automatic_caller_says_the_same(isolated_env, tmp_path, monkeypatch) -> None:
    from threeds_mcp.server.results import CLOSED_CARD_TEXT  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        result, _, _ = await _kill_twice(rig, Failed(Reason.LINK_ERROR, "APP_CLOSE: 0x4503"), CallSession("n3ds_kill", False))
        assert not result.is_error and CLOSED_CARD_TEXT in result.text and "closed from HOME" not in result.text, result.text  # type: ignore[attr-defined]


async def test_m4d_a_refusal_with_nothing_closed_then_a_person_closing_from_home_still_says_closed_from_home(isolated_env, tmp_path, monkeypatch) -> None:
    from threeds_mcp.gdb import build_gdb_tools  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        leave = rig.close_app()

        async def hand_close(s, title):
            raise Refused(Reason.CLOSE_FROM_HOME, "the module refuses closes")

        arming = await _hand_arming(rig, hand_close)
        specs = {s.name: s for s in build_gdb_tools(rig.g.rig.console, rig.client, link_hooks=arming._hooks, arming=arming)}
        with pytest.raises(Refused):
            await specs["n3ds_kill"].fn(CallSession("n3ds_kill", True), target="testapp")
        await leave()  # the person closes it from HOME
        result = await specs["n3ds_kill"].fn(CallSession("n3ds_kill", True), target="testapp")
        assert not result.is_error and "not running (closed from HOME)" in result.text, result.text  # type: ignore[attr-defined]


async def test_m4e_a_new_launch_drops_the_old_close_mark(isolated_env, tmp_path, monkeypatch) -> None:
    async with next_app_rig(tmp_path, monkeypatch) as rig:
        _, _, arming = await _kill_twice(rig, Failed(Reason.LINK_ERROR, "APP_CLOSE: 0x4503"), CallSession("n3ds_kill", True))
        assert rig.client.close_was_ordered("testapp")
        await arming.launch(None, Man(), catch=False)  # type: ignore[arg-type]
        assert not rig.client.close_was_ordered("testapp")


async def test_n3ds_kill_run_as_a_recipe_step_through_a_real_gate_never_sends_the_close(isolated_env, tmp_path, monkeypatch) -> None:
    """AU4FIX item 8: the unit tests above fake the call marker; here the real ``Gate.run_step`` builds the token (``by_client`` False)."""
    from tests.test_gate_run_step import Rigged, line_kind, sp  # noqa: PLC0415
    from threeds_mcp.gdb import build_gdb_tools  # noqa: PLC0415

    async with next_app_rig(tmp_path, monkeypatch) as rig:
        sent: list[str] = []

        async def hand_close(s, title):
            sent.append(title)

        arming = await _hand_arming(rig, hand_close)
        real = {s.name: s for s in build_gdb_tools(rig.g.rig.console, rig.client, link_hooks=arming._hooks, arming=arming)}["n3ds_kill"]
        step = sp("n3ds_kill", lambda session: real.fn(session, target="testapp"))

        async def body(r, session):
            out = await r.step(session, "n3ds_kill")
            assert out.result is not None and out.result.is_error, out
            return out.result

        r = Rigged([step], body)
        await r.run()
        assert sent == [] and rig.closed == 0
        assert line_kind(r.child_lines()[-1])[1] == Reason.CLOSE_FROM_HOME.value, r.child_lines()
