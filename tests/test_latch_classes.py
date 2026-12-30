"""Every latch says what kind it is (UN-U3a-2, item mcp-354): the class is read back from the record on disk."""

from __future__ import annotations

import functools
import json
import os
import subprocess
import time
from types import SimpleNamespace

import anyio
import anyio.lowlevel
import pytest

from tests.link.test_m6c import ROOT, FakeSd, StuckSd, make_tree, new_job
from tests.link.test_m6c import FakeClock as CardClock
from tests.server_helpers import PRESS, Harness, build
from tests.test_guard_engine import FakeClock
from tests.test_kit_wiring import KIT_MANIFEST, Manifests
from tests.test_mc1b2_groups import FileGuard, Rig
from threeds_mcp.config import ConsoleConfig, console_state_dir, guard_socket_path, state_dir, write_console_config
from threeds_mcp.files.treejob import scan_tree
from threeds_mcp.server import app
from threeds_mcp.server import wiring as wiring_module
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.gdb import catchrecord
from threeds_mcp.gdb.client import HaltExpired
from threeds_mcp.guard import GuardEngine, GuardServer
from threeds_mcp.link.client import ResultKind
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, read_entries
from threeds_mcp.server.linkwatch import LinkWatch
from threeds_mcp.run import RecordError
from threeds_mcp.run.effects import EffectLedger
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


LOST = [Reason.CATCH_LOST, Reason.CATCH_LOST_STOPPED]


@pytest.mark.parametrize("reason", LOST)
@pytest.mark.parametrize("how", ["raised", "returned"])
@pytest.mark.parametrize("with_input", [False, True])
async def test_c8_a_tool_that_says_the_catch_is_lost_is_a_persons(isolated_env, reason, how, with_input):
    """Red when a lost catch takes the tool's class, or ``other`` (whose check may restart the console), also with input out."""

    async def body(session):
        if with_input:
            await session.play(PRESS)
        else:
            session.mark_effect_pending("it may have happened")
            session.clear_effect_pending()
        if how == "raised":
            raise Unknown(reason, "lost")
        return unknown(reason, "lost")

    name = "n3ds_t_press" if with_input else "n3ds_put"
    await tool(name, body).text(name)
    assert pending_classes() == ["catch_lost_stopped"]


@pytest.mark.parametrize("reason", [*LOST, "catch_lost"])
async def test_c8_a_catch_lost_outside_a_call_is_a_persons(isolated_env, reason):
    """The session's reader, its idle end and the server's exit all come this way. Red when the caller's class is believed."""
    h = build()
    h.gate.console.guard = DownGuard()
    await h.gate.latch_from_task("n1", reason, "the app may not be running", cls="catch_lost")
    assert pending_classes() == ["catch_lost_stopped"]


@pytest.mark.parametrize(("state", "any_z"), [("running", False), ("running", True), ("stopped", False)])
def test_c9_a_catch_record_found_at_the_start_is_a_persons(isolated_env, state, any_z):
    """Red when a record that says "running" gets a lighter class: the app may have been halted for a read when the server died."""
    gate = build().gate
    gate.console.guard = DownGuard()
    child = subprocess.Popen(["/usr/bin/true"])
    child.wait()
    catchrecord.write("n1", 7, state, any_z=any_z, server_pid=child.pid)
    gate.recover_catch_records()
    assert len(gate.recovered_catches) == 1
    assert pending_classes() == ["catch_lost_stopped"]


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


# -- step 5: jobs and groups -------------------------------------------------------------------------------------------------
def classes_of(text: str, path=None) -> list[str]:
    """The classes of the pending entries whose text holds ``text``."""
    return [entry.cls for entry in read_entries(path or state_dir() / PENDING_LATCH_FILE) or [] if text in entry.text]


def real_wiring(monkeypatch):
    """``build_wiring`` with a loopback console, bound to its gate. Returns it with the ``on_unknown`` its folder-copy tools got."""
    seen: dict[str, object] = {}
    real = wiring_module.build_tree_tools

    def spy(*args, **kwargs):
        seen.update(kwargs)
        return real(*args, **kwargs)

    monkeypatch.setattr(wiring_module, "build_tree_tools", spy)
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def no_neutral() -> int:
        raise AssertionError("not used")

    wiring = wiring_module.build_wiring(neutral=no_neutral)
    app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    return wiring, seen["on_unknown"]


def tree_callback(wiring, tree, monkeypatch):
    return tree


def hbldr_callback(wiring, tree, monkeypatch):
    client = SimpleNamespace(host_fence=object(), processes=object())
    route = wiring_module._hbldr_route(object(), client, object(), None, lambda: None, object(), wiring)  # noqa: SLF001
    return route.files._on_unknown  # noqa: SLF001


def kit_callback(wiring, tree, monkeypatch):
    monkeypatch.setattr(wiring_module, "load_reviewed", lambda: frozenset({"a" * 64}))
    client = SimpleNamespace(processes=object())
    kit = wiring_module._kit_client(client, Manifests(KIT_MANIFEST), object(), object(), EffectLedger(),  # noqa: SLF001
                                    link_files=object(), wiring=wiring)  # fmt: skip
    return kit._files._put_seam._on_unknown  # noqa: SLF001


@pytest.mark.parametrize("built", [tree_callback, hbldr_callback, kit_callback])
def test_c11_a_folder_copy_that_ends_unknown_latches_as_a_link_write(isolated_env, tmp_path, monkeypatch, built):
    """Red when that builder's ``on_unknown`` is the bare ``job_latch``."""
    wiring, tree = real_wiring(monkeypatch)
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    clock = CardClock()
    sd = FakeSd(clock)
    sd.write_script[f"{ROOT}/{plan.files[0].rel}"] = ("unknown",)
    job = new_job(plan, sd, clock, on_unknown=built(wiring, tree, monkeypatch))
    wiring.jobs.start(job)
    deadline = time.monotonic() + 10
    while job.active and time.monotonic() < deadline:
        time.sleep(0.01)
    assert not job.active and job.state == "unknown"
    assert classes_of("folder copy tree-test") == ["link_write"]


def test_c11_a_server_exit_in_the_middle_of_a_copy_latches_as_a_link_write(isolated_env, tmp_path, monkeypatch):
    """Red when ``shutdown_jobs`` sends no class."""
    wiring, _ = real_wiring(monkeypatch)
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    clock = CardClock()
    sd = StuckSd(clock)
    wiring.jobs.start(new_job(plan, sd, clock))
    assert sd.inside.wait(10)
    try:
        assert wiring.shutdown_jobs(wait_s=0.3) is not None
        assert classes_of("the server stopped") == ["link_write"]
    finally:
        sd.release.set()


def test_c11_with_no_gate_bound_the_class_still_reaches_the_record(isolated_env):
    """Red when the no-gate path drops ``cls``."""
    ungated = wiring_module.Wiring(console=SimpleNamespace(guard=FileGuard()), link=LinkWatch())  # type: ignore[arg-type]
    ungated.job_latch("no gate yet", cls="link_write")
    assert classes_of("no gate yet") == ["link_write"]


def test_c11_an_unproven_exit_disarm_stays_other(isolated_env, monkeypatch):
    """Red when ``job_latch`` defaults to a lighter class, or ``shutdown_disarm`` sends one."""
    link_stub = SimpleNamespace(clock=CardClock(), set_limit=lambda at: None, close=lambda: None)
    wiring = wiring_module.Wiring(console=SimpleNamespace(guard=FileGuard()), link=LinkWatch())  # type: ignore[arg-type]
    forgot: list[bool] = []
    routes = SimpleNamespace(forget_recent=lambda: forgot.append(True))  # no note_status: an unproven DISARM must not call it
    wiring.runner = SimpleNamespace(open_link=lambda: link_stub, arm_carried=False, routes=routes)
    problem = SimpleNamespace(code="link_unsettled", message="no reply", kind=ResultKind.UNKNOWN)
    monkeypatch.setattr(wiring_module, "release_link_armed_bits", lambda lk, budget, arm_carried: (problem, 0))
    assert wiring.shutdown_disarm() is not None
    assert classes_of("DISARM") == ["other"]
    assert forgot == [True]


async def test_c12_a_group_mirror_says_group_and_the_member_keeps_its_own_class(isolated_env, tmp_path):
    """Red when the mirror copies the member's class (or sends none)."""
    rig = Rig(tmp_path, ids=("n1", "o3"))
    assert (await rig.start(["n1", "o3"])).cls is ResultClass.OK
    await rig.gates["n1"].latch_from_task("n1", "boom", "x", cls="install")
    assert classes_of("latched in group", console_state_dir("o3") / PENDING_LATCH_FILE) == ["group"]
    assert classes_of("boom") == ["install"]


def test_a_power_off_nobody_saw_is_a_persons():
    """Red when ``power`` leaves ``needs_person``, or a lighter class wins over it."""
    from threeds_mcp.server.latchfiles import CATCH_STOPPED, Entry, needs_person, stricter_class  # noqa: PLC0415

    assert needs_person(Entry("made up", serial="s", cls="power"))
    assert stricter_class("power", "input") == stricter_class("input", "power") == "power"
    assert stricter_class(CATCH_STOPPED, "power") == stricter_class("power", CATCH_STOPPED) == CATCH_STOPPED
