"""``n3ds_hang_check`` (KIT-PLAN K3): a spin and a two-thread deadlock found, a slow but moving frame alive, the helper's GPU-hang marker,
never a ``vKill``, the continue sent after the read, the two refusals, and the screenshot route with K8's perceptual compare."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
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
from threeds_mcp.server.results import Reason, Refused, ResultClass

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


async def caught(rig, *, probe: ProbeRig | None = None, deps: HangDeps | None = None, frames: bool = True, hush_check=None):
    """The hang check's spec on a launched catch run; the symbolize hook is the fake's two-symbol table."""
    import dataclasses

    client = rig.g.client
    arming = LaunchArming(client, None)
    if deps is None and probe is not None:

        async def counters(session: Any, name: str) -> dict[str, Any]:
            return await probe.service.counters("testapp", probe.effect())

        deps = HangDeps(counters=counters, sleep=probe.world.sleep)
    specs = {s.name: s.fn for s in build_gdb_tools(rig.g.rig.console, client, arming=arming, hang=deps, hush_check=hush_check)}
    hook = frame_hook(describe, is_code=code) if frames else None
    old = client._catch_deps
    client.configure_catch(dataclasses.replace(old, mark_owed=arming.mark_owed, armed_bits=arming.bits, symbolize=(lambda name: hook) if hook else None))
    await specs["n3ds_launch"](None, "0MCPTEST", True)
    rig.g.stub.memory[STACK_BASE] = bytes(range(256)) * 64
    return specs, client.catch_session


def record_sends(session) -> list[str]:
    """Every packet the session writes from now on (the stub's serial handler cannot log a ``c`` that waits behind a stalled ``m``)."""
    sent: list[str] = []
    real = session._send

    async def send(packet, *args, **kw):
        sent.append(packet)
        return await real(packet, *args, **kw)

    session._send = send
    return sent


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


async def test_a_relaunch_in_the_same_run_folder_keeps_the_first_hangs_report(isolated_env, tmp_path) -> None:
    """Two catch sessions, one run folder: the reply names the file that holds this hang, and the first one's report is still there."""
    named = []
    for pc in (SPIN_PC, SPIN_PC + 8):
        probe = ProbeRig()
        probe.app.frozen_at = probe.world.t - 1.0
        async with catch_client(tmp_path) as rig:
            specs, session = await caught(rig, probe=probe)
            rig.g.stub.set_threads(session.pid, [pc])
            named.append((await specs["n3ds_hang_check"](None, 5, "probe")).data["file"])
    pcs = [json.loads((tmp_path / "run" / "catch" / name).read_text())["threads"][0]["registers"]["pc"] for name in named]
    assert named == ["hang-1.json", "hang-2.json"] and pcs == [SPIN_PC, SPIN_PC + 8]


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
        assert [n for n, _ in rig.g.stub.events if n == "interrupt"] == [n for n, _ in before if n == "interrupt"]  # no interrupt, no read from the check itself (N7: the real probe's own counters listing is the session's, R1.4 (e))
        assert not (tmp_path / "run" / "catch").exists() or not list((tmp_path / "run" / "catch").glob("hang-*"))


async def test_the_gpu_hang_marker_is_found(isolated_env, tmp_path) -> None:
    """S3: a GPU hang whose last frame is the newest one is stuck now: hung, even while the counter moved."""
    probe = ProbeRig()
    probe.app.gpu_hang = (0, 0)  # ABI 1.1, K9a's GPU group, nothing hung yet
    probe.world.at(probe.world.t + 3.0, lambda: setattr(probe.app, "gpu_hang", (1, 10**9)))  # marked at the newest frame while we watch
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        result = await specs["n3ds_hang_check"](None, 10, "probe")
        assert result.data["hung"] is True
        assert "GPU hang marker: 1 hang(s), the last at frame 1000000000" in result.text
        assert "frame counter moved" in result.text


async def test_a_recovered_gpu_stall_is_alive_with_a_note(isolated_env, tmp_path) -> None:
    """S3: the count rose but frames came after it: a stall, not a hang. No interrupt; the stall is said and counted."""
    probe = ProbeRig()
    probe.app.gpu_hang = (0, 0)
    probe.world.at(probe.world.t + 3.0, lambda: setattr(probe.app, "gpu_hang", (1, 77)))
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        result = await specs["n3ds_hang_check"](None, 10, "probe")
        assert result.data["hung"] is False and result.data["gpu_stalls"] == 1
        assert "GPU stalled 1 time(s) over 500 ms, the last at frame 77" in result.text
        assert "interrupt" not in [n for n, _ in rig.g.stub.events]


async def test_an_old_gpu_count_with_a_frozen_counter_says_since_boot(isolated_env, tmp_path) -> None:
    """N3: a count that did not rise during the watch is not reported as a hang that happened now."""
    probe = ProbeRig()
    probe.app.gpu_hang = (2, 5)
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        assert result.data["hung"] is True and "(set earlier, since boot): 2 hang(s)" in result.text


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
def picture(*, noise: int = 0, bar: bool = False, blocks: int = 0) -> bytes:
    rgb = bytearray([90] * (400 * 240 * 3))
    for index in range(blocks):  # the first ``blocks`` 4x4 blocks (100 to a row, 6000 in all) turn bright
        for y in range(4):
            for x in range(4):
                at = ((index // 100 * 4 + y) * 400 + index % 100 * 4 + x) * 3
                rgb[at : at + 3] = b"\xf0\xf0\xf0"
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


async def test_the_shot_threshold_is_k8s_calibrated_noise_times_three(isolated_env, tmp_path) -> None:
    """S2: 2 % of the blocks moved is the same picture at K8's default (3 %), a change at a measured noise of 0.005 (1.5 %)."""
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, deps=shots_deps(picture(), picture(blocks=120)))
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        result = await specs["n3ds_hang_check"](None, 3, "shots")
        assert result.data["hung"] is True and "noise not calibrated" in result.text  # the default, said as K8 says it
    base = shots_deps(picture(), picture(blocks=120))
    async with catch_client(tmp_path) as rig:
        specs, _ = await caught(rig, deps=HangDeps(shot=base.shot, sleep=base.sleep, noise=lambda: 0.005))
        result = await specs["n3ds_hang_check"](None, 3, "shots")
        assert result.data["hung"] is False and "noise not calibrated" not in result.text


# ---- review fixes (Opus as-built review) --------------------------------------------------------------------------------------------
async def test_a_deadline_mid_snapshot_still_sends_the_continue(isolated_env, tmp_path) -> None:
    """B1: the gate's deadline cancelling the tool in the middle of the reads must not leave the app halted on our interrupt."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        rig.g.stub.stall_m_times = 1  # the first read never answers
        sent = record_sends(session)
        with anyio.move_on_after(0.3) as scope:
            await specs["n3ds_hang_check"](None, 5, "probe")
        assert scope.cancelled_caught
        assert "c" in sent  # the c went out although the call was cancelled
        assert session._interrupt_held is False


async def test_a_continue_that_cannot_be_sent_loses_the_session(isolated_env, tmp_path) -> None:
    """B1: no ``c`` means the app may stay halted: the session is lost and the tool answers UNKNOWN (the gate latches)."""
    from threeds_mcp.gdb.rsp import RspError
    from threeds_mcp.server.results import Unknown

    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])

        async def broken() -> None:
            raise RspError("socket closed")

        session.continue_ = broken  # type: ignore[method-assign]
        with pytest.raises(Unknown) as why:
            await specs["n3ds_hang_check"](None, 5, "probe")
        assert why.value.reason is Reason.CATCH_LOST and session.ended is not None and session.ended.why.startswith("lost")


async def test_too_little_budget_left_sends_no_interrupt(isolated_env, tmp_path) -> None:
    """B1: the interrupt is sent only when the reads and the continue fit in what is left of the call's deadline."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        result = await specs["n3ds_hang_check"](SimpleNamespace(time_left_s=lambda: 5.0), 5, "probe")
        assert result.is_error and result.reason is Reason.DEADLINE and "not interrupted" in result.text
        assert "interrupt" not in [n for n, _ in rig.g.stub.events]


async def test_a_read_and_a_continue_that_share_the_shield(isolated_env, tmp_path) -> None:
    """B1 (read and osdata): the same shielded continue; a cancelled interrupted read still resumes the app."""
    async with catch_client(tmp_path) as rig:
        _specs, session = await caught(rig, probe=ProbeRig())
        rig.g.stub.stall_m_times = 1
        sent = record_sends(session)
        with anyio.move_on_after(0.3):
            await session.read(STACK_BASE, 16)
        assert "c" in sent


async def test_an_interrupted_read_whose_continue_fails_is_unknown(isolated_env, tmp_path) -> None:
    """B1 (read): the helper itself ends UNKNOWN when the ``c`` cannot be sent, whoever called it."""
    from threeds_mcp.gdb.rsp import RspError
    from threeds_mcp.server.results import Unknown

    async with catch_client(tmp_path) as rig:
        _specs, session = await caught(rig, probe=ProbeRig())

        async def broken() -> None:
            raise RspError("socket closed")

        session.continue_ = broken  # type: ignore[method-assign]
        with pytest.raises(Unknown) as why:
            await session.read(STACK_BASE, 16)
        assert why.value.reason is Reason.CATCH_LOST and session.ended is not None


async def test_a_session_lost_mid_snapshot_is_unknown_not_hung(isolated_env, tmp_path) -> None:
    """B2: a read that times out loses the session; the tool must not answer OK "hung" with the thread's error inside."""
    from threeds_mcp.server.results import Unknown

    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        rig.g.stub.stall_m = True
        with pytest.raises(Unknown) as why:
            await specs["n3ds_hang_check"](None, 5, "probe")
        assert why.value.reason is Reason.CATCH_LOST
        assert not (tmp_path / "run" / "catch").exists() or not list((tmp_path / "run" / "catch").glob("hang-*"))


async def test_a_hush_window_refuses_both_sources_before_any_interrupt(isolated_env, tmp_path) -> None:
    """S1: no halt in a hush window (PLAN P3). Auto and shots are refused alike, and the stub never sees the interrupt."""

    def hush(manifest: Any) -> None:
        raise Refused(Reason.PROBE_HUSHED, "a hush window is open")

    for source in ("auto", "shots"):
        async with catch_client(tmp_path) as rig:
            specs, _ = await caught(rig, deps=shots_deps(picture(), picture()), hush_check=hush)
            rig.g.client.resolve_target = lambda app: SimpleNamespace(probe=True)  # type: ignore[method-assign]
            with pytest.raises(Refused) as why:
                await specs["n3ds_hang_check"](None, 3, source)
            assert why.value.reason is Reason.PROBE_HUSHED
            assert "interrupt" not in [n for n, _ in rig.g.stub.events]


async def test_a_hush_window_opening_during_the_watch_stops_the_interrupt(isolated_env, tmp_path) -> None:
    """S1: checked again right before the interrupt, for a window that opened while the check watched."""
    calls: list[int] = []

    def hush(manifest: Any) -> None:
        calls.append(1)
        if len(calls) > 1:
            raise Refused(Reason.PROBE_HUSHED, "a hush window opened")

    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, deps=shots_deps(picture(), picture()), hush_check=hush)
        rig.g.client.resolve_target = lambda app: SimpleNamespace(probe=True)  # type: ignore[method-assign]
        with pytest.raises(Refused) as why:
            await specs["n3ds_hang_check"](None, 3, "shots")
        assert why.value.reason is Reason.PROBE_HUSHED and "interrupt" not in [n for n, _ in rig.g.stub.events]


async def test_the_probe_hush_refusal_is_not_a_fall_through_to_shots(isolated_env, tmp_path) -> None:
    """S1 in the wiring: the probe's hush refusal reaches the tool as itself; another refusal still means "no probe here"."""
    from threeds_mcp.server.wiring import _hang_deps

    class Service:
        def __init__(self, reason: Reason) -> None:
            self.reason = reason

        def precheck(self, tool: str, name: str) -> None:
            raise Refused(self.reason, "x")

    with pytest.raises(Refused) as why:
        await _hang_deps(Service(Reason.PROBE_HUSHED), None).counters(SimpleNamespace(), "a")  # type: ignore[arg-type]
    assert why.value.reason is Reason.PROBE_HUSHED
    with pytest.raises(SourceUnavailable):
        await _hang_deps(Service(Reason.PROBE_ABSENT), None).counters(SimpleNamespace(), "a")  # type: ignore[arg-type]


async def test_the_shot_deadline_is_wired_from_the_screen_budget() -> None:
    """N-2: ``_hang_deps`` hands the hang check the screen tool's own shot deadline."""
    from threeds_mcp.server.wiring import _hang_deps

    class Screens:
        def shot_budget(self) -> SimpleNamespace:
            return SimpleNamespace(deadline_s=25.5)

    assert _hang_deps(None, Screens()).shot_deadline_s() == 25.5  # type: ignore[arg-type]


async def test_a_failed_screenshot_keeps_the_screen_tools_reason() -> None:
    """N2: a screenshot that missed is PLAY_FAILED as n3ds_screen says it, not a debugger fault."""
    from threeds_mcp.server.facade import ShotResult
    from threeds_mcp.server.wiring import _hang_deps

    class Screens:
        async def shot(self, session: Any, which: str) -> ShotResult:
            return ShotResult("missed", note="no bot")

    with pytest.raises(SourceFailed) as why:
        await _hang_deps(None, Screens(), link_target=lambda: None).shot(SimpleNamespace())  # type: ignore[arg-type]
    assert why.value.reason is Reason.PLAY_FAILED


async def test_a_thread_whose_stack_failed_is_named_and_the_continue_still_follows(isolated_env, tmp_path) -> None:
    """N1: the report says a pc came without its stack. The snapshot goes on to the other thread and still sends the c."""
    from threeds_mcp.gdb.rsp import RspError

    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        ids = rig.g.stub.set_threads(session.pid, [SPIN_PC, SPIN_PC + 4])
        real, first = session.read_stack, []

        async def flaky(*args: Any, **kw: Any) -> bytes:
            if not first:
                first.append(1)
                raise RspError("short read")
            return await real(*args, **kw)

        session.read_stack = flaky  # type: ignore[method-assign]
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        await anyio.sleep(0.1)
        assert result.data["hung"] is True and "(stack not read: RspError)" in result.text
        assert f"thread {ids[1]}: pc {SPIN_PC + 4:#x}" in result.text and "stack not read" not in result.text.split(f"thread {ids[1]}")[1]
        assert after_interrupt(rig.g.stub)[-1] == "continue"


async def test_a_fault_mid_snapshot_ends_the_read_and_is_not_resumed(isolated_env, tmp_path) -> None:
    """N8: a stop that came in mid-snapshot is the news: the loop stops, REFUSED catch_stopped, no ``c``."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC, SPIN_PC + 4])
        calls: list[int] = []

        async def faulting(*args: Any, **kw: Any) -> bytes:
            calls.append(1)
            session.state, session.kind = "stopped", "fault"
            raise Refused(Reason.CATCH_STOPPED, "stopped")

        session.read_stack = faulting  # type: ignore[method-assign]
        result = await specs["n3ds_hang_check"](None, 5, "probe")  # H2-3: the \x03 and the reads went out, so FAILED, never REFUSED
        await anyio.sleep(0.1)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.CATCH_STOPPED and len(calls) == 1
        assert after_interrupt(rig.g.stub)[-1] != "continue"


async def test_symbols_still_loading_are_said(isolated_env, tmp_path) -> None:
    """N6: a hook that answers nothing (ELF still loading) gets the same "no symbols" line as a session without one."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        session._symbolize = lambda stop, threads: []
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        assert "no symbols for this app" in result.text


async def test_a_process_that_ended_during_the_watch_says_ended(isolated_env, tmp_path) -> None:
    """N4: the refusal after the watch says "ended", not "stopped", when the session ended."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        real = probe.service.counters

        async def counters_then_exit(name: str, effect: Any) -> dict[str, Any]:
            got = await real(name, effect)
            session.ended = SimpleNamespace(why="exited", result="ok", latched=False)  # type: ignore[assignment]
            return got

        probe.service.counters = counters_then_exit  # type: ignore[method-assign]
        result = await specs["n3ds_hang_check"](None, 5, "probe")  # H2-3: the watch sent its reads, so FAILED, never REFUSED
        assert result.cls is ResultClass.FAILED and result.reason is Reason.CATCH_STOPPED
        assert "ended while the check ran (exited)" in result.text


async def test_a_process_that_ended_mid_snapshot_is_failed_not_refused(isolated_env, tmp_path) -> None:
    """H2-3: the \x03 went out, then the process ended (not lost): FAILED catch_stopped, never REFUSED."""
    probe = ProbeRig()
    probe.app.frozen_at = probe.world.t - 1.0
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)

        async def ends_mid_snapshot() -> None:
            session.ended = SimpleNamespace(why="exited", result="ok", latched=False)  # type: ignore[assignment]
            return None

        session.snapshot_interrupted = ends_mid_snapshot  # type: ignore[method-assign]
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        assert result.cls is ResultClass.FAILED and result.reason is Reason.CATCH_STOPPED
        assert "ended while the threads were read (exited)" in result.text


@pytest.mark.parametrize(
    "mask,sleep,hung",
    [(0x100, True, False), (0x100, False, True), (0x200, False, True), (0, True, True)],
    ids=["lid-asleep", "lid-closed-only", "headset-only", "no-lid-bit"],
)
async def test_a_still_counter_is_asleep_only_with_the_lid_bit_and_sleep_asked(isolated_env, tmp_path, mask, sleep, hung) -> None:
    """ABI 1.5: the override's own sleep is not a hang; a counter standing still without it still is."""
    probe = ProbeRig(minor=5)
    probe.app.frozen_at = probe.world.t - 1.0
    probe.app.ovr_seen, probe.app.ovr_mask, probe.app.lid_sleep = True, mask, sleep
    async with catch_client(tmp_path) as rig:
        specs, session = await caught(rig, probe=probe)
        rig.g.stub.set_threads(session.pid, [SPIN_PC])
        result = await specs["n3ds_hang_check"](None, 5, "probe")
        assert result.data["hung"] is hung
        assert ("asleep by override" in result.text) is not hung
        assert ("interrupt" in [n for n, _ in rig.g.stub.events]) is hung
