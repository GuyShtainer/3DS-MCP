"""The break tools of K6-2: breakpoints, one watchpoint per console, continue and step-over (KIT-PLAN 2.K6-2, R3, R10.1)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_client, catch_rig, run_session
from tests.kit6_support import G_BSS, G_COUNTER, G_RO, G_SPLIT, KIT_TEXT, MAIN, WORK, caught, kit_tools, make_source
from tests.test_tool_groups import selection_for, wired
from threeds_mcp.gdb.breaks import WatchBook
from threeds_mcp.gdb.rsp import RspError, frame
from tests.h1_support import fault_reply, reply_once
from threeds_mcp.server.results import Failed, Reason, Refused, ResultClass, Unknown

pytestmark = pytest.mark.anyio

FLAGS = ("gdb_attach", "gdb_kill", "link_launch_app", "gdb_break")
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
    await rig.g.stub.push_break(address, after_resume=rig.g.client.catch_session.state == "running")
    with anyio.fail_after(3):
        while rig.g.client.catch_session.state != "stopped":
            await anyio.sleep(0.02)


async def test_break_tools_hidden_flag_off(isolated_env) -> None:
    registry = wired(selection_for("all"))
    assert all(name in registry._specs for name in BREAK_TOOLS)  # noqa: SLF001
    assert not set(BREAK_TOOLS) & set(registry.names())
    assert all(registry._specs[name].requires_flag == "gdb_break" for name in BREAK_TOOLS)  # noqa: SLF001
    assert all(registry._specs[name].requires_flag is None for name in ("n3ds_regs", "n3ds_var", "n3ds_memmap"))  # noqa: SLF001


@pytest.mark.parametrize("kwargs", [{"record": False}, {"dirty": True}, {"record_build_id": "other-build"}, {"running_build_id": "other-build"}, {"elf_sha": None},
                                    {"elf_sha": "f" * 64}])
async def test_break_refused_without_clean_record(isolated_env, tmp_path, kwargs) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path, **kwargs))
        await caught(rig, specs)
        await refused(specs["n3ds_break"](None, "main"), Reason.C10_UNTRACKED)
        await refused(specs["n3ds_watchpoint"](None, "g_counter"), Reason.C10_UNTRACKED)
        assert z_sent(rig) == []  # nothing left the Mac


async def test_break_record_without_elf_sha256_is_refused_for_that_reason(isolated_env, tmp_path) -> None:
    """B1/D1: the hash mismatch would refuse a missing field anyway, so the reason text is what proves the field is required."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path, elf_sha=None))
        await caught(rig, specs)
        with pytest.raises(Refused) as exc:
            await specs["n3ds_break"](None, "main")
        assert exc.value.reason is Reason.C10_UNTRACKED and "no elf_sha256" in str(exc.value)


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


async def test_break_stop_waits_for_the_continue_that_ran_the_app(isolated_env, tmp_path) -> None:
    """The K6 flake, forced: the stub has acked the tool's ``c`` but not run it. A stop pushed now must wait for it; pushed at once it
    would note the PC first, and the late ``c`` would re-hit the break (Luma has no step over it): a second stop, a lost catch."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        stub = rig.g.stub
        with anyio.fail_after(3):
            while not stub.resumed:  # the c of the catch itself is handled first
                await anyio.sleep(0)
        stub.hold_c = anyio.Event()
        await specs["n3ds_break"](None, "main+4")
        async with anyio.create_task_group() as tasks:
            tasks.start_soon(_stopped, rig, MAIN + 4)
            for _ in range(20):
                await anyio.sleep(0)
            assert stub.pc is None and not stub.resumed  # nothing was pushed ahead of the c
            stub.hold_c.set()
        assert stub.pc == MAIN + 4
        assert "main+0x4" in (await specs["n3ds_regs"](None)).text
        await specs["n3ds_break"](None, "main+4", False)
        assert rig.g.client.catch_session.ended is None and rig.latches == []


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
        await specs["n3ds_watchpoint"](None, "g_counter", "write", False)
        assert rig.g.stub.hw_watch == [] and G_BSS
        # a second session of the same console counts too (N6: its put is refused, nothing goes on the wire)
        other = _OtherSession(rig.g.client.catch_session.console_id)
        book.note(other)  # type: ignore[arg-type]
        assert book.armed(other.console_id) == 1 and book.armed("another-console") == 0
        await refused(specs["n3ds_watchpoint"](None, "g_counter"), Reason.WATCH_LIMIT)
        assert z_sent(rig) == [f"Z2,{G_COUNTER:x},4", f"z2,{G_COUNTER:x},4"] and rig.g.stub.hw_watch == []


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
    """B1: with two watchpoints set a detach leaves the second armed in hardware; this is why the Mac allows one. N6: sent as a D."""
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        rig.session.allow_breaks = True
        await rig.session.set_point(2, 0x200000, 4)
        await rig.session.set_point(3, 0x200010, 4)
        assert len(rig.stub.hw_watch) == 2
        assert await rig.session.request(f"D;{rig.session.pid:x}") == b"OK"  # the wire, not the fake's helper
        assert rig.stub.hw_watch == [(3, 0x200010, 4)] and rig.stub.breakpoints == {}


async def test_lost_session_still_counts(isolated_env, tmp_path) -> None:
    """N4: a lost session keeps its points, so its watchpoint still counts against the one per console."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        book = WatchBook()
        specs = kit_tools(rig, make_source(tmp_path), book)
        await caught(rig, specs)
        await specs["n3ds_watchpoint"](None, "g_counter")
        live = rig.g.client.catch_session
        await live.lost("test loss", force_latch=True)
        assert live.points and book.armed(live.console_id) == 1


async def test_break_other_process_refused(isolated_env, tmp_path) -> None:
    """S1 (R3): an address inside another process's ELF, or outside the caught app's executable ranges, is REFUSED; nothing is sent."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        for place in ("0x08000000", "0x00140000", "0x00300000", "0x00180000", "0x00100080", "0x0010007f"):
            await refused(specs["n3ds_break"](None, place), Reason.BREAK_OUTSIDE_TEXT if place != "0x0010007f" else Reason.BAD_ARGUMENT)
        assert z_sent(rig) == []


async def test_break_offset_bases(isolated_env, tmp_path) -> None:
    """S3: ``0x`` offsets are hex, others decimal (a leading zero too); a bad offset is bad_argument, never an internal error."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await specs["n3ds_break"](None, "main+012")  # decimal 12
        await specs["n3ds_break"](None, "main+0x10")
        assert set(rig.g.stub.breakpoints) == {MAIN + 12, MAIN + 16}
        await refused(specs["n3ds_break"](None, "main+010"), Reason.BAD_ARGUMENT)  # decimal 10, unaligned
        for bad in ("main+0x", "main+0xzz", "main+-4", "main+1e3", "main+ 4"):
            await refused(specs["n3ds_break"](None, bad), Reason.BAD_ARGUMENT)


async def test_break_reads_original_bytes(isolated_env, tmp_path) -> None:
    """SO1: one ``m`` at the address before its ``Z``; the bytes are kept with the point."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        mark = len(rig.g.stub.log)
        await specs["n3ds_break"](None, "main+4")
        wire = [p for p in rig.g.stub.log[mark:] if p[:1] in "mZz"]
        assert wire == [f"m{MAIN + 4:x},4", f"Z0,{MAIN + 4:x},4"], wire
        assert rig.g.client.catch_session.point_bytes[(0, MAIN + 4, 4)] == KIT_TEXT[4:8]


# ---- step-over (K6 fix, SO1 to SO8) ----------------------------------------------------------------------------------------
def _wire(rig, mark: int) -> list[str]:
    return [p for p in rig.g.stub.log[mark:] if p[:1] in "zZ" or p == "c"]


async def _at_break(rig, specs, place: str = "main+4", address: int = MAIN + 4, text: bytes | None = None, **stop_kw) -> None:
    if text is not None:
        rig.g.stub.text_blocks[MAIN] = text
    await specs["n3ds_break"](None, place)
    await _stopped_with(rig, address, **stop_kw)


async def _stopped_with(rig, address: int, **kw) -> None:
    live = rig.g.client.catch_session
    serial = live._stop_serial  # noqa: SLF001
    await rig.g.stub.push_break(address, after_resume=live.state == "running", **kw)
    with anyio.fail_after(3):
        while live.state != "stopped" or live._stop_serial == serial:  # noqa: SLF001
            await anyio.sleep(0.02)


def _text(**words: int) -> bytes:
    """KIT_TEXT with the ARM word at the given offsets replaced (``at4=...``)."""
    data = bytearray(KIT_TEXT)
    for name, word in words.items():
        offset = int(name[2:])
        data[offset : offset + 4] = word.to_bytes(4, "little")
    return bytes(data)


async def test_step_over_sequence(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)  # running
        await _at_break(rig, specs)
        rig.g.stub.run_path = [MAIN + 4, MAIN + 8, MAIN + 12]
        mark = len(rig.g.stub.log)
        result = await specs["n3ds_step_over_break"](None)
        await anyio.sleep(0.1)
        assert "stepped over the breakpoint and continued" in result.text
        assert _wire(rig, mark) == [f"z0,{MAIN + 4:x},4", f"Z0,{MAIN + 8:x},4", "c", f"z0,{MAIN + 8:x},4", f"Z0,{MAIN + 4:x},4", "c"]
        assert rig.g.stub.breakpoints == {MAIN + 4: 4}  # the temporary point is gone
        live = rig.g.client.catch_session
        assert live.state == "running" and list(live.points) == [(0, MAIN + 4, 4)]


async def test_step_over_bl_point_at_target(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, text=_text(at4=0xEB000001))  # bl: target pc + 8 + 4
        rig.g.stub.run_path = [MAIN + 4, MAIN + 16]
        mark = len(rig.g.stub.log)
        await specs["n3ds_step_over_break"](None)
        assert f"Z0,{MAIN + 16:x},4" in _wire(rig, mark)
        assert rig.g.stub.breakpoints == {MAIN + 4: 4}


async def test_step_over_refused_sends_nothing(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, text=_text(at4=0xE8BD8010))  # pop {r4, pc}
        mark = len(rig.g.stub.log)
        with pytest.raises(Refused) as exc:
            await specs["n3ds_step_over_break"](None)
        assert exc.value.reason is Reason.BAD_ARGUMENT and "load multiple" in exc.value.text and "n3ds_break(on=false)" in exc.value.text
        assert rig.g.stub.log[mark:] == [] and rig.g.stub.breakpoints == {MAIN + 4: 4}


async def test_step_over_branch_to_self_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, text=_text(at4=0xEAFFFFFE))  # b .
        mark = len(rig.g.stub.log)
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)
        assert rig.g.stub.log[mark:] == []


async def test_step_over_next_outside_fence_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, text=_text(at4=0xEB000100))  # bl far past the text
        mark = len(rig.g.stub.log)
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)
        assert rig.g.stub.log[mark:] == []


async def test_step_over_never_exceeds_break_max(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        for offset in (0, 16, 20, 24, 28, 32, 36):
            await specs["n3ds_break"](None, f"main+{offset}")
        await _at_break(rig, specs)  # the eighth
        assert len(rig.g.stub.breakpoints) == 8
        rig.g.stub.run_path = [MAIN + 4, MAIN + 8]
        mark = len(rig.g.stub.log)
        await specs["n3ds_step_over_break"](None)
        held, peak = 8, 0
        for packet in _wire(rig, mark):
            if packet[:2] == "Z0":
                held += 1
            elif packet[:2] == "z0":
                held -= 1
            peak = max(peak, held)
        assert peak <= 8 and len(rig.g.stub.breakpoints) == 8 and (MAIN + 8) not in rig.g.stub.breakpoints


async def test_step_over_onto_our_breakpoint(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await specs["n3ds_break"](None, "main+8")
        await _at_break(rig, specs)
        rig.g.stub.run_path = [MAIN + 4, MAIN + 8]
        mark = len(rig.g.stub.log)
        result = await specs["n3ds_step_over_break"](None)
        assert "stepped onto the breakpoint" in result.text and result.cls is ResultClass.OK
        assert _wire(rig, mark) == [f"z0,{MAIN + 4:x},4", "c", f"Z0,{MAIN + 4:x},4"]  # no temporary Z0, no final c
        assert rig.g.client.catch_session.state == "stopped" and set(rig.g.stub.breakpoints) == {MAIN + 4, MAIN + 8}


async def test_step_over_other_stop_restores(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        rig.g.stub.c_replies = [rig.g.stub.break_reply(MAIN + 8, tid=0x77)]  # another thread's stop
        result = await specs["n3ds_step_over_break"](None)
        assert "before the step ended" in result.text and result.cls is ResultClass.OK
        assert rig.g.stub.breakpoints == {MAIN + 4: 4} and rig.g.client.catch_session.state == "stopped"


async def test_step_over_same_thread_stop_elsewhere_is_not_the_step(isolated_env, tmp_path) -> None:
    """B9: a swbreak on the stepping thread at another PC (a hard-coded bkpt) is not the temporary stop."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        rig.g.stub.c_replies = [rig.g.stub.break_reply(MAIN + 12)]
        result = await specs["n3ds_step_over_break"](None)
        assert "before the step ended" in result.text and "continued" not in result.text
        assert rig.g.stub.breakpoints == {MAIN + 4: 4} and rig.g.client.catch_session.state == "stopped"


async def test_step_over_watch_stop_at_next_pc_is_not_the_step(isolated_env, tmp_path) -> None:
    """S1: a watchpoint hit is reported after the access, so its PC can equal the step's next address; it is not the temporary stop."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        stub = rig.g.stub
        stub.c_replies = [stub.break_reply(MAIN + 8).replace(b"swbreak:;", b"watch:00123400;")]
        result = await specs["n3ds_step_over_break"](None)
        assert "before the step ended" in result.text and "continued" not in result.text and result.cls is ResultClass.OK
        assert stub.breakpoints == {MAIN + 4: 4} and rig.g.client.catch_session.state == "stopped"


async def test_step_over_fault_restores(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        pid = rig.g.stub.attached.pid
        rig.g.stub.c_replies = [b"T0bthread:p%x.%x;core:0;" % (pid, pid)]
        with pytest.raises(Failed) as exc:  # H1-2: the z, Z and c went out, so FAILED (was REFUSED)
            await specs["n3ds_step_over_break"](None)
        assert exc.value.reason is Reason.CATCH_STOPPED
        assert rig.g.stub.breakpoints == {MAIN + 4: 4} and rig.g.client.catch_session.state == "stopped"


async def test_step_over_non_stop_reply_fails_closed(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        live = rig.g.client.catch_session
        before, stop, serial = live.kind, live.last_stop, live._stop_serial  # noqa: SLF001
        rig.g.stub.c_replies = [b"E01"]
        result = await specs["n3ds_step_over_break"](None)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.GDB_UNAVAILABLE
        assert live.kind == before and live.last_stop is stop and live._stop_serial == serial  # noqa: SLF001 - on_stop never ran
        assert live.state == "stopped" and rig.g.stub.breakpoints == {MAIN + 4: 4}


async def test_step_over_no_stop_latches_unknown(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        rig.g.stub.run_path = [MAIN + 4]  # the temporary point is never reached
        with pytest.raises(Unknown) as exc:
            await specs["n3ds_step_over_break"](None)
        assert exc.value.reason is Reason.CATCH_LOST
        assert rig.g.client.catch_session.ended is not None


async def test_step_over_cleanup_failure_latches(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        rig.g.stub.run_path = [MAIN + 4, MAIN + 8]
        rig.g.stub.refuse_z_at = {MAIN + 8}  # the temporary point cannot be cleared
        with pytest.raises(Unknown) as exc:
            await specs["n3ds_step_over_break"](None)
        assert exc.value.reason is Reason.CATCH_LOST
        assert rig.g.client.catch_session.ended is not None


async def test_step_over_thumb_mode_from_cpsr(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, "work", WORK, cpsr=0x60000030)
        rig.g.stub.run_path = [WORK, WORK + 2]
        mark = len(rig.g.stub.log)
        await specs["n3ds_step_over_break"](None)
        assert _wire(rig, mark)[:3] == [f"z0,{WORK:x},2", f"Z0,{WORK + 2:x},2", "c"]
        assert rig.g.stub.breakpoints == {WORK: 2}


async def test_step_over_mode_mismatch_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, "work", WORK, cpsr=0x60000010)  # a Thumb breakpoint, an ARM stop
        mark = len(rig.g.stub.log)
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)
        assert rig.g.stub.log[mark:] == []


async def test_step_over_needs_our_breakpoint(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _stopped_with(rig, MAIN + 8)  # a stop with no breakpoint of ours there
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)
        await specs["n3ds_break"](None, "main+8")
        await _stopped_with(rig, MAIN + 12)  # SO8: a PC that is not exactly the point's address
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


async def test_continue_on_own_breakpoint_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, "main", MAIN)
        mark = len(rig.g.stub.log)
        with pytest.raises(Refused) as exc:
            await specs["n3ds_continue"](None)
        assert exc.value.reason is Reason.BAD_ARGUMENT and "n3ds_step_over_break" in exc.value.text
        assert rig.g.stub.log[mark:] == [] and rig.g.client.catch_session.state == "stopped"


async def test_continue_after_foreign_breakpoint_stop_refused(isolated_env, tmp_path) -> None:
    """N3, SO8: a breakpoint-class stop at a PC that was never ours (a hard-coded bkpt) is not continued: it would hit again."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _stopped_with(rig, MAIN + 8)  # not one of our points, never was
        mark = len(rig.g.stub.log)
        await refused(specs["n3ds_continue"](None), Reason.BAD_ARGUMENT)
        assert rig.g.stub.log[mark:] == [] and rig.g.client.catch_session.state == "stopped"


async def test_continue_after_clearing_our_breakpoint(isolated_env, tmp_path) -> None:
    """The way out the refusals name: clear the breakpoint it stopped on, then continue (the address stays ours for N3)."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        await specs["n3ds_break"](None, "main+4", False)
        result = await specs["n3ds_continue"](None)
        assert "continued" in result.text and rig.g.client.catch_session.state == "running"


async def test_continue_after_watch_stop(isolated_env, tmp_path) -> None:
    """A watchpoint hit is a breakpoint-class stop at a PC that is not ours, and continuing it is what the tool is for."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await specs["n3ds_watchpoint"](None, "g_counter")
        live = rig.g.client.catch_session
        await anyio.sleep(0.1)
        serial = live._stop_serial  # noqa: SLF001
        stub = rig.g.stub
        await stub._streams[-1].send(frame(stub.break_reply(MAIN + 8).replace(b"swbreak:;", b"watch:00200010;")))  # noqa: SLF001
        with anyio.fail_after(3):
            while live.state != "stopped" or live._stop_serial == serial:  # noqa: SLF001
                await anyio.sleep(0.02)
        result = await specs["n3ds_continue"](None)
        assert "continued" in result.text and live.state == "running"


async def test_step_over_process_exit_is_not_caught(isolated_env, tmp_path) -> None:
    """N1, B20, H1-1: the app exits during the step (a W reply to the c): the catch is over, and the tool says so. The z, Z and c went
    out, so the answer is FAILED, never REFUSED."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        rig.g.stub.c_replies = [b"W00"]
        with pytest.raises(Failed) as exc:
            await specs["n3ds_step_over_break"](None)
        assert exc.value.reason is Reason.NOT_CAUGHT
        assert rig.g.client.catch_session is None or rig.g.client.catch_session.ended is not None


async def test_step_over_cancelled_mid_step_halts_and_restores(isolated_env, tmp_path) -> None:
    """S3, B21: an MCP cancel while the app runs to the temporary point: the app is interrupted (\\x03) and waited for, the points are
    put back to a halted app, and the session stays alive and stopped."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        stub, live = rig.g.stub, rig.g.client.catch_session
        stub.run_path = [MAIN + 4]  # the temporary point is never reached: the app just runs
        mark, heads = len(stub.log), len(stub.received_heads)
        with anyio.move_on_after(0.2) as scope:
            await specs["n3ds_step_over_break"](None)
        assert scope.cancel_called
        assert "\x03" in stub.received_heads[heads:]
        assert _wire(rig, mark) == [f"z0,{MAIN + 4:x},4", f"Z0,{MAIN + 8:x},4", "c", f"z0,{MAIN + 8:x},4", f"Z0,{MAIN + 4:x},4"]
        assert stub.breakpoints == {MAIN + 4: 4} and list(live.points) == [(0, MAIN + 4, 4)]
        assert live.ended is None and live.state == "stopped"


async def test_step_over_cleanup_failure_forces_the_latch(isolated_env, tmp_path) -> None:
    """B19: a failed restore loses the session with ``force_latch`` (the loss must latch whatever a resume proof says)."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        live = rig.g.client.catch_session
        calls: list[bool] = []
        real = live.lose

        async def spy(why: str, *, force_latch: bool = False) -> None:
            calls.append(force_latch)
            await real(why, force_latch=force_latch)

        live.lose = spy  # type: ignore[method-assign]
        rig.g.stub.run_path = [MAIN + 4, MAIN + 8]
        rig.g.stub.refuse_z_at = {MAIN + 8}
        with pytest.raises(Unknown):
            await specs["n3ds_step_over_break"](None)
        assert calls and all(calls)


async def test_step_over_without_kept_bytes_refused(isolated_env, tmp_path) -> None:
    """B22: no bytes were kept under the breakpoint (empty read): nothing is sent."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        rig.g.client.catch_session.point_bytes.clear()
        mark = len(rig.g.stub.log)
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)
        assert rig.g.stub.log[mark:] == []


async def test_break_with_less_than_one_instruction_left_refused(isolated_env, tmp_path) -> None:
    """B18: the text ends one byte past the last whole word, so no instruction fits there."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path, text=KIT_TEXT + b"\x00"))
        await caught(rig, specs)
        await refused(specs["n3ds_break"](None, f"{MAIN + len(KIT_TEXT):#x}"), Reason.BREAK_OUTSIDE_TEXT)
        assert z_sent(rig) == []


@pytest.mark.parametrize("word", [0xE49F0004, 0xE8BF0001])
async def test_step_over_writeback_to_pc_refused(isolated_env, tmp_path, word) -> None:
    """N4 through the tool: ``ldr r0, [pc], #4`` and ``ldm pc!, {r0}`` send nothing."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs, text=_text(at4=word))
        mark = len(rig.g.stub.log)
        await refused(specs["n3ds_step_over_break"](None), Reason.BAD_ARGUMENT)
        assert rig.g.stub.log[mark:] == []


async def test_continue_send_failure_leaves_the_state_stopped(isolated_env, tmp_path) -> None:
    """N2: ``continue_`` says "running" only once the ``c`` is out; a send that fails leaves the state as it was."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _stopped_with(rig, MAIN + 8)
        live = rig.g.client.catch_session

        async def broken(_packet) -> None:
            raise RspError("the socket broke")

        live._send = broken  # type: ignore[method-assign]  # noqa: SLF001
        with pytest.raises(RspError):
            await live.continue_()
        assert live.state == "stopped"


async def test_step_over_stop_mid_first_clear_latches(isolated_env, tmp_path) -> None:
    """H1-5: a fault answers the step-over's first ``z``: the point is half-cleared, so the loss is latched UNKNOWN, never a bare FAILED."""
    async with catch_client(tmp_path, flags=FLAGS) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        await _at_break(rig, specs)
        live = rig.g.client.catch_session
        reply_once(rig.g.stub, b"z0,", fault_reply(rig.g.stub.attached.pid))
        with pytest.raises(Unknown) as exc:
            await specs["n3ds_step_over_break"](None)
        assert exc.value.reason is Reason.CATCH_LOST
        assert live.ended is not None and live.ended.latched
