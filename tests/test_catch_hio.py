"""HIO, narrow (KIT-PLAN R2.3): Fwrite to fd 1 or 2 only, at most 4096 bytes; everything else is ENOSYS with no read."""

from __future__ import annotations

import anyio
import pytest

from tests.catch_support import catch_rig, run_session

pytestmark = pytest.mark.anyio


async def _hio(rig, func: str, *args: str) -> list[str]:
    await rig.stub.push_hio(func, *args)
    await anyio.sleep(0.15)
    return rig.stub.log


async def test_hio_fwrite_stdout_exact_len(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        rig.stub.memory[0x300000] = b"hello\nworld"
        await run_session(rig)
        log = await _hio(rig, "write", "1", "300000", "5")
        assert log[-2:] == ["m300000,5", "F5"]
        assert [r["text"] for r in rig.session.log.tail if r["kind"] == "stdout"] == ["hello"]


async def test_hio_fwrite_capped_4k(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        rig.stub.memory[0x300000] = b"a" * 8192
        await run_session(rig)
        log = await _hio(rig, "write", "2", "300000", "2000")
        assert log[-1] == "F1000" and sum(1 for p in log if p.startswith("m3")) == 8  # 4096 bytes in 512-byte reads
        assert any(r["kind"] == "stderr" for r in rig.session.log.tail)


async def test_hio_fwrite_fd3_enosys_no_read(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        before = len(rig.stub.log)
        log = await _hio(rig, "write", "3", "300000", "5")
        assert log[before:] == ["F-1,58"]


async def test_hio_open_enosys_no_read(tmp_path) -> None:
    async with catch_rig(tmp_path) as rig:
        await run_session(rig)
        before = len(rig.stub.log)
        log = await _hio(rig, "open", "300000/6", "2", "1b6")
        assert log[before:] == ["F-1,58"]
