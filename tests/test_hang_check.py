"""``n3ds_hang_check`` (KIT-PLAN K3): a spin and a two-thread deadlock found, a slow but moving frame alive, the helper's GPU-hang marker,
never a ``vKill``, the continue sent after the read, the two refusals, and the screenshot route with K8's perceptual compare."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from tests.catch_support import STACK_BASE, catch_client
from tests.test_appprobe_service import Rig as ProbeRig
from threeds_mcp.gdb import build_gdb_tools
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.hang import HangDeps, SourceFailed, SourceUnavailable
from threeds_mcp.gdb.rawbytes import check_no_raw_bytes
from threeds_mcp.gdb.unwind import frame_hook
from threeds_mcp.screens.image import Pixels, encode_png
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

SPIN_PC = 0x100010
WAIT_RANGE = (0x100400, 0x100440)  # the fake's svcWaitSynchronization symbol
SPIN_RANGE = (0x100000, 0x100100)  # the fake's kit_spin_loop symbol


def describe(addr: int) -> str:
    for (low, high), name in ((WAIT_RANGE, "svcWaitSynchronization"), (SPIN_RANGE, "kit_spin_loop")):
        if low <= addr < high:
            return f"0x{addr:08x} {name}+0x{addr - low:x}"
    return f"0x{addr:08x} ?"


def code(addr: int) -> bool:
    return WAIT_RANGE[0] <= addr < WAIT_RANGE[1] or SPIN_RANGE[0] <= addr < SPIN_RANGE[1]


async def caught(rig, *, probe: ProbeRig | None = None, deps: HangDeps | None = None, frames: bool = True):
    """The hang check's spec on a launched catch run; the symbolize hook is the fake's two-symbol table."""
    import dataclasses

    client = rig.g.client
    arming = LaunchArming(client, None)
    if deps is None and probe is not None:

        async def counters(session: Any, name: str) -> dict[str, Any]:
            return await probe.service.counters("testapp", probe.effect())

        deps = HangDeps(counters=counters, sleep=probe.world.sleep)
    specs = {s.name: s.fn for s in build_gdb_tools(rig.g.rig.console, client, arming=arming, hang=deps)}
    hook = frame_hook(describe, is_code=code) if frames else None
    old = client._catch_deps
    client.configure_catch(dataclasses.replace(old, mark_owed=arming.mark_owed, armed_bits=arming.bits, symbolize=(lambda name: hook) if hook else None))
    await specs["n3ds_launch"](None, "0MCPTEST", True)
    rig.g.stub.memory[STACK_BASE] = bytes(range(256)) * 64
    return specs, client.catch_session


def after_interrupt(stub) -> list[str]:
    """The stub's events from the last interrupt on."""
    names = [name for name, _ in stub.events]
    return names[len(names) - 1 - names[::-1].index("interrupt") :]


# ---- found ----------------------------------------------------------------------------------------------------------------------
async def test_a_spin_is_found(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0  # the frame counter stopped a second ago
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        assert not result.is_error and result.data["hung"] is True and result.data["threads"] == 1
        assert result.text.startswith("hung (probe): the frame counter stayed at")
        assert f"pc {SPIN_PC:#x}" in result.text and "kit_spin_loop+0x10" in result.text
        check_no_raw_bytes(result.text)
        saved = json.loads((tmp_path / "run" / "catch" / "hang-1.json").read_text())
        assert saved["threads"][0]["registers"]["pc"] == SPIN_PC and saved["threads"][0]["stack"]  # the raw stack stays in the file
        assert session.state == "running"  # the app was let go again


async def test_a_deadlock_names_both_threads(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        ids = rig.g.stub.set_threads(session.pid, [WAIT_RANGE[0] + 4, WAIT_RANGE[0] + 8])
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        assert result.data["hung"] is True and result.data["threads"] == 2
        for tid, pc in zip(ids, (WAIT_RANGE[0] + 4, WAIT_RANGE[0] + 8), strict=True):
            assert f"thread {tid}: pc {pc:#x}" in result.text
        assert result.text.count("svcWaitSynchronization+0x") == 2


async def test_a_frameless_leaf_keeps_its_callers_mark_in_the_report(isolated_env, tmp_path) -> None:
    """The unwinder's marks reach the report as the unwinder gives them (a guessed frame says so)."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        stack = bytearray(256 * 64)
        stack[0:4] = (SPIN_RANGE[0] + 0x41).to_bytes(4, "little")  # a code address on the stack: the leaf's caller
        rig.g.stub.memory[STACK_BASE] = bytes(stack)
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        assert "frame 1:" in result.text and "[guessed]" in result.text


# ---- alive ----------------------------------------------------------------------------------------------------------------------
async def test_a_slow_but_moving_frame_is_alive(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    probe.app.frame_period_s = 2.0  # half a frame per second
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        before = list(rig.g.stub.events)
        result = await specs["n3ds_hang_check"](None, 10, "probe")
        assert not result.is_error and result.data["hung"] is False
        assert result.text.startswith("alive: the frame counter moved") and "frames/s" in result.text
        assert rig.g.stub.events == before  # nothing was sent to the stub: no interrupt, no read
        assert not (tmp_path / "run" / "catch").exists() or not list((tmp_path / "run" / "catch").glob("hang-*"))


async def test_the_gpu_hang_marker_is_found(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    probe.app.gpu_hang = (0, 0)  # ABI 1.1, K9a's GPU group, nothing hung yet
    probe.world.at(probe.world.t + 3.0, lambda: setattr(probe.app, "gpu_hang", (1, 77)))  # the helper marks a hang while we watch
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        result = await specs["n3ds_hang_check"](None, 10, "probe")
        assert result.data["hung"] is True  # the frame counter is moving, the GPU marker is what says hung
        assert "GPU hang marker: 1 hang(s), the last at frame 77" in result.text
        assert "frame counter moved" in result.text


async def test_a_minor_zero_app_has_no_gpu_marker(isolated_env, tmp_path) -> None:
    probe = ProbeRig()  # gpu_hang is None: the app reports no GPU group
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        result = await specs["n3ds_hang_check"](None, 4, "probe")
        assert result.data["hung"] is False


# ---- never kills, continue after the read -----------------------------------------------------------------------------------------
async def test_never_a_vkill_and_the_continue_follows_the_read(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC, SPIN_PC + 4])
        await specs["n3ds_hang_check"](None, 5, "probe")
        await anyio.sleep(0.1)  # the stub logs the c when it has read it
        stub = rig.g.stub
        assert not stub.sent("vKill") and not stub.sent("k") and not stub.sent("D")
        tail = after_interrupt(stub)
        assert tail[0] == "interrupt" and tail[-1] == "continue" and "m" in tail
        assert tail.index("continue") > max(i for i, n in enumerate(tail) if n == "m")  # no read after the c
        assert stub.sent("Hg") and stub.sent("g")  # the second thread was read through Hg and g


# ---- refused --------------------------------------------------------------------------------------------------------------------
async def test_not_caught_is_refused(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs = {s.name: s.fn for s in build_gdb_tools(rig.g.rig.console, rig.g.client, hang=HangDeps())}
        with pytest.raises(Refused) as why:
            await specs["n3ds_hang_check"](None)
        assert why.value.reason is Reason.HANG_NOT_CAUGHT
        assert why.value.text.endswith("n3ds_catch_attach.") or "catch" in why.value.text


async def test_already_stopped_is_refused_catch_stopped(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        await rig.g.stub.push_fault()
        await anyio.sleep(0.2)
        assert session.state == "stopped"
        before = list(rig.g.stub.events)
        with pytest.raises(Refused) as why:
            await specs["n3ds_hang_check"](None, 5, "probe")
        assert why.value.reason is Reason.CATCH_STOPPED and "n3ds_catch_log" in why.value.text
        assert rig.g.stub.events == before


async def test_bad_arguments_are_refused(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    async with catch_client(tmp_path) as rig:
        specs, _ = await caught(rig, probe=probe)
        for args in ((1, "auto"), (121, "auto"), (10, "nope"), (True, "auto")):
            with pytest.raises(Refused) as why:
                await specs["n3ds_hang_check"](None, *args)
            assert why.value.reason is Reason.BAD_ARGUMENT


async def test_an_unwired_stream_is_refused(isolated_env, tmp_path) -> None:
    probe = ProbeRig()
    async with catch_client(tmp_path) as rig:
        specs, _ = await caught(rig, probe=probe)
        with pytest.raises(Refused) as why:
            await specs["n3ds_hang_check"](None, 5, "stream")
        assert why.value.reason is Reason.BAD_ARGUMENT and "stream" in why.value.text


# ---- the screenshot route (K8's perceptual compare) ----------------------------------------------------------------------------------
def picture(*, noise: int = 0, bar: bool = False) -> bytes:
    rgb = bytearray([90] * (400 * 240 * 3))
    if noise:  # one block a few levels brighter: under K8's BLOCK_LEVELS, so the compare sees no change
        for y in range(4):
            for x in range(4):
                rgb[(y * 400 + x) * 3] += noise
    if bar:  # a moving bar: a tenth of the picture changes
        for y in range(24):
            for x in range(400):
                rgb[(y * 400 + x) * 3 : (y * 400 + x) * 3 + 3] = b"\xf0\xf0\xf0"
    return encode_png(Pixels(400, 240, bytes(rgb)))


def shots_deps(*pictures: bytes, sleeps: list[float] | None = None) -> HangDeps:
    queue = list(pictures)

    async def shot(session: Any) -> bytes:
        return queue.pop(0)

    async def sleep(seconds: float) -> None:
        if sleeps is not None:
            sleeps.append(seconds)

    return HangDeps(shot=shot, sleep=sleep)


async def test_shots_that_differ_are_a_changing_screen(isolated_env, tmp_path) -> None:
    async with catch_client(tmp_path) as rig:
        specs, _ = await caught(rig, deps=shots_deps(picture(), picture(bar=True)))
        result = await specs["n3ds_hang_check"](None, 3, "shots")
        assert result.data["hung"] is False and result.text.startswith("alive: screen changing")


async def test_shots_equal_up_to_noise_are_hung(isolated_env, tmp_path) -> None:
    """The perceptual compare: a few levels of noise in one block is not a change (an exact byte compare would call it alive)."""
    waited: list[float] = []
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, deps=shots_deps(picture(), picture(noise=3), sleeps=waited))
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        result = await specs["n3ds_hang_check"](None, 3, "shots")
        assert result.data["hung"] is True and result.text.startswith("hung (shots): the screen did not change for 3 s")
        assert waited == [3]


async def test_auto_falls_back_to_shots_when_the_app_has_no_probe(isolated_env, tmp_path) -> None:
    async def no_probe(session: Any, name: str) -> dict[str, Any]:
        raise SourceUnavailable("manifest has no probe field")

    deps = shots_deps(picture(), picture(bar=True))
    deps = HangDeps(counters=no_probe, shot=deps.shot, sleep=deps.sleep)
    async with catch_client(tmp_path) as rig:
        specs, _ = await caught(rig, deps=deps)
        result = await specs["n3ds_hang_check"](None, 2, "auto")
        assert result.data["source"] == "shots" and "probe: manifest has no probe field" in result.text


async def test_a_failed_source_is_failed(isolated_env, tmp_path) -> None:
    async def broken(session: Any) -> bytes:
        raise SourceFailed(Reason.GDB_UNAVAILABLE, "the screenshot failed")

    async with catch_client(tmp_path) as rig:
        specs, _ = await caught(rig, deps=HangDeps(shot=broken))
        result = await specs["n3ds_hang_check"](None, 2, "shots")
        assert result.is_error and result.reason is Reason.GDB_UNAVAILABLE
