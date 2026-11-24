"""The break tools of K6-2: breakpoints, one watchpoint per console, continue and step-over (KIT-PLAN 2.K6-2, R3, R10.1)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_client, catch_rig, run_session
from tests.kit6_support import G_BSS, G_COUNTER, G_RO, G_SPLIT, MAIN, WORK, caught, kit_tools, make_source
from tests.test_tool_groups import selection_for, wired
from threeds_mcp.gdb.breaks import WatchBook
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

FLAGS = ("gdb_attach", "gdb_kill", "gdb_launch_vrun", "gdb_break")
BREAK_TOOLS = ("n3ds_break", "n3ds_watchpoint", "n3ds_continue", "n3ds_step_over_break")


class _OtherSession:
    """Stands for a second session of the same console that holds a read watchpoint."""

    def __init__(self, console_id: str) -> None:
        self.console_id, self.points = console_id, {(3, 0x200000, 4): "x"}


def z_sent(rig) -> list[str]:
    return [p for p in rig.g.stub.log if p[:1] in "Zz" and p[1:2].isdigit()]


async def refused(call, reason: Reason) -> None:
    with pytest.raises(Refused) as caught_exc:
        await call
    assert caught_exc.value.reason is reason, caught_exc.value


async def _stopped(rig, address: int) -> None:
    await rig.g.stub.push_break(address)
    with anyio.fail_after(3):
        while rig.g.client.catch_session.state != "stopped":
            await anyio.sleep(0.02)


async def test_break_tools_hidden_flag_off(isolated_env) -> None:
    registry = wired(selection_for("all"))
    assert all(name in registry._specs for name in BREAK_TOOLS)  # noqa: SLF001
    assert not set(BREAK_TOOLS) & set(registry.names())
    assert all(registry._specs[name].requires_flag == "gdb_break" for name in BREAK_TOOLS)  # noqa: SLF001
    assert all(registry._specs[name].requires_flag is None for name in ("n3ds_regs", "n3ds_var", "n3ds_memmap"))  # noqa: SLF001


@pytest.mark.parametrize("kwargs", [{"record": False}, {"dirty": True}, {"record_build_id": "other-build"}, {"running_build_id": "other-build"}])
async def test_break_refused_without_clean_record(isolated_env, tmp_path, kwargs) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path, **kwargs))
        await caught(rig, specs)
        await refused(specs["n3ds_break"](None, "main"), Reason.C10_UNTRACKED)
        await refused(specs["n3ds_watchpoint"](None, "g_counter"), Reason.C10_UNTRACKED)
        assert z_sent(rig) == []  # nothing left the Mac


async def test_break_not_caught_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        for name, args in (("n3ds_break", ("main",)), ("n3ds_watchpoint", ("g_counter",)), ("n3ds_continue", ()), ("n3ds_step_over_break", ())):
            await refused(specs[name](None, *args), Reason.NOT_CAUGHT)


async def test_break_set_hit_and_clear(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        result = await specs["n3ds_break"](None, "main+4")
        assert "main+0x4" in result.text and rig.g.stub.breakpoints == {MAIN + 4: 4}
        await _stopped(rig, MAIN + 4)
        regs = await specs["n3ds_regs"](None)
        assert "main+0x4" in regs.text
        await specs["n3ds_break"](None, "main+4", False)
        assert rig.g.stub.breakpoints == {} and z_sent(rig)[-1] == f"z0,{MAIN + 4:x},4"


async def test_break_thumb_function_uses_size_two(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await specs["n3ds_break"](None, "work")
        assert rig.g.stub.breakpoints == {WORK: 2}


async def test_break_outside_text_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        for place in ("0x00200000", "0x00100100", "0x00001000"):
            await refused(specs["n3ds_break"](None, place), Reason.BREAK_OUTSIDE_TEXT)
        await refused(specs["n3ds_break"](None, "nonesuch"), Reason.BAD_ARGUMENT)
        await refused(specs["n3ds_break"](None, "0x00100002"), Reason.BAD_ARGUMENT)  # unaligned ARM
        assert z_sent(rig) == []


async def test_break_limit_eight(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        for index in range(8):
            await specs["n3ds_break"](None, f"main+{4 * index}")
        await refused(specs["n3ds_break"](None, "main+32"), Reason.BAD_ARGUMENT)
        assert len(rig.g.stub.breakpoints) == 8


async def test_watch_non_global_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        for name in ("g_ro", "main", "nonesuch"):
            await refused(specs["n3ds_watchpoint"](None, name), Reason.NOT_A_GLOBAL)
        await refused(specs["n3ds_watchpoint"](None, "g_big"), Reason.BAD_ARGUMENT)  # 16 bytes
        await refused(specs["n3ds_watchpoint"](None, "g_split"), Reason.BAD_ARGUMENT)  # crosses a word
        await refused(specs["n3ds_watchpoint"](None, "g_counter", "sideways"), Reason.BAD_ARGUMENT)
        assert z_sent(rig) == [] and G_RO and G_SPLIT


async def test_watch_limit_one_per_console(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        book = WatchBook()
        specs = kit_tools(rig, make_source(tmp_path), book)
        await caught(rig, specs)
        await specs["n3ds_watchpoint"](None, "g_counter")
        await refused(specs["n3ds_watchpoint"](None, "g_bss", "access"), Reason.WATCH_LIMIT)
        assert z_sent(rig) == [f"Z2,{G_COUNTER:x},4"]
        # a second session of the same console counts too
        other = _OtherSession(rig.g.client.catch_session.console_id)
        assert book.armed(other.console_id) == 1
        book.note(other)  # type: ignore[arg-type]
        assert book.armed(other.console_id) == 2
        assert book.armed("another-console") == 0
        await specs["n3ds_watchpoint"](None, "g_counter", "write", False)
        assert rig.g.stub.hw_watch == [] and G_BSS


async def test_watch_busy_is_limit(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        rig.g.stub.foreign_watch = True
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await refused(specs["n3ds_watchpoint"](None, "g_counter"), Reason.WATCH_LIMIT)


async def test_watch_clear_exact(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await specs["n3ds_watchpoint"](None, "g_counter", "access")
        await refused(specs["n3ds_watchpoint"](None, "g_counter", "write", False), Reason.BAD_ARGUMENT)  # another kind: never sent
        await specs["n3ds_watchpoint"](None, "g_counter", "access", False)
        assert z_sent(rig) == [f"Z4,{G_COUNTER:x},4", f"z4,{G_COUNTER:x},4"]


async def test_detach_clears_points(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await specs["n3ds_break"](None, "main")
        await specs["n3ds_watchpoint"](None, "g_counter")
        live = rig.g.client.catch_session
        await live.end()
        stub = rig.g.stub
        assert stub.breakpoints == {} and stub.hw_watch == [] and stub.ctx_watch == []
        assert any(p.startswith("z0,") for p in stub.log) and any(p.startswith("z2,") for p in stub.log)


async def test_fake_models_luma_detach_bug(tmp_path) -> None:
    """B1: with two watchpoints set a detach leaves the second armed in hardware; this is why the Mac allows one."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.allow_breaks = True
        await rig.session.set_point(2, 0x200000, 4)
        await rig.session.set_point(3, 0x200010, 4)
        assert len(rig.stub.hw_watch) == 2
        rig.stub._detach_points()  # noqa: SLF001 - what a D does inside Luma (the session's own reader owns the socket)
        assert rig.stub.hw_watch == [(3, 0x200010, 4)] and rig.stub.breakpoints == {}


async def test_step_over_order_and_refusals(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)  # running
        await specs["n3ds_break"](None, "main+4")
        await _stopped(rig, MAIN + 4)
        mark = len(rig.g.stub.log)
        await specs["n3ds_step_over_break"](None)
        await anyio.sleep(0.1)  # the stub logs the c a moment after the tool returns
        order = rig.g.stub.log[mark:]
        assert order[:4] == [f"z0,{MAIN + 4:x},4", "vCont;s", f"Z0,{MAIN + 4:x},4", "c"], order
        assert rig.g.stub.breakpoints == {MAIN + 4: 4}


async def test_step_over_needs_our_breakpoint(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _stopped(rig, MAIN + 8)  # a stop with no breakpoint of ours there
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)


async def test_continue_after_fault_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await refused(specs["n3ds_continue"](None), Reason.BAD_ARGUMENT)  # running
        await rig.g.stub.push_fault()
        with anyio.fail_after(3):
            while rig.g.client.catch_session.state != "stopped":
                await anyio.sleep(0.02)
        await refused(specs["n3ds_continue"](None), Reason.CATCH_STOPPED)


async def test_continue_after_break(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await specs["n3ds_break"](None, "main")
        await _stopped(rig, MAIN)
        result = await specs["n3ds_continue"](None)
        assert "continued" in result.text and rig.g.client.catch_session.state == "running"
