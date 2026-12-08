"""The read tools of K6-1: regs, threads, backtrace, memmap and var on a caught app (KIT-PLAN 2.K6-1, R2.2, R2.4, R7)."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_client
from tests.kit6_support import BUILD_ID, G_BIG, G_BSS, G_COUNTER, G_RO, MAIN, caught, kit_tools, make_source
from threeds_mcp.gdb.rawbytes import check_no_raw_bytes
from threeds_mcp.gdb.rsp import frame
from threeds_mcp.server.results import Failed, Reason, Refused

pytestmark = pytest.mark.anyio

REGIONS = "00100000 - 00180000 r-x Code\n001f0000 - 00204000 rw- Private\n"


async def _stopped(rig, address: int = MAIN + 4) -> None:
    await rig.g.stub.push_break(address)
    with anyio.fail_after(3):
        while rig.g.client.catch_session.state != "stopped":
            await anyio.sleep(0.02)


async def test_var_reads_by_interrupt_flag_off(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        rig.g.stub.memory[G_COUNTER] = (1234).to_bytes(4, "little")
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        result = await specs["n3ds_var"](None, "g_counter")
        assert "1234" in result.text and "read by interrupt" in result.text
        assert result.data["value"] == 1234  # the recipe runner's var check reads this
        assert rig.g.stub.count("interrupt") == 1
        check_no_raw_bytes(result.text)


async def test_var_carries_an_integer_value_for_1_2_and_8_byte_reads_and_none_for_other_sizes(isolated_env, tmp_path) -> None:
    """K7-4 C3 N1: the recipe runner's var check reads ``value``; it is there for every size in INT_SIZES, not only 4 bytes."""
    async with catch_client(tmp_path) as rig:
        rig.g.stub.memory[G_BIG] = bytes(range(0xF0, 0x100))  # 16 bytes: f0 f1 f2 ... ff
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        want = {1: 0xF0, 2: 0xF1F0, 8: 0xF7F6F5F4F3F2F1F0}
        for length, value in want.items():
            result = await specs["n3ds_var"](None, "g_big", 0, length)
            assert result.data["size"] == length and result.data["value"] == value, length
        assert "value" not in (await specs["n3ds_var"](None, "g_big", 0, 3)).data  # 3 bytes: saved, no integer
        assert "value" not in (await specs["n3ds_var"](None, "g_big")).data  # the whole 16 bytes: saved, no integer


async def test_var_reads_while_running_flag_on(isolated_env, tmp_path) -> None:
    flags = ("gdb_attach", "gdb_kill", "link_launch_app", "gdb_read_running")
    async with catch_client(tmp_path, flags=flags) as rig:
        rig.g.stub.memory[G_COUNTER] = (77).to_bytes(4, "little")
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        before = rig.g.stub.count("interrupt")
        result = await specs["n3ds_var"](None, "g_counter")
        assert "77" in result.text and "read while running" in result.text
        assert rig.g.stub.count("interrupt") == before


async def test_var_size_comes_from_symbol_and_saves_hex(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        rig.g.stub.memory[G_BIG] = bytes(range(16))
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        result = await specs["n3ds_var"](None, "g_big")
        assert "16 bytes saved" in result.text and "value" not in result.data  # no number for a 16-byte read
        saved = list((tmp_path / "run" / "catch").glob("var-g_big.hex"))
        assert saved and saved[0].read_text().strip() == bytes(range(16)).hex()
        rig.g.stub.memory[G_BSS] = (5).to_bytes(4, "little")
        bss = await specs["n3ds_var"](None, "g_bss")
        assert "g_bss = " in bss.text


async def test_var_past_symbol_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        with pytest.raises(Refused) as caught_exc:
            await specs["n3ds_var"](None, "g_counter", 2, 4)
        assert caught_exc.value.reason is Reason.CATCH_FENCE


async def test_var_rodata_and_unknown_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        for name in ("g_ro", "nonesuch", "main"):
            with pytest.raises(Refused) as caught_exc:
                await specs["n3ds_var"](None, name)
            assert caught_exc.value.reason is Reason.NOT_A_GLOBAL, name


async def test_read_tools_not_caught(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        for name, args in (("n3ds_regs", ()), ("n3ds_threads", ()), ("n3ds_backtrace", ()), ("n3ds_memmap", ()), ("n3ds_var", ("g_counter",))):
            with pytest.raises(Refused) as caught_exc:
                await specs[name](None, *args)
            assert caught_exc.value.reason is Reason.NOT_CAUGHT, name


async def test_regs_and_backtrace_refused_while_running(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        for name in ("n3ds_regs", "n3ds_backtrace"):
            with pytest.raises(Refused) as caught_exc:
                await specs[name](None)
            assert caught_exc.value.reason is Reason.CATCH_FENCE, name


async def test_regs_and_backtrace_after_a_stop(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        rig.g.stub.memory[0x1F0000] = bytes(range(256)) * 64  # the stack: the stop's sp is 0x200000
        rig.g.stub.memory[0x200000] = bytes(0x4000)
        await _stopped(rig)
        regs = await specs["n3ds_regs"](None)
        assert "pc = 0x00100004" in regs.text and "main+0x4" in regs.text and "sp = 0x00200000" in regs.text
        trace = await specs["n3ds_backtrace"](None)
        assert "#0" in trace.text and "main" in trace.text
        check_no_raw_bytes(regs.text + trace.text)


async def test_threads_listed(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        result = await specs["n3ds_threads"](None)
        assert "thread(s)" in result.text and result.data["threads"]


async def test_memmap_listed_and_partial(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        rig.g.stub.regions_text = REGIONS
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        result = await specs["n3ds_memmap"](None)
        assert "2 mapping(s)" in result.text and "001f0000-00204000 rw- Private" in result.text and not result.data["partial"]
        rig.g.stub.regions_text = "00100000 - 00180000 r-x Code\n" * 20
        rig.g.stub.regions_cut = True
        await _stopped(rig)  # a new stop drops the cached list
        cut = await specs["n3ds_memmap"](None)
        assert cut.data["partial"] is True and "partial" in cut.text


def test_fake_elf_sanity() -> None:
    assert BUILD_ID and G_RO and G_BSS


@pytest.mark.parametrize(
    ("tool", "head"),
    [("n3ds_regs", "q"), ("n3ds_threads", "q"), ("n3ds_backtrace", "q"), ("n3ds_memmap", "q"), ("n3ds_var", "m")],
)
async def test_a_stop_that_answers_the_first_read_is_failed_catch_stopped(isolated_env, tmp_path, tool: str, head: str) -> None:
    """K6-F: the packet went out, then the app stopped: FAILED ``catch_stopped`` (never REFUSED), no latch, the session stopped."""
    async with catch_client(tmp_path) as rig:
        specs = kit_tools(rig, make_source(tmp_path))
        await caught(rig, specs)
        pid = rig.g.stub.attached.pid
        rig.g.stub.set_threads(pid, [MAIN + 4, MAIN + 8])
        rig.g.stub.memory[0x1F0000] = bytes(range(256)) * 64
        rig.g.stub.memory[0x200000] = bytes(0x4000)
        session = rig.g.client.catch_session
        for _ in range(2):  # two stops, each fully collected: the second drops the cached memory map and no collect read is left to eat the injected stop
            done = session.stops_collected
            await rig.g.stub.push_break(MAIN + 4)
            with anyio.fail_after(3):
                while session.stops_collected == done:
                    await anyio.sleep(0.02)
            await anyio.sleep(0.15)
        args = {"n3ds_regs": (pid + 1,), "n3ds_var": ("g_counter",)}.get(tool, ())
        rig.g.stub.inject_before[head] = [frame(rig.g.stub.break_reply(MAIN + 8))]  # the stop comes before the data
        rig.g.stub.regions_text = REGIONS  # not before: a stop's collect would cache the map and the memmap tool would send nothing
        with pytest.raises(Failed) as raised:
            await specs[tool](None, *args)
        assert raised.value.reason is Reason.CATCH_STOPPED
        assert rig.g.client.catch_session.state == "stopped"
        assert rig.g.client.catch_session.ended is None
        assert not rig.latches
