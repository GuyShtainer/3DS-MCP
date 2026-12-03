"""C1-A1 (bug 2): a boot-file read that fails is a clear FAILED, and with the link up it goes over the link, not vFile."""

from __future__ import annotations

import pytest

from tests.fakes.files import BOOT_PATH
from tests.fakes.gdb import gdb_rig
from tests.test_appprobe_memory import HELLO, harness, setup
from threeds_mcp.config import state_dir
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio


async def test_a_failed_vfile_boot_read_is_failed_with_its_text_not_internal(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)

        async def broken(path: str) -> bytes:
            raise FilesFailed("get x: RspError: boom")

        g.rig.files.get = broken
        text = await harness(g).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])
        assert text.startswith("FAILED") and "boom" in text and "FilesFailed" not in text, text


async def test_a_refused_boot_read_keeps_its_refusal(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        from threeds_mcp.server.results import Refused

        async def refused(path: str) -> bytes:
            raise Refused(Reason.PATH_POLICY, "no")

        g.rig.files.get = refused
        text = await harness(g).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])
        assert text.startswith("REFUSED"), text


async def test_boot_get_is_used_for_the_boot_file_and_vfile_is_not_touched(isolated_env):
    asked: list[str] = []
    vfile: list[str] = []

    async def own(path: str) -> bytes:
        asked.append(path)
        return g.rig.files.files[BOOT_PATH]

    async with gdb_rig(state_dir(), hello_seen=HELLO, boot_get=own) as g:
        await setup(g)
        real = g.rig.files.get

        async def spy(path: str) -> bytes:
            vfile.append(path)
            return await real(path)

        g.rig.files.get = spy
        text = await harness(g).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])
        assert text.startswith("OK"), text
        assert asked == [BOOT_PATH] and vfile == []


async def test_without_boot_get_the_vfile_get_is_used(isolated_env):
    vfile: list[str] = []
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        real = g.rig.files.get

        async def spy(path: str) -> bytes:
            vfile.append(path)
            return await real(path)

        g.rig.files.get = spy
        text = await harness(g).text("n3ds_peek", app="0MCPTEST", names=["g_frame"])
        assert text.startswith("OK") and vfile == [BOOT_PATH], text
