"""Every latch says what kind it is (UN-U3a-2, item mcp-354): the class is read back from the record on disk."""

from __future__ import annotations

import functools
import json
import os

import anyio
import anyio.lowlevel
import pytest

from tests.server_helpers import PRESS, Harness, build
from tests.test_guard_engine import FakeClock
from tests.test_mc1b2_groups import FileGuard
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.gdb.client import HaltExpired
from threeds_mcp.guard import GuardEngine, GuardServer
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_entries
from threeds_mcp.run import RecordError
from threeds_mcp.server.results import Failed, Reason, Refused, ResultClass, Unknown, failed, ok, unknown
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.unattended.rules import Peer

pytestmark = pytest.mark.anyio


def pending_classes() -> list[str]:
    return [entry.cls for entry in read_entries(state_dir() / PENDING_LATCH_FILE) or []]


async def test_c1_the_socket_op_of_a_protocol_3_guard_carries_the_class(isolated_env, tmp_path):
    """Red when the ``class`` key is dropped."""
    engine = GuardEngine([].append, FakeClock(), lambda: 5000.0, host="192.0.2.1", state=tmp_path / "n1", console_id="n1",
                         pid_alive=lambda pid: True, sleep=lambda s: None)  # fmt: skip
    engine.add_console("o3", [].append, "192.0.2.3", tmp_path / "o3")
    server = GuardServer(engine, guard_socket_path(), peer_of=lambda conn: Peer(os.getpid(), os.getuid(), "/"))
    server.start()
    try:
        assert await AsyncGuard().latch("n1", "A", cls="install") is True
    finally:
        server.close()
    assert json.loads((tmp_path / "n1" / "latch.json").read_text(encoding="utf-8"))["class"] == "install"


async def test_c1_a_protocol_2_guard_is_sent_no_class_key(isolated_env, monkeypatch):
    """Red when the key is always sent."""
    sent: list[dict] = []

    async def fake_exchange(self, request, timeout):
        sent.append(request)
        return {"ok": True, "persisted": True}

    monkeypatch.setattr(AsyncGuard, "_exchange", fake_exchange)
    assert await AsyncGuard().latch("n1", "A", cls="install") is True
    assert sent[-1] == {"op": "latch", "reason": "A"}


@pytest.mark.parametrize("way", ["latch_from_task", "latch_from_thread", "_latch_outside_session"])
async def test_c2_the_class_reaches_the_pending_file_when_the_guard_is_gone(isolated_env, way):
    """Red when ``cls`` is not handed on."""
    h = build()
    h.gate.console.guard = DownGuard()
    if way == "latch_from_task":
        await h.gate.latch_from_task("n1", "boom", "x", cls="install")
    elif way == "latch_from_thread":
        h.gate.latch_from_thread("boom", cls="install")
    else:
        await h.gate._latch_outside_session("boom", cls="install")  # noqa: SLF001
    assert pending_classes() == ["install"]


async def test_c2_a_job_thread_hands_the_class_over_the_event_loop(isolated_env):
    """Red when the hop to the loop drops ``cls``."""
    h = build()
    h.gate.console.guard = DownGuard()
    h.gate._token = anyio.lowlevel.current_token()  # noqa: SLF001 - what a gated call leaves behind
    await anyio.to_thread.run_sync(functools.partial(h.gate.latch_from_thread, "boom", cls="link_write"))
    assert pending_classes() == ["link_write"]


def tool(name, body, budget=None, **kw) -> Harness:
    """A harness with one console tool of that name, its guard a down one: every latch lands in the pending file."""
    h = build(specs=[ToolSpec(name, body, Kind.CONSOLE, "", budget or ToolBudget.of(5.0), **kw)])
    h.gate.console.guard = FileGuard()
    return h


async def marked_then_bug(session):
    session.mark_effect_pending("it may have happened")
    raise ZeroDivisionError


@pytest.mark.parametrize(("name", "cls"), [
    ("n3ds_title_install", "install"), ("n3ds_title_delete", "install"), ("n3ds_put", "link_write"), ("n3ds_rm", "link_write"),
    ("n3ds_mkdir", "link_write"), ("n3ds_rename", "link_write"), ("n3ds_tree_put", "link_write"), ("n3ds_wireless_off", "wireless"),
])  # fmt: skip
async def test_c3_a_marked_tool_latches_with_its_own_class(isolated_env, name, cls):
    """Red when that tool's line is dropped from the table."""
    h = tool(name, marked_then_bug)
    await h.text(name)
    assert pending_classes() == [cls]


async def test_c3_the_mark_counts_after_it_was_cleared(isolated_env):
    """Red when the class reads the live mark and not the sticky one."""

    async def body(session):
        session.mark_effect_pending("it may have happened")
        session.clear_effect_pending()
        raise Unknown(Reason.INTERNAL, "the reply was not read")

    await tool("n3ds_put", body).text("n3ds_put")
    assert pending_classes() == ["link_write"]


async def test_c4_a_marked_tool_without_a_line_latches_as_other(isolated_env):
    """Red when the default is a lighter class."""
    h = tool("n3ds_t_marked", marked_then_bug)
    await h.text("n3ds_t_marked")
    assert pending_classes() == ["other"]


async def test_c6_input_and_a_write_together_are_a_persons(isolated_env):
    """Red when the last of the two wins."""

    async def body(session):
        await session.play(PRESS)
        await marked_then_bug(session)

    h = tool("n3ds_put", body)
    await h.text("n3ds_put")
    assert h.gate.console.guard.plays and pending_classes() == ["other"]


async def test_c5_the_guard_lost_in_a_play_is_input(isolated_env):
    async def body(session):
        await session.play(PRESS)
        return ok("unreachable")

    h = tool("n3ds_t_press", body)
    h.gate.console.guard.lose_next_play = True
    await h.text("n3ds_t_press")
    assert pending_classes() == ["input"]


async def test_c5_a_deadline_after_a_play_is_input(isolated_env):
    async def body(session):
        await session.play(PRESS)
        await anyio.sleep_forever()

    h = tool("n3ds_t_press", body, ToolBudget(0.1, 0.5))
    await h.text("n3ds_t_press")
    assert pending_classes() == ["input"]


@pytest.mark.parametrize("error", [Refused(Reason.BAD_ARGUMENT, "no"), Failed(Reason.PLAY_FAILED, "no"), ZeroDivisionError()])
async def test_c5_an_error_after_a_play_is_input(isolated_env, error):
    async def body(session):
        await session.play(PRESS)
        raise error

    await tool("n3ds_t_press", body).text("n3ds_t_press")
    assert pending_classes() == ["input"]


async def expired(session):
    raise HaltExpired(1.0, True)


async def marked_then_expired(session):
    session.mark_effect_pending("it may have happened")
    await expired(session)


@pytest.mark.parametrize("body", [expired, marked_then_expired])
async def test_c7_an_expired_halt_is_stopped(isolated_env, body):
    """Red when that ``HaltExpired`` place passes no class."""
    await tool("n3ds_put", body).text("n3ds_put")
    assert pending_classes() == ["catch_lost_stopped"]


async def test_c7_a_halt_not_confirmed_resumed_is_stopped_whatever_the_tool_did(isolated_env):
    """Red when the count of unconfirmed halts is not looked at."""

    async def body(session):
        session.mark_effect_pending("it may have happened")
        session.clear_effect_pending()
        session.console.gdb.unconfirmed_halts += 1
        return ok("done")

    await tool("n3ds_put", body).text("n3ds_put")
    assert pending_classes() == ["catch_lost_stopped"]


async def test_c7_the_guard_lost_in_a_call_with_an_unconfirmed_halt_is_stopped(isolated_env):
    """Red when ``guard_lost`` writes its record past the halt count."""

    async def body(session):
        session.console.gdb.unconfirmed_halts += 1
        await session.play(PRESS)
        return ok("unreachable")

    h = tool("n3ds_t_press", body)
    h.gate.console.guard.lose_next_play = True
    await h.text("n3ds_t_press")
    assert pending_classes() == ["catch_lost_stopped"]


@pytest.mark.parametrize("reason", [Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED])
@pytest.mark.parametrize("how", ["raised", "returned"])
async def test_a_tool_that_says_the_catch_is_lost_latches_as_other(isolated_env, reason, how):
    """Red when a lost catch takes the class of the tool."""

    async def body(session):
        session.mark_effect_pending("it may have happened")
        session.clear_effect_pending()
        if how == "raised":
            raise Unknown(reason, "lost")
        return unknown(reason, "lost")

    await tool("n3ds_put", body).text("n3ds_put")
    assert pending_classes() == ["other"]


@pytest.mark.parametrize("how", ["raised", "returned"])
async def test_a_tool_that_is_unknown_with_input_out_latches_as_other(isolated_env, how):
    """Red when unsettled input makes a tool's own UNKNOWN ``input``."""

    async def body(session):
        await session.play(PRESS)
        if how == "raised":
            raise Unknown(Reason.DEADLINE, "no answer")
        return unknown(Reason.DEADLINE, "no answer")

    await tool("n3ds_t_press", body).text("n3ds_t_press")
    assert pending_classes() == ["other"]


async def test_c10_an_unknown_radio_settle_is_wireless(isolated_env):
    """Red when the settle latch passes no class."""

    class UnsureRadio:
        settled = None
        latch_text = "the Wi-Fi off of an earlier call is not proven"

        async def check(self, time_left_s):
            return failed(Reason.INTERNAL, "not proven")

        def end_record(self):
            pass

    async def body(session):
        return ok("never reached")

    h = tool("n3ds_t_read", body)
    h.gate.radio = UnsureRadio()
    await h.text("n3ds_t_read")
    assert pending_classes() == ["wireless"]


async def test_c13_a_record_a_good_put_cannot_write_is_other(isolated_env):
    """Red when missing evidence takes the class of the tool."""

    async def body(session):
        session.mark_effect_pending("it may have happened")
        session.clear_effect_pending()
        raise RecordError("disk full")

    await tool("n3ds_put", body).text("n3ds_put")
    assert pending_classes() == ["other"]


async def test_a_record_that_fails_with_the_mark_out_is_other(isolated_env):
    """Red when missing evidence takes the class of the tool."""

    async def body(session):
        session.mark_effect_pending("it may have happened")
        raise RecordError("disk full")

    await tool("n3ds_put", body).text("n3ds_put")
    assert pending_classes() == ["other"]


async def test_a_step_that_ended_unknown_is_other(isolated_env):
    """Red when the parent takes its own class."""

    async def body(session):
        session.mark_effect_pending("it may have happened")
        session.clear_effect_pending()
        session.worst_child, session.worst_reason = ResultClass.UNKNOWN, Reason.DEADLINE
        raise Failed(Reason.PLAY_FAILED, "no")

    await tool("n3ds_put", body).text("n3ds_put")
    assert pending_classes() == ["other"]


async def cancelled(name, body) -> None:
    """Call a tool made of ``body``, cancel it from outside once the body waits."""
    waiting = anyio.Event()

    async def held(session):
        await body(session)
        waiting.set()
        await anyio.sleep_forever()

    h = tool(name, held)
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, name)
        await waiting.wait()
        tg.cancel_scope.cancel()


async def test_a_cancel_after_a_step_ended_unknown_is_other(isolated_env):
    """Red when that latch passes no class."""

    async def body(session):
        await session.play(PRESS)
        session.worst_child, session.worst_reason = ResultClass.UNKNOWN, Reason.DEADLINE

    await cancelled("n3ds_t_press", body)
    assert pending_classes() == ["other"]


async def test_a_cancel_that_may_leave_it_half_done_is_other(isolated_env):
    """Red when the half-done latch passes no class."""

    async def body(session):
        session.mark_effect_pending("it may have happened")
        session.clear_effect_pending()

    await cancelled("n3ds_put", body)
    assert pending_classes() == ["other"]


class DownGuard(AsyncGuard):
    """A guard nobody answers: the real client's pending writer, every ``latch`` False."""

    async def latch(self, console_id: str, reason: str, *, cls: str = "other") -> bool:
        return False
