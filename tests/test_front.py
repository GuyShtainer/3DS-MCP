"""AT1a: the front proof (``gdb/front.py``) against the socket-level fake stub and the real client."""

from __future__ import annotations

import pytest

from tests.appprobe_support import ProbeManifest, Sym
from tests.fakes.files import BOOT_PATH
from tests.fakes.gdb import gdb_rig
from threeds_mcp.config import state_dir
from threeds_mcp.gdb import front
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio
HELLO = lambda manifest, pid: True  # noqa: E731 - a hello was answered in this pid
BOOT_WITH_START = "build_id=TESTBUILD1\nstart_ms=2\ng_frame_addr=0x100000\ng_build_id_addr=0x110000\n\n"
BOOT_WITHOUT_START = "build_id=TESTBUILD1\ng_frame_addr=0x100000\ng_build_id_addr=0x110000\n\n"


def manifest(**over) -> ProbeManifest:
    fields = dict(
        name="testapp", title_id="000400000F3DE700", process_name="0MCPTEST", logs=(BOOT_PATH,), build_id_symbol="g_build_id",
        frame_symbol="g_frame", regions=((0x100000, 0x40000),), probe=False,
        symbols=(Sym("g_frame", 4, "u32"), Sym("g_build_id", 32)),
    )  # fmt: skip
    return ProbeManifest(**{**fields, **over})


def seed(g, boot: str = BOOT_WITH_START, **over) -> None:
    g.rig.files.files[BOOT_PATH] = boot.encode()
    g.rig.manifests._by_name = {"testapp": manifest(**over)}  # noqa: SLF001


async def test_a_changing_frame_word_is_advancing(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        seed(g)
        g.stub.frame_ticks = True  # every read of the word adds one
        boot, _ = await front.boot_and_start(g.client, "0MCPTEST")
        assert await front.advancing(g.client, "0MCPTEST", boot, gap_s=0.01) is True


async def test_a_constant_frame_word_is_not_advancing(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        seed(g)
        boot, _ = await front.boot_and_start(g.client, "0MCPTEST")
        assert await front.read_frame(g.client, "0MCPTEST", boot) == 7
        assert await front.advancing(g.client, "0MCPTEST", boot, gap_s=0.01) is False


async def test_start_ms_is_read_from_a_boot_text_that_has_it_and_none_without(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        seed(g, BOOT_WITH_START)
        boot, start_ms = await front.boot_and_start(g.client, "0MCPTEST")
        assert start_ms == 2 and boot.build_id == "TESTBUILD1"
        seed(g, BOOT_WITHOUT_START)
        assert (await front.boot_and_start(g.client, "0MCPTEST"))[1] is None


@pytest.mark.parametrize("over, key", [({"frame_symbol": ""}, "frame_symbol"), ({"symbols": (Sym("g_build_id", 32),)}, "declared size")])
async def test_no_frame_symbol_or_no_size_is_refused_naming_the_key(isolated_env, over, key):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        seed(g, **over)
        boot, _ = await front.boot_and_start(g.client, "0MCPTEST")
        with pytest.raises(Refused, match=key) as caught:
            await front.read_frame(g.client, "0MCPTEST", boot)
        assert caught.value.reason is Reason.BAD_ARGUMENT


async def test_frame_words_that_differ_only_above_the_low_byte_are_advancing(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        seed(g)
        boot, _ = await front.boot_and_start(g.client, "0MCPTEST")
        real, lengths = g.client.read_symbol_span, []

        async def read(target, name, offset, length, *, boot=None):  # noqa: ANN001
            lengths.append(length)
            word = (0x100 if len(lengths) == 1 else 0x200).to_bytes(4, "little")  # the low byte is 0 both times
            g.stub.memory[0x100000] = word + g.stub.memory[0x100000][4:]
            return await real(target, name, offset, length, boot=boot)

        g.client.read_symbol_span = read
        assert await front.advancing(g.client, "0MCPTEST", boot, gap_s=0.01) is True
        assert lengths == [front.FRAME_WORD_BYTES] * 2 == [4, 4]


async def test_advancing_sleeps_the_given_gap_once_between_its_two_reads(isolated_env, monkeypatch):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        seed(g)
        g.stub.frame_ticks = True
        boot, _ = await front.boot_and_start(g.client, "0MCPTEST")
        sleeps, real_sleep = [], front.anyio.sleep

        async def sleep(seconds):  # noqa: ANN001
            sleeps.append(seconds)
            await real_sleep(0)

        monkeypatch.setattr(front.anyio, "sleep", sleep)
        assert await front.advancing(g.client, "0MCPTEST", boot) is True
        assert sleeps.count(front.G_FRAME_GAP_S) == 1 and front.G_FRAME_GAP_S == 0.1  # the default gap of the plan
        sleeps.clear()
        await front.advancing(g.client, "0MCPTEST", boot, gap_s=0.37)
        assert sleeps.count(0.37) == 1
