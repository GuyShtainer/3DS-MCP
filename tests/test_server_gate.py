"""The gate (PLAN 3.1): order, B1, protocol/lease/latch refusals, unreachable/lost, cancel, deadlines."""

import io
import os

import anyio
import pytest

from tests.rosalina.update_console import Sim
from tests.server_helpers import build, console_specs
from threeds_mcp.config import state_dir
from threeds_mcp.rosalina.ledger import LEDGER_FILE, BuildRow, LedgerStore
from threeds_mcp.rosalina.updatecmds import run_settle
from threeds_mcp.server.results import ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.deadlines import LEASE_MARGIN_S, ToolBudget, input_budget
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, read_latch
from threeds_mcp.server.machinelock import MachineLock

pytestmark = pytest.mark.anyio


async def test_ok_path_sends_one_play_and_records(isolated_env):
    h = build()
    result = await h.call("n3ds_t_press")
    assert not result.is_error and result.content[0].text.startswith("OK")
    assert len(h.rig.guard.plays) == 1
    assert h.rig.run.entries[-1]["tool"] == "n3ds_t_press" and h.rig.run.entries[-1]["class"] == "OK"


@pytest.mark.parametrize("queued", ["n3ds_t_press", "n3ds_t_rawpress"])
async def test_press_queued_behind_a_latching_macro_is_refused_with_no_packet(isolated_env, queued):
    """B1 (R2-B1): the latch is checked AFTER the mutex, so the queued press must not send.
    The raw variant has no check of its own: only the gate's step order can stop it."""
    h = build()
    guard = h.rig.guard
    guard.hang = anyio.Event()

    async def latch_after_first_play(g, number):
        g.latch_reason = "macro: combo missed"

    guard.on_play = latch_after_first_play
    results = {}

    async def run(name):
        results[name] = await h.call(name)

    async with anyio.create_task_group() as tg:
        tg.start_soon(run, "n3ds_t_macro")
        while not guard.plays:  # the macro is inside its first play, holding the mutex
            await anyio.sleep(0.005)
        tg.start_soon(run, queued)
        while h.rig.fence.consumed.count(queued) == 0:
            await anyio.sleep(0.005)
        await anyio.sleep(0.05)  # the press has passed the fence and lock and now waits on the mutex
        assert len(guard.plays) == 1
        guard.hang.set()
    assert len(guard.plays) == 1  # the macro's first play only: no packet for the press, none for play 2
    press = results[queued]
    assert press.is_error
    text = press.content[0].text
    assert text.startswith("LATCH SET (macro: combo missed)") and "REFUSED latch_set" in text
    assert "UNKNOWN latch_set" in results["n3ds_t_macro"].content[0].text  # the re-check between plays: a play was sent, so not REFUSED


async def test_protocol_1_guard_refuses_every_console_tool(isolated_env):
    h = build()
    h.rig.guard.protocol = 1
    for name in ("n3ds_t_press", "n3ds_t_macro", "n3ds_t_read"):
        result = await h.call(name)
        assert result.is_error and "REFUSED guard_too_old" in result.content[0].text
    assert h.rig.guard.plays == [] and h.rig.gdb.checks == 0


async def test_lease_shorter_than_worst_case_plus_two_is_refused_before_any_packet(isolated_env):
    h = build()
    need = input_budget(100).lease_required_s
    assert need == 100 / 1000 + 2.0 + LEASE_MARGIN_S
    h.rig.guard.lease_s = need - 0.01
    result = await h.call("n3ds_t_press")
    assert result.is_error and "REFUSED lease_short" in result.content[0].text
    assert h.rig.guard.plays == []
    h.rig.guard.lease_s = need  # exactly enough is enough
    assert not (await h.call("n3ds_t_press")).is_error
    assert len(h.rig.guard.plays) == 1


async def test_no_lease_and_unbound_guard(isolated_env):
    h = build()
    h.rig.guard.lease_s = None
    assert "REFUSED lease_none" in await h.text("n3ds_t_press")
    h.rig.guard.lease_s = 3600.0
    h.rig.guard.bound, h.rig.guard.hello_binds = False, False
    assert "REFUSED guard_not_bound" in await h.text("n3ds_t_press")
    assert h.rig.guard.hellos == [(4711, "test", "KQZT")] and h.rig.guard.plays == []
    h.rig.guard.hello_binds = True  # the bind prompt was answered: the gate says hello and proceeds
    assert (await h.text("n3ds_t_press")).startswith("OK")


async def test_on_disk_latch_records_refuse_and_are_named_first(isolated_env):
    st = isolated_env / "st"
    h = build()
    for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE):
        record = st / name
        record.write_text('{"reason": "rec-' + name + '"}')
        text = await h.text("n3ds_t_press")
        assert text.startswith(f"LATCH SET (rec-{name})") and "REFUSED latch_set" in text
        record.write_text("not json")  # unreadable = latched
        assert "unreadable" in await h.text("n3ds_t_press")
        record.unlink()
    assert (await h.text("n3ds_t_press")).startswith("OK")
    assert len(h.rig.guard.plays) == 1  # only the last, unlatched call sent


async def test_every_refusal_names_the_latch_first(isolated_env):
    (isolated_env / "st" / PENDING_LATCH_FILE).write_text('{"reason": "earlier loss"}')
    h = build(fence_allow_all=False)  # refused at step 2, before the latch check would run
    text = await h.text("n3ds_t_press")
    assert text.startswith("LATCH SET (earlier loss). REFUSED fence_no_record")


async def test_fence_one_record_one_call(isolated_env):
    h = build(fence_allow_all=False)
    assert "REFUSED fence_no_record" in await h.text("n3ds_t_press")
    assert h.rig.guard.log == [] and h.gate.lock.held is False  # nothing touched, no lock taken
    h.rig.fence.allow("n3ds_t_press")
    assert (await h.text("n3ds_t_press")).startswith("OK")
    assert "REFUSED fence_no_record" in await h.text("n3ds_t_press")  # the record was consumed


async def test_a_broken_fence_fails_closed(isolated_env):
    h = build()

    async def boom(tool, tool_use_id=None):
        raise RuntimeError("hook log unreadable")

    h.rig.fence.consume = boom  # type: ignore[method-assign]
    assert "REFUSED fence_unavailable" in await h.text("n3ds_t_press")
    assert h.rig.guard.plays == []


async def test_unregistered_tool_is_refused_by_the_gate_itself(isolated_env):
    h = build(calibration_body=None, specs=[])
    from threeds_mcp.server.spec import Kind, ToolSpec

    async def body(session):
        raise AssertionError("must not run")

    spec = ToolSpec("n3ds_ghost", body, Kind.CONSOLE)
    result = await h.gate.run(spec, {}, lambda s: body(s))
    assert result.reason.value == "not_registered"


async def test_machine_lock_is_taken_once_and_refuses_another_holder(isolated_env):
    h = build()
    other = MachineLock(isolated_env / "st")
    assert other.acquire() is None  # another "session" holds the machine
    text = await h.text("n3ds_t_press")
    assert "REFUSED lock_held" in text and f"pid {os.getpid()}" in text and os.getcwd() in text
    assert h.rig.guard.log == []
    other.release()
    assert (await h.text("n3ds_t_press")).startswith("OK") and h.gate.lock.held
    holder = MachineLock(isolated_env / "st").holder()
    assert holder is not None and holder.pid == os.getpid() and holder.session_dir == os.getcwd()


async def test_release_only_when_idle_and_latch_untouched(isolated_env):
    h = build()
    h.rig.guard.hang = anyio.Event()
    results = {}

    async def run():
        results["press"] = await h.call("n3ds_t_press")

    async with anyio.create_task_group() as tg:
        tg.start_soon(run)
        while not h.rig.guard.plays:
            await anyio.sleep(0.005)
        assert "REFUSED busy" in await h.text("n3ds_release")
        assert h.gate.lock.held
        h.rig.guard.hang.set()
    h.rig.guard.latch_reason = "kept"
    assert "released" in await h.text("n3ds_release")
    assert not h.gate.lock.held and h.rig.guard.latch_reason == "kept"
    assert "not held" in await h.text("n3ds_release")


async def test_lock_auto_releases_after_30_minutes_idle(isolated_env):
    now = [0.0]
    lock = MachineLock(isolated_env / "st", clock=lambda: now[0])
    assert lock.acquire() is None
    now[0] = 30 * 60 - 1
    assert not lock.release_if_idle(busy=False) and lock.held
    now[0] = 30 * 60
    assert not lock.release_if_idle(busy=True) and lock.held  # never while a tool runs
    assert lock.release_if_idle(busy=False) and not lock.held


async def test_guard_unreachable_before_play_is_refused_with_no_packet(isolated_env):
    h = build()
    h.rig.guard.reachable = False
    result = await h.call("n3ds_t_press")
    assert result.is_error and "REFUSED guard_unreachable" in result.content[0].text
    assert h.rig.guard.plays == [] and "play" not in h.rig.guard.log and h.rig.neutral_calls == []
    assert h.rig.guard.pending == []  # nothing was sent, so nothing to latch (R2-m2)


async def test_guard_lost_during_a_play_sends_one_direct_neutral_and_latch_pending(isolated_env):
    h = build()
    h.rig.guard.lose_next_play = True
    result = await h.call("n3ds_t_press")
    text = result.content[0].text
    assert result.is_error and "UNKNOWN guard_lost" in text and text.startswith("LATCH SET")
    assert h.rig.neutral_calls == [3]  # exactly one direct neutral burst
    assert len(h.rig.guard.pending) == 1 and "guard lost during n3ds_t_press" in h.rig.guard.pending[0]
    assert h.rig.guard.latch_calls == []  # the guard was gone: only the pending record


async def test_cancel_closes_the_socket_and_aborts_in_a_shielded_cleanup(isolated_env):
    h = build()
    guard = h.rig.guard
    guard.hang = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_press")
        while not guard.plays:
            await anyio.sleep(0.005)
        tg.cancel_scope.cancel()
    assert guard.sockets_closed == 1 and guard.aborts == 1
    assert guard.log[-1] == "abort" and h.gate.busy is False  # no lock on cancel (mcp-307): nothing follows the abort
    assert guard.latch_calls == [], "an acknowledged abort at a cancel does not latch"


async def test_a_top_level_cancel_mid_play_with_an_acknowledged_abort_is_failed_cancelled_and_not_latched(isolated_env):
    """No lock on cancel (Guy 2026-11-26, mcp-307): an acknowledged abort answers FAILED cancelled and does not latch."""
    h = build()
    guard = h.rig.guard
    guard.hang = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_press")
        while not guard.plays:
            await anyio.sleep(0.005)
        tg.cancel_scope.cancel()
    line = [e for e in h.rig.run.entries if e["tool"] == "n3ds_t_press"][-1]
    assert (line["class"], line["reason"]) == ("FAILED", "cancelled")
    assert guard.aborts == 1 and guard.latch_calls == [] and not line["latch"]
    assert h.gate.peek_latch() is None


async def test_a_cancel_whose_abort_is_not_acknowledged_is_unknown_and_latched(isolated_env):
    """mcp-307 (2): only the guard's acknowledgement lifts the latch. The guard dies mid-play: UNKNOWN, direct neutral, latch."""
    h = build()
    h.rig.guard.hang = anyio.Event()

    async def drop_guard():
        await anyio.sleep(0.1)
        h.rig.guard.reachable = False

    async with anyio.create_task_group() as tg:
        tg.start_soon(drop_guard)
        with anyio.move_on_after(0.3):
            await h.call("n3ds_t_press")
    line = [e for e in h.rig.run.entries if e["tool"] == "n3ds_t_press"][-1]
    assert (line["class"], line["reason"]) == ("UNKNOWN", "cancelled") and line["latch"]
    assert h.rig.neutral_calls and (h.rig.guard.pending or h.gate.memory_latch)


async def test_a_cancel_that_never_reached_the_abort_is_unknown_and_latched_not_failed(isolated_env):
    """mcp-307 (2b): the new FAILED branch is keyed on the guard's acknowledgement (``abort_acked``), not on "unsettled and
    unlatched". With ``_stop_input`` made a no-op (no ack, no latch) the answer stays UNKNOWN and latches."""
    h = build()
    guard = h.rig.guard
    guard.hang = anyio.Event()

    async def no_stop(session, why, *, latch_when_acknowledged):
        return None

    h.gate._stop_input = no_stop
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_press")
        while not guard.plays:
            await anyio.sleep(0.005)
        tg.cancel_scope.cancel()
    line = [e for e in h.rig.run.entries if e["tool"] == "n3ds_t_press"][-1]
    assert (line["class"], line["reason"]) == ("UNKNOWN", "cancelled") and line["latch"]
    assert len(guard.latch_calls) == 1


async def test_a_cancel_with_an_effect_mark_out_is_unknown_and_latched(isolated_env):
    """mcp-307 (3): a mark out beats everything: UNKNOWN with the mark's reason, latched, no input stopped."""
    from threeds_mcp.server.spec import Kind, ToolSpec

    started = anyio.Event()

    async def n3ds_t_marked(session):
        session.mark_effect_pending("the marker may exist")
        started.set()
        await anyio.sleep_forever()

    h = build(specs=[ToolSpec("n3ds_t_marked", n3ds_t_marked, Kind.CONSOLE, "", ToolBudget.of(5.0))])
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_marked")
        await started.wait()
        tg.cancel_scope.cancel()
    line = [e for e in h.rig.run.entries if e["tool"] == "n3ds_t_marked"][-1]
    assert line["class"] == "UNKNOWN" and line["reason"] == "probe_marker_unsure" and line["latch"]
    assert len(h.rig.guard.latch_calls) == 1 and h.rig.guard.aborts == 0


async def test_cancel_is_shielded_so_abort_survives_the_cancellation(isolated_env):
    """The abort runs while the surrounding scope is already cancelled."""
    h = build()
    guard = h.rig.guard
    guard.hang = anyio.Event()
    slow_abort = guard.abort

    async def abort_with_checkpoint():
        await anyio.sleep(0.01)  # would raise Cancelled here if the cleanup were not shielded
        return await slow_abort()

    guard.abort = abort_with_checkpoint  # type: ignore[method-assign]
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_press")
        while not guard.plays:
            await anyio.sleep(0.005)
        tg.cancel_scope.cancel()
    assert guard.aborts == 1


async def test_deadline_after_a_play_aborts_and_latches(isolated_env):
    h = build(specs=console_specs(tight=ToolBudget(0.1, 0.5)))
    h.rig.guard.hang = anyio.Event()
    text = await h.text("n3ds_t_press")
    assert "UNKNOWN deadline" in text and h.rig.guard.aborts == 1
    assert h.rig.guard.latch_calls and h.rig.guard.latch_reason is not None


async def test_unexpected_error_after_a_play_is_unknown_and_latched(isolated_env):
    from threeds_mcp.server.spec import Kind, ToolSpec

    async def n3ds_t_bug(session):
        await session.play([])  # an empty script is invalid: Refused, nothing sent
        return None

    async def n3ds_t_bug2(session):
        await session.play([__import__("threeds_mcp.script", fromlist=["Step"]).Step(("A",), 100)])
        raise ZeroDivisionError

    h = build(specs=[ToolSpec("n3ds_t_bug", n3ds_t_bug, Kind.CONSOLE, "", ToolBudget.of(2)),
                     ToolSpec("n3ds_t_bug2", n3ds_t_bug2, Kind.CONSOLE, "", ToolBudget.of(2))])  # fmt: skip
    assert "REFUSED bad_argument" in await h.text("n3ds_t_bug") and h.rig.guard.plays == []
    text = await h.text("n3ds_t_bug2")
    assert "UNKNOWN internal" in text and h.rig.guard.latch_reason


async def test_stop_and_neutral_pass_only_registration_and_the_fence(isolated_env):
    h = build()
    guard = h.rig.guard
    guard.protocol, guard.lease_s, guard.bound, guard.latch_reason = 1, None, False, "latched hard"
    (isolated_env / "st" / GUARD_LATCH_FILE).write_text("{}")
    other = MachineLock(isolated_env / "st")
    assert other.acquire() is None  # even another session's lock does not stop a stop
    for name in ("n3ds_neutral", "n3ds_stop"):
        result = await h.call(name)
        assert not result.is_error, result.content[0].text
    assert h.rig.neutral_calls == [3, 3, 3] and guard.aborts == 1 and guard.plays == []
    h2 = build(fence_allow_all=False)
    assert "REFUSED fence_no_record" in await h2.text("n3ds_stop")  # gate 2 still applies


async def test_stop_works_while_a_console_tool_holds_the_mutex(isolated_env):
    h = build()
    h.rig.guard.hang = anyio.Event()
    async with anyio.create_task_group() as tg:
        tg.start_soon(h.call, "n3ds_t_press")
        while not h.rig.guard.plays:
            await anyio.sleep(0.005)
        assert (await h.text("n3ds_stop")).startswith("OK")
        h.rig.guard.hang.set()
    assert h.rig.guard.aborts == 1


async def test_gdb_check_runs_after_the_other_checks_and_only_for_gdb_tools(isolated_env):
    from threeds_mcp.server.facade import LumaCheck

    h = build()
    assert (await h.text("n3ds_t_press")).startswith("OK") and h.rig.gdb.checks == 0
    assert (await h.text("n3ds_t_read")).startswith("OK") and h.rig.gdb.checks == 1
    h.rig.gdb.check_result = LumaCheck(True, "v13.4", False)
    assert "REFUSED debugger_off" in await h.text("n3ds_t_read")
    h.rig.gdb.check_result = LumaCheck(True, "v14.0", True)
    assert "REFUSED luma_version" in await h.text("n3ds_t_read")
    h.rig.gdb.check_result = LumaCheck(False, error="connect refused")
    assert "REFUSED gdb_unavailable" in await h.text("n3ds_t_read")
    h.rig.guard.protocol = 1  # the guard checks come first
    assert "REFUSED guard_too_old" in await h.text("n3ds_t_read")


async def test_tested_luma_flag_accepts_only_its_listed_versions(isolated_env):
    from threeds_mcp.server.facade import LumaCheck

    body = '[flags.tested_luma]\non = true\ncleared = "RESULTS.md 2026-10-25"\nversions = ["v13.5"]\n'
    h = build(calibration_body=body)
    h.rig.gdb.check_result = LumaCheck(True, "v13.5", True)
    assert (await h.text("n3ds_t_read")).startswith("OK")
    h.rig.gdb.check_result = LumaCheck(True, "v14.0", True)
    assert "REFUSED luma_version" in await h.text("n3ds_t_read")
    h.rig.gdb.check_result = LumaCheck(True, "v13.4", True)
    assert (await h.text("n3ds_t_read")).startswith("OK")


# ---------------------------------------------------------------- AT1b.1: a fresh neutral
def _fresh_neutral_harness():
    async def n3ds_t_fresh(session) -> object:
        """A test tool: ask the gate session for one fresh neutral and report the answer."""
        acknowledged = await session.fresh_neutral()
        return ok("acknowledged" if acknowledged else "not acknowledged")

    return build(specs=[ToolSpec("n3ds_t_fresh", n3ds_t_fresh, Kind.CONSOLE, "test fresh neutral", ToolBudget.of(4.0))])


async def test_a_fresh_neutral_is_one_acknowledged_abort_and_latches_nothing(isolated_env):
    h = _fresh_neutral_harness()
    result = await h.call("n3ds_t_fresh")
    assert result.content[0].text == "OK: acknowledged"
    assert h.rig.guard.aborts == 1 and h.rig.guard.plays == []
    assert h.rig.guard.latch_calls == [] and h.gate.peek_latch() is None


async def test_a_fresh_neutral_the_guard_does_not_acknowledge_is_false_and_the_caller_decides(isolated_env):
    h = _fresh_neutral_harness()

    async def silent_abort() -> bool:
        h.rig.guard.aborts += 1
        return False

    h.rig.guard.abort = silent_abort
    result = await h.call("n3ds_t_fresh")
    assert result.content[0].text == "OK: not acknowledged"
    assert h.rig.guard.aborts == 1 and h.rig.neutral_calls == []  # the helper sends no direct neutral either
    assert h.rig.guard.latch_calls == [] and h.gate.peek_latch() is None


# AU4FIX2 M5: an update record left open on this Mac counts as a latch, until `rosalina update --settle` closes it
def open_module_update(boot: int = 5) -> LedgerStore:
    store = LedgerStore(state_dir())
    old = BuildRow(266, "ab" * 32, "7e" * 32, "auto-pack", 1.0)
    new = BuildRow(267, "cd" * 32, "7e" * 32, "auto-pack", 1.0)
    store.open_update(new=new, old=old, old_sha4="abababab", now=10.0, step="apply", sitting=False, boot_count=boot, result_file=None)
    return store


async def test_an_open_module_update_refuses_a_press_until_settle_closed_it(isolated_env):
    h = build()
    store = open_module_update()
    result = await h.call("n3ds_t_press")
    text = result.content[0].text
    assert result.is_error and "REFUSED latch_set" in text and "a module update is open" in text and "update --settle" in text
    assert h.rig.guard.plays == [] and "module update is open" in h.gate.peek_latch()
    assert read_latch(h.gate.directory) is None  # not a latch record: `--apply` and `--settle` still run
    sim = Sim(running=bytes.fromhex("abababab"), build=266)
    h.gate.lock.release()  # what n3ds_release does: the command line needs the console's lock
    try:
        run_settle(io.StringIO(), io.StringIO(), target=sim.target(), is_tty=True)
    finally:
        sim.stop()
    assert store.read().open is None and h.gate.peek_latch() is None
    assert not (await h.call("n3ds_t_press")).is_error and len(h.rig.guard.plays) == 1


async def test_an_unreadable_module_update_record_refuses_a_press(isolated_env):
    h = build()
    (h.gate.directory / LEDGER_FILE).write_text("{", encoding="utf-8")
    result = await h.call("n3ds_t_press")
    assert result.is_error and "REFUSED latch_set" in result.content[0].text and "cannot be read" in result.content[0].text
    assert h.rig.guard.plays == [] and "cannot be read" in h.gate.peek_latch()


async def test_a_module_update_opened_between_two_plays_stops_the_second(isolated_env):
    h = build()

    async def open_after_first_play(_guard, number):
        if number == 1:
            open_module_update()

    h.rig.guard.on_play = open_after_first_play
    result = await h.call("n3ds_t_macro")
    assert result.is_error and "a module update is open" in result.content[0].text and len(h.rig.guard.plays) == 1
