"""Adversarial pre-review of lane G: every test here FAILS on lane-g's tip and names a finding G1..G21
(docs/phase1/reviews/G-PREREVIEW.md). Nothing here fixes code; when a finding is fixed its test goes green."""

from __future__ import annotations

import anyio
import pytest

from tests.fakes.gdb import FakeRspStub, StubProcess, gdb_calibration, gdb_rig
from tests.test_gdb_tools import harness
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.bootinfo import parse_last_block
from threeds_mcp.gdb.client import BuildMismatch
from threeds_mcp.gdb.rsp import RspError, RspStream, RspTimeout, frame, parse_processes
from threeds_mcp.server.facade import RunInfo
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

FLAGS_ALL = ("gdb_attach", "gdb_kill", "gdb_launch_vrun")
RUNNING = ("gdb_attach", "gdb_read_running")


def intercept(stub: FakeRspStub, handler) -> None:
    """Route the stub's answers through ``handler(payload, original, stream, held) -> (reply, held)``."""
    original = stub._answer

    async def answer(stream, payload, held):
        return await handler(payload, original, stream, held)

    stub._answer = answer  # type: ignore[method-assign]


class Scripted:
    """A byte stream the test feeds by hand (``feed``); ``auto`` answers every sent packet with ack + reply."""

    def __init__(self, auto=None) -> None:
        self._tx, self._rx = anyio.create_memory_object_stream[bytes](500)
        self.sent: list[bytes] = []
        self._auto = auto

    def feed(self, data: bytes) -> None:
        self._tx.send_nowait(data)

    async def receive(self, _max: int = 65536) -> bytes:
        return await self._rx.receive()

    async def send(self, data: bytes) -> None:
        self.sent.append(data)
        if self._auto is not None and data.startswith(b"$"):
            self.feed(b"+" + frame(self._auto(data)))

    async def aclose(self) -> None:
        self._tx.close()


# ---- G1 -------------------------------------------------------------------------------------------------------
async def test_g1_cancel_during_the_vattach_reply_does_not_leave_the_target_halted(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0)) as g:

        async def slow_attach(payload, original, stream, held):
            result = await original(stream, payload, held)
            if payload.startswith(b"vAttach"):
                await anyio.sleep(3)  # Luma has halted the process; the reply is late
            return result

        intercept(g.stub, slow_attach)
        with anyio.move_on_after(0.3):
            await g.client.read("0MCPTEST", "g_frame", 8)
        await anyio.sleep(0.2)
        assert g.stub.attached is None, "cancelled while `halted` was still False: the socket stayed open, the process halted"


# ---- G2 -------------------------------------------------------------------------------------------------------
async def test_g2_running_mode_does_not_skip_the_build_check_after_a_mismatch(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=RUNNING)) as g:
        g.stub.memory[0x110000] = b"OTHERBUILD\0"
        with pytest.raises(BuildMismatch):  # G18: FAILED build_mismatch, not REFUSED (packets were sent)
            await g.client.read("0MCPTEST", "g_frame", 8)  # mismatch, but the process was continued and kept attached
        with pytest.raises((BuildMismatch, Unknown)):
            await g.client.read("0MCPTEST", "g_frame", 8)  # must NOT return data of an unverified build


# ---- G3, G4, G5 -----------------------------------------------------------------------------------------------
async def _detach_fails(payload, original, stream, held):
    if payload.startswith(b"D"):
        return b"E01", held  # the stub did not detach
    return await original(stream, payload, held)


async def test_g3_a_failed_detach_is_not_a_successful_read(isolated_env):
    async with gdb_rig(state_dir()) as g:
        intercept(g.stub, _detach_fails)
        try:
            await g.client.read("0MCPTEST", "g_frame", 8)
        except Exception:  # noqa: BLE001, S110 - any error is fine; the point is the socket
            pass
        await anyio.sleep(0.1)
        assert g.stub.attached is None, "D answered E01 and the read still returned OK, process left halted"


async def test_g4_launch_with_a_failed_detach_does_not_leave_the_app_halted_at_entry(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]
        intercept(g.stub, _detach_fails)
        try:
            await g.client.launch()
        except Exception:  # noqa: BLE001, S110
            pass
        await anyio.sleep(0.1)
        assert g.stub.attached is None


async def test_g5_launch_is_not_ok_when_the_app_never_appears(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]

        async def vrun_without_process(payload, original, stream, held):
            if payload.startswith(b"vRun"):
                return b"T05thread:p63.63;", held  # claims a launch; no process ever shows up
            return await original(stream, payload, held)

        intercept(g.stub, vrun_without_process)
        text = await harness(g).text("n3ds_launch")
        assert not text.startswith("OK"), f"launch reported OK without proof: {text[:80]}"


# ---- G6 -------------------------------------------------------------------------------------------------------
async def test_g6_unwritable_run_folder_cannot_leave_a_crashed_target_halted_or_leak_oserror(isolated_env, tmp_path):
    async with gdb_rig(state_dir()) as g:
        blocker = tmp_path / "not-a-folder"
        blocker.write_text("x")
        g.rig.run._current = RunInfo(str(blocker), "t", "2027-01-15T08:00:00Z")
        g.stub.crash_reply = b"S0b"
        with pytest.raises(Unknown):  # a raw FileExistsError/OSError escapes today, before the socket is dropped
            await g.client.read("0MCPTEST", "g_frame", 8)
        await anyio.sleep(0.1)
        assert g.stub.attached is None


# ---- G7 -------------------------------------------------------------------------------------------------------
async def test_g7_a_kill_that_did_not_kill_does_not_leave_the_target_attached(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)

        async def k_unsupported(payload, original, stream, held):
            if payload.startswith(b"vKill"):
                return b"", held  # "unsupported": the client accepts b"" as success
            return await original(stream, payload, held)

        intercept(g.stub, k_unsupported)
        try:
            gone = await g.client.kill("0MCPTEST")
        except Exception:  # noqa: BLE001
            gone = False
        await anyio.sleep(0.1)
        assert gone is False
        assert g.stub.attached is None, "kill returned FAILED but the connection still holds the halted process"


# ---- G8 -------------------------------------------------------------------------------------------------------
async def test_g8_cancel_during_kill_does_not_leave_the_target_halted(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)

        async def slow_k(payload, original, stream, held):
            if payload.startswith(b"vKill"):
                await anyio.sleep(3)
            return await original(stream, payload, held)

        intercept(g.stub, slow_k)
        with anyio.move_on_after(0.3):
            await g.client.kill("0MCPTEST")
        await anyio.sleep(0.2)
        assert g.stub.attached is None


async def test_g8b_cancel_during_launch_does_not_leave_the_app_halted_at_entry(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]

        async def slow_d(payload, original, stream, held):
            if payload.startswith(b"D"):
                await anyio.sleep(3)
            return await original(stream, payload, held)

        intercept(g.stub, slow_d)
        with anyio.move_on_after(0.3):
            await g.client.launch()
        await anyio.sleep(0.2)
        assert g.stub.attached is None


# ---- G9 -------------------------------------------------------------------------------------------------------
async def test_g9_kill_rechecks_what_it_attached_to_before_sending_k(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)

        async def pid_reused(payload, original, stream, held):
            if payload.startswith(b"vAttach"):  # between `processes` and `vAttach` the pid now belongs to `menu`
                for p in g.stub.processes:
                    if p.pid == 42:
                        p.name = "menu"
            return await original(stream, payload, held)

        intercept(g.stub, pid_reused)
        try:
            await g.client.kill("0MCPTEST")
        except Exception:  # noqa: BLE001, S110
            pass
        assert g.stub.sent("vKill") == [] and g.stub.sent("k") == [], "k was sent to a process that is no longer 0MCPTEST"


# ---- G10 ------------------------------------------------------------------------------------------------------
async def test_g10_a_stop_reply_split_across_reads_is_not_lost_by_poll_packet():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    payload = b"T05thread:p1.2;"
    packet = frame(payload)
    stream.feed(packet[:6])
    assert await rsp.poll_packet(0.05) is None  # not complete yet
    stream.feed(packet[6:])
    assert await rsp.poll_packet(0.5) == payload, "the first poll ate the '$'; the crash packet is gone"


# ---- G11 ------------------------------------------------------------------------------------------------------
async def test_g11_non_hex_checksum_is_an_rsp_error_not_a_raw_valueerror():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(b"+$OK#zz")
    with pytest.raises(RspError):
        await rsp.transact("x", 1.0)


# ---- G12 ------------------------------------------------------------------------------------------------------
async def test_g12_osdata_with_endless_empty_chunks_is_bounded():
    stream = Scripted(auto=lambda _packet: b"m")  # 'more' with no data, forever
    rsp = RspStream(stream)  # type: ignore[arg-type]
    with anyio.fail_after(2):
        with pytest.raises(RspError):
            await rsp.osdata("processes", 1.0)


# ---- G13 ------------------------------------------------------------------------------------------------------
async def test_g13_a_packet_without_a_terminator_is_cut_off_at_a_size_bound():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(b"+$")
    for _ in range(40):
        stream.feed(b"A" * 65536)  # 2.6 MB and no '#'
    with pytest.raises(RspError) as caught:
        await rsp.transact("x", 1.0)
    assert not isinstance(caught.value, RspTimeout), "no size bound: it buffered everything and waited for the timeout"
    assert len(rsp._buffer) < 200_000


# ---- G14 ------------------------------------------------------------------------------------------------------
def test_g14_a_process_item_without_a_pid_is_an_error_not_pid_zero():
    xml = '<osdata type="processes"><item><column name="command">0MCPTEST</column></item></osdata>'
    with pytest.raises(RspError):
        parse_processes(xml)


# ---- G15 ------------------------------------------------------------------------------------------------------
async def test_g15_two_processes_with_the_target_name_are_ambiguous(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.processes.append(StubProcess(43, "0MCPTEST"))
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.sent("vAttach") == []


# ---- G16 ------------------------------------------------------------------------------------------------------
async def test_g16_preflight_counts_the_attach_build_read_and_detach_round_trips(isolated_env):
    # one 8-byte read halts for vAttach + build-id m + data m + D = 4 round trips = 2.4 s > the 2.0 s budget
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0, rtt_s=0.6, rsp_s=1.0)) as g:
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 8)
        assert g.stub.sent("vAttach") == []


# ---- G17 ------------------------------------------------------------------------------------------------------
async def test_g17_transport_failure_while_halted_is_rechecked_or_unknown_not_plain_failed(isolated_env):
    async with gdb_rig(state_dir()) as g:

        async def hang_up(payload, original, stream, held):
            if payload.startswith(b"m1"):
                await stream.aclose()
                return None, held
            return await original(stream, payload, held)

        intercept(g.stub, hang_up)
        with pytest.raises(Exception) as caught:  # noqa: PT011
            await g.client.read("0MCPTEST", "g_frame", 8)
        assert isinstance(caught.value, Unknown) or g.stub.connections == 2, (
            "a broken socket mid-halt became FAILED (state known) with no osdata re-check that the process runs"
        )


# ---- G18 ------------------------------------------------------------------------------------------------------
async def test_g18_a_build_mismatch_after_a_halt_is_not_classed_refused_nothing_sent(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.memory[0x110000] = b"OTHERBUILD\0"
        with pytest.raises(Exception) as caught:  # noqa: PT011
            await g.client.read("0MCPTEST", "g_frame", 8)
        assert g.stub.count("attach") == 1  # a packet WAS sent and the process WAS halted
        assert not isinstance(caught.value, Refused), "REFUSED means nothing was sent (PLAN 3.1)"


# ---- G19 ------------------------------------------------------------------------------------------------------
async def test_g19_kill_attaches_so_it_needs_gdb_attach_too(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=("gdb_kill", "gdb_launch_vrun"))) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]
        await g.client.launch()
        with pytest.raises(Refused):
            await g.client.kill("0MCPTEST")  # PLAN 2.2: gdb_attach off = no attach at all
        assert g.stub.sent("vAttach") == []


# ---- G20 ------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("address", [0x0, 0xFFFF0000])
async def test_g20_addresses_outside_any_user_mapping_are_refused_before_attaching(isolated_env, address):
    async with gdb_rig(state_dir()) as g:
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", address, 4)
        assert g.stub.sent("vAttach") == []


# ---- G21 ------------------------------------------------------------------------------------------------------
def test_g21_a_torn_last_boot_line_is_not_trusted():
    block = parse_last_block("build_id=B\ng_build_id_addr=0x110000\ng_frame_addr=0x100000\ng_ms_addr=0x10")
    assert "g_ms" not in block.addresses  # truncated mid-write: 0x10 is a prefix of the real address
    assert block.addresses.get("g_frame") == 0x100000

