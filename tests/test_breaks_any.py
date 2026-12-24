"""K18 (KIT-PLAN R3.2): the break tools in a title with no clean build record, fenced by the process map, behind ``gdb_break_any``."""

from __future__ import annotations

import json
from types import SimpleNamespace

import anyio
import pytest

from tests.catch_support import catch_client
from tests.effects_support import assert_reply_minimal
from tests.h1_support import fault_reply, reply_once
from tests.kit6_support import KIT_TEXT, caught, kit_tools, make_source
from threeds_mcp.gdb.breaks import WatchBook, build_break_tools
from threeds_mcp.gdb.debugview import DebugSource
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.results import Failed, Reason, Refused

pytestmark = pytest.mark.anyio

BASE = ("gdb_attach", "gdb_kill", "link_launch_app", "gdb_break")
ANY = (*BASE, "gdb_break_any")
CODE, DATA, RODATA, IO = 0x300000, 0x340000, 0x320000, 0x1EC00000
MAP = ((CODE, CODE + 0x1000, "r-x", "Code"), (RODATA, RODATA + 0x1000, "r--", "Static"), (DATA, DATA + 0x1000, "rw-", "Private"),
       (IO, IO + 0x1000, "rw-", "IO"), (0x1F0000, 0x210000, "rw-", "Private"))  # fmt: skip


def no_elf_source() -> DebugSource:
    """A title with no ELF at all: the manifest names none, so no build record can exist."""
    return DebugSource(lambda _n: SimpleNamespace(title_id="T", repo=""), lambda _t: None, lambda: None)  # type: ignore[arg-type,return-value]


def any_tools(rig, source=None, ledger=None):
    source = source or no_elf_source()
    specs = kit_tools(rig, source)
    for spec in build_break_tools(rig.g.client, source, rig.g.rig.console.calibration, WatchBook(), ledger):
        specs[spec.name] = spec.fn
    rig.g.stub.set_map(*MAP)
    rig.g.stub.text_blocks[CODE] = KIT_TEXT * 4
    return specs


def z_sent(rig) -> list[str]:
    return [p for p in rig.g.stub.log if p[:1] in "Zz" and p[1:2].isdigit()]


async def refused(call, reason: Reason) -> Refused:
    with pytest.raises(Refused) as caught_exc:
        await call
    assert caught_exc.value.reason is reason, caught_exc.value
    return caught_exc.value


async def _stopped(rig, address: int) -> None:
    live = rig.g.client.catch_session
    serial = live._stop_serial  # noqa: SLF001
    await rig.g.stub.push_break(address, after_resume=live.state == "running")  # the stop waits for the ``c`` that ran the app (K6's flake)
    with anyio.fail_after(3):
        while live.state != "stopped" or live._stop_serial == serial:  # noqa: SLF001
            await anyio.sleep(0.02)


async def test_any_flag_off_keeps_c10_untracked(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=BASE) as rig:
        specs = any_tools(rig, make_source(tmp_path, record=False))
        await caught(rig, specs)
        await refused(specs["n3ds_break"](None, f"{CODE:#x}"), Reason.C10_UNTRACKED)
        await refused(specs["n3ds_watchpoint"](None, f"{DATA:#x}"), Reason.C10_UNTRACKED)
        await refused(any_tools(rig)["n3ds_break"](None, f"{CODE:#x}"), Reason.ELF_MISMATCH)  # no ELF at all, as today
        assert z_sent(rig) == []


async def test_any_needs_gdb_break(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=("gdb_attach", "gdb_kill", "link_launch_app", "gdb_break_any")) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        await refused(specs["n3ds_break"](None, f"{CODE:#x}"), Reason.ELF_MISMATCH)
        assert z_sent(rig) == []
    from tests.test_tool_groups import selection_for, wired

    registry = wired(selection_for("all"))
    assert registry._specs["n3ds_break"].requires_flag == "gdb_break"  # noqa: SLF001
    assert "gdb_break_any" not in {s.requires_flag for s in registry._specs.values()}  # noqa: SLF001 - a second flag, no tool of its own


async def test_any_break_in_code_mapping_ok(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        result = await specs["n3ds_break"](None, f"{CODE + 8:#x}")
        assert rig.g.stub.breakpoints == {CODE + 8: 4} and result.data["tags"] == [Tag.NOT_OUR_BUILD.value]
        thumb = await specs["n3ds_break"](None, f"{CODE + 0x21:#x}")  # odd: Thumb at CODE+0x20
        assert rig.g.stub.breakpoints[CODE + 0x20] == 2 and thumb.data["size"] == 2
        line = json.loads((rig.g.client.catch_session.run_dir / "effects.jsonl").read_text().splitlines()[0])
        assert line["effect"] == "break" and line["target"] == f"{CODE + 8:#x}" and len(line["old_sha256"]) == 64
        await specs["n3ds_break"](None, f"{CODE + 8:#x}", False)
        assert CODE + 8 not in rig.g.stub.breakpoints


@pytest.mark.parametrize("place", [f"{DATA + 4:#x}", f"{RODATA:#x}", f"{IO:#x}", "0x00500000"])
async def test_any_break_in_data_refused(isolated_env, tmp_path, place) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        await refused(specs["n3ds_break"](None, place), Reason.BREAK_OUTSIDE_TEXT)
        assert z_sent(rig) == []


async def test_any_break_unaligned_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        await refused(specs["n3ds_break"](None, f"{CODE + 2:#x}"), Reason.BAD_ARGUMENT)
        assert z_sent(rig) == []
        assert rig.g.stub._point(f"Z0,{CODE + 2:x},4".encode()) == b"E16"  # noqa: SLF001 - the fake refuses what Luma refuses


async def test_any_symbol_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        error = await refused(specs["n3ds_break"](None, "main"), Reason.BAD_ARGUMENT)
        assert "no symbols" in error.text
        await refused(specs["n3ds_watchpoint"](None, "g_counter"), Reason.BAD_ARGUMENT)
        assert z_sent(rig) == []


async def test_any_watch_rw_word_ok(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        result = await specs["n3ds_watchpoint"](None, f"{DATA + 0x10:#x}", "write", True, 2)
        assert rig.g.stub.hw_watch == [(2, DATA + 0x10, 2)] and result.data["tags"] == [Tag.NOT_OUR_BUILD.value]
        await refused(specs["n3ds_watchpoint"](None, f"{DATA + 0x20:#x}"), Reason.WATCH_LIMIT)
        await specs["n3ds_watchpoint"](None, f"{DATA + 0x10:#x}", "write", False, 2)
        assert rig.g.stub.hw_watch == []


async def test_any_watch_crosses_word_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        await refused(specs["n3ds_watchpoint"](None, f"{DATA + 0x12:#x}", "write", True, 4), Reason.BAD_ARGUMENT)
        await refused(specs["n3ds_watchpoint"](None, f"{DATA:#x}", "write", True, 3), Reason.BAD_ARGUMENT)
        assert z_sent(rig) == []


@pytest.mark.parametrize("place", [IO, RODATA, CODE, 0x00500000])
async def test_any_watch_io_refused(isolated_env, tmp_path, place) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        await refused(specs["n3ds_watchpoint"](None, f"{place:#x}"), Reason.MEM_NOT_WRITABLE)  # IO, read-only, code, unmapped
        assert z_sent(rig) == []


async def test_any_never_attach_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        rig.g.client.catch_session.name = "fs"  # a denylisted process name
        await refused(specs["n3ds_break"](None, f"{CODE:#x}"), Reason.BAD_ARGUMENT)
        rig.g.client.catch_session.name = "nonesuch"  # not a manifest process
        await refused(specs["n3ds_break"](None, f"{CODE:#x}"), Reason.BAD_ARGUMENT)
        assert z_sent(rig) == []


async def test_any_tag_not_our_build(isolated_env, tmp_path) -> None:
    ledger = EffectLedger(tmp_path)
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig, ledger=ledger)
        await caught(rig, specs)
        await specs["n3ds_break"](None, f"{CODE:#x}")
        assert ledger.tags("n1") == ["debugged a title we did not build"]
        assert ledger.live_effects("n1", "0MCPTEST") == ["break_any"]


async def test_any_map_partial(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        rig.g.stub.regions_text = "00300000 - 00301000 r-x Code\n" * 30
        rig.g.stub.regions_cut = True
        await _stopped(rig, CODE)  # a new stop drops the cached map
        await refused(specs["n3ds_break"](None, "0x00900000"), Reason.MEM_MAP_PARTIAL)
        await refused(specs["n3ds_watchpoint"](None, "0x00900000"), Reason.MEM_MAP_PARTIAL)


async def test_any_clash_with_an_unlisted_effect(isolated_env, tmp_path) -> None:
    ledger = EffectLedger(tmp_path)
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig, ledger=ledger)
        await caught(rig, specs)
        ledger.begin("n1", "0MCPTEST", "cheat_put")  # K20's shape: not in the clash list
        await refused(specs["n3ds_break"](None, f"{CODE:#x}"), Reason.EFFECTS_CLASH)
        assert z_sent(rig) == []


async def test_any_backtrace_has_no_symbols_and_step_over_works(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        rig.g.stub.memory[0x1F0000] = bytes(0x11000)
        await specs["n3ds_break"](None, f"{CODE + 4:#x}")
        await _stopped(rig, CODE + 4)
        trace = await specs["n3ds_backtrace"](None)
        assert "no symbols: a title we did not build" in trace.text and f"#0 0x{CODE + 4:08x}" in trace.text and "#1" not in trace.text
        regs = await specs["n3ds_regs"](None)
        assert f"pc = 0x{CODE + 4:08x}" in regs.text
        rig.g.stub.run_path = [CODE + 8, CODE + 12]
        step = await specs["n3ds_step_over_break"](None)
        assert "stepped over the breakpoint and continued" in step.text
        assert rig.g.stub.breakpoints == {CODE + 4: 4}


async def test_any_step_over_stop_mid_map_read_propagates_failed(isolated_env, tmp_path) -> None:
    """H1-7: ``in_code`` swallows only a Refused fence; a fault that answers the map read (a Failed) reaches the caller, not "outside the code"."""
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        rig.g.stub.memory[0x1F0000] = bytes(0x11000)
        await specs["n3ds_break"](None, f"{CODE + 4:#x}")
        collected = rig.g.client.catch_session.stops_collected
        await _stopped(rig, CODE + 4)
        with anyio.fail_after(3):  # the stop's own collect also sends ``q`` packets: one of them could take the one-shot reply below
            while rig.g.client.catch_session.stops_collected == collected:
                await anyio.sleep(0.02)
        rig.g.client.catch_session._regions = None  # noqa: SLF001 - the cached map would answer without a packet
        reply_once(rig.g.stub, b"q", fault_reply(rig.g.stub.attached.pid))  # the first q the map read sends
        with pytest.raises(Failed) as exc:
            await specs["n3ds_step_over_break"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED


TOP_CODE, TOP_DATA = 0xFFFFE000, 0xFFFFD000  # the highest pages: the largest addresses an argument can name
TOP_MAP = (*MAP, (TOP_CODE, 0xFFFFFFFF, "r-x", "Code"), (TOP_DATA, TOP_CODE, "rw-", "Private"))


async def test_any_replies_hold_no_dump_at_the_largest_arguments(isolated_env, tmp_path) -> None:
    """IP8 on K18's own replies: break, watchpoint (set and clear) and backtrace."""
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig)
        await caught(rig, specs)
        rig.g.stub.set_map(*TOP_MAP)
        rig.g.stub.text_blocks[0xFFFFFF00] = KIT_TEXT * 2
        rig.g.stub.memory[TOP_DATA] = bytes(0x1000)
        replies = [await specs["n3ds_break"](None, "0xfffffff8"), await specs["n3ds_break"](None, "0xfffffffb"),
                   await specs["n3ds_watchpoint"](None, "0xffffdffc", "access", True, 4),
                   await specs["n3ds_watchpoint"](None, "0xffffdffc", "access", False, 4),
                   await specs["n3ds_break"](None, "0xfffffff8", False)]  # fmt: skip
        await specs["n3ds_break"](None, "0xfffffff8")
        await _stopped(rig, 0xFFFFFFF8)
        replies.append(await specs["n3ds_backtrace"](None))
        for reply in replies:
            assert_reply_minimal(reply.text)
            assert_reply_minimal(json.dumps(reply.data, default=str))
        assert "ffffff" in replies[-1].text.lower()


async def test_any_clear_and_step_over_are_never_refused_by_the_clash_list(isolated_env, tmp_path) -> None:
    """N3: a clear (and a step-over) never meets ``effects_clash``; a set does."""
    ledger = EffectLedger(tmp_path)
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig, ledger=ledger)
        await caught(rig, specs)
        await specs["n3ds_break"](None, f"{CODE + 4:#x}")
        await _stopped(rig, CODE + 4)

        def clash(*_a):
            raise Refused(Reason.EFFECTS_CLASH, "an unlisted effect is live")

        ledger.check_clash = clash  # type: ignore[method-assign]
        await refused(specs["n3ds_break"](None, f"{CODE + 8:#x}"), Reason.EFFECTS_CLASH)
        rig.g.stub.run_path = [CODE + 8, CODE + 12]
        await specs["n3ds_step_over_break"](None)  # a step-over is not a set
        await specs["n3ds_break"](None, f"{CODE + 4:#x}", False)  # the clear goes through
        assert CODE + 4 not in rig.g.stub.breakpoints


async def test_any_a_symbol_titles_watchpoint_refuses_a_size_it_would_ignore(isolated_env, tmp_path) -> None:
    """N6: the ELF path uses the symbol's own size, so a ``size`` other than the default is refused, not silently ignored."""
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        error = await refused(specs["n3ds_watchpoint"](None, "g_counter", "write", True, 2), Reason.BAD_ARGUMENT)
        assert "size" in error.text and rig.g.stub.hw_watch == []
        await specs["n3ds_watchpoint"](None, "g_counter", "write", True, 4)
        assert len(rig.g.stub.hw_watch) == 1


async def test_run_end_names_what_is_still_set_and_sends_nothing(isolated_env, tmp_path) -> None:
    """S1: ``n3ds_run_end`` (a SAFETY tool) reports from the ledger and adds no packet; the catch's end clears the break."""
    from tests.fakes.clock import FakeClock
    from tests.test_run_tools import Guard
    from threeds_mcp.run import RunStore
    from threeds_mcp.run.tools import build_run_tools

    ledger = EffectLedger(tmp_path)
    async with catch_client(tmp_path, flags=ANY) as rig:
        specs = any_tools(rig, ledger=ledger)
        await caught(rig, specs)
        await specs["n3ds_break"](None, f"{CODE + 4:#x}")
        run = RunStore(tmp_path / "runs", FakeClock(), inflight=lambda: 0)
        run_tools = {t.name: t.fn for t in build_run_tools(SimpleNamespace(run=run, guard=Guard()), lambda: None,
                                                          effects_left=lambda: ledger.left_on("n1"))}
        await run_tools["n3ds_run_start"](None, "r")
        before = list(rig.g.stub.log)
        ended = await run_tools["n3ds_run_end"](None, "FAIL")
        assert list(rig.g.stub.log) == before and rig.g.stub.breakpoints == {CODE + 4: 4}
        assert "n3ds_catch_end clears them" in ended.text and ended.data["effects_left"] == ["break_any in 0MCPTEST"]
