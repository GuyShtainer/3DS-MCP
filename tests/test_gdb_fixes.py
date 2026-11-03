"""Lane G fix round: the decisions behind G1..G21 that the pre-review tests do not pin down by themselves.

The step-by-step injection test is the core: a failure at each of attach -> build check -> read -> detach must end
with the target confirmed detached/resumed, or ``Unknown`` (+ latch); never a halted target.
"""

from __future__ import annotations

from dataclasses import replace

import anyio
import pytest

from tests.fakes.files import BOOT_PATH
from tests.fakes.gdb import FakeRspStub, StubProcess, gdb_calibration, gdb_rig
from tests.fakes.manifests import TESTAPP
from tests.test_gdb_prereview import Scripted, intercept
from tests.test_gdb_tools import harness
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.bootinfo import parse_last_block
from threeds_mcp.gdb.client import BuildMismatch, GdbClient, GdbError, HaltExpired
from threeds_mcp.gdb.rsp import (
    OSDATA_MAX_CHUNKS,
    RspError,
    RspStream,
    RspUnexpectedStop,
    frame,
    parse_processes,
)
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

FLAGS_ALL = ("gdb_attach", "gdb_kill", "gdb_launch_vrun")
RUNNING = ("gdb_attach", "gdb_read_running")
STEPS = {"attach": b"vAttach", "build": b"m110000", "read": b"m100000", "detach": b"D"}


# ---- G1/G6/G8/G17: a failure at every step of attach -> build check -> read -> detach ------------------------------
@pytest.mark.parametrize("kind", ["hangup", "error", "stall", "cancel"])
@pytest.mark.parametrize("step", list(STEPS))
async def test_a_failure_at_every_step_ends_resumed_or_unknown(isolated_env, step, kind):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=0.4)) as g:
        prefix = STEPS[step]

        async def inject(payload, original, stream, held):
            if not payload.startswith(prefix):
                return await original(stream, payload, held)
            if kind == "hangup":
                await stream.aclose()
                return None, held
            if kind == "error":
                return b"E01", held
            if kind == "stall":
                await anyio.sleep_forever()
            result = await original(stream, payload, held)
            await anyio.sleep(3)  # cancel: the reply is late, the client gives up
            return result

        intercept(g.stub, inject)
        caught: Exception | None = None
        with anyio.move_on_after(0.3 if kind == "cancel" else 5):
            try:
                await g.client.read("0MCPTEST", "g_frame", 8)
            except Exception as exc:  # noqa: BLE001 - classified below
                caught = exc
        await anyio.sleep(0.15)
        assert g.stub.attached is None, f"{kind} at {step}: the target was left halted"
        assert g.client._attached is None
        if kind == "cancel":
            assert caught is None
            assert g.client.unconfirmed_halt, "a cancel with no confirming reply must be flagged for the gate to latch"
        else:
            assert caught is not None
            confirmed = g.stub.count("detach") >= 1 or isinstance(caught, HaltExpired) or g.stub.count("attach") == 0
            assert isinstance(caught, Unknown) or confirmed, f"{kind} at {step}: neither Unknown nor a confirmed detach: {caught!r}"


# ---- G3/G4/G5 at tool level: the class and the latch -------------------------------------------------------------------
async def test_failed_detach_through_the_gate_is_unknown_and_latches(isolated_env):
    async with gdb_rig(state_dir()) as g:

        async def bad_d(payload, original, stream, held):
            return (b"E01", held) if payload.startswith(b"D") else await original(stream, payload, held)

        intercept(g.stub, bad_d)
        text = await harness(g).text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert "UNKNOWN" in text and g.rig.guard.latch_calls


async def test_launch_that_never_appears_is_unknown_and_latches(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL, rsp_s=0.4)) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]

        async def ghost(payload, original, stream, held):
            return (b"T05thread:p63.63;", held) if payload.startswith(b"vRun") else await original(stream, payload, held)

        intercept(g.stub, ghost)
        text = await harness(g).text("n3ds_launch")
        assert "UNKNOWN internal" in text and g.rig.guard.latch_calls
        assert g.stub.attached is None and g.stub.count("detach") == 1


async def test_build_mismatch_through_the_gate_is_failed_with_its_own_reason(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.memory[0x110000] = b"OTHERBUILD\0"
        text = await harness(g).text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert text.startswith("FAILED build_mismatch") and g.rig.guard.latch_calls == []
        assert g.stub.count("detach") == 1 and g.stub.attached is None


async def test_halt_budget_refusal_has_its_own_reason(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=0.5, rtt_s=0.3)) as g:
        text = await harness(g).text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert text.startswith("REFUSED halt_budget") and g.stub.sent("vAttach") == []


async def test_crash_is_unknown_target_crashed(isolated_env, tmp_path):
    async with gdb_rig(state_dir()) as g:
        g.stub.crash_reply = b"S0b"
        text = await harness(g).text("n3ds_read", target="0MCPTEST", symbol="g_frame", length=8)
        assert "UNKNOWN" in text and "target_crashed" in text and g.rig.guard.latch_calls


# ---- G2: running mode ------------------------------------------------------------------------------------------------------
async def test_running_mode_rechecks_the_build_on_every_read_and_drops_a_bad_attachment(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=RUNNING)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.client._attached is not None
        g.stub.memory[0x110000] = b"OTHERBUILD\0"  # the app was replaced behind our back
        with pytest.raises(BuildMismatch):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.client._attached is None and g.client._conn is None


async def test_mismatch_in_running_mode_never_continues_the_process(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=RUNNING)) as g:
        g.stub.memory[0x110000] = b"OTHERBUILD\0"
        with pytest.raises(BuildMismatch):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.count("continue") == 0 and g.stub.count("detach") == 1 and g.client._attached is None


# ---- G7/G9: kill -----------------------------------------------------------------------------------------------------------
async def test_kill_that_answers_empty_detaches_and_is_not_success(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)

        async def unsupported(payload, original, stream, held):
            return (b"", held) if payload.startswith(b"vKill") else await original(stream, payload, held)

        intercept(g.stub, unsupported)
        text = await harness(g).text("n3ds_kill", target="0MCPTEST")
        assert text.startswith("FAILED") and g.stub.count("detach") == 2 and g.stub.attached is None  # the read's, then kill's


async def test_kill_ok_but_process_still_listed_detaches_and_fails(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)

        async def liar(payload, original, stream, held):
            return (b"OK", held) if payload.startswith(b"vKill") else await original(stream, payload, held)

        intercept(g.stub, liar)
        assert await g.client.kill("0MCPTEST") is False
        assert g.stub.count("detach") == 2 and g.stub.attached is None


async def test_kill_detaches_when_the_pid_is_no_longer_the_target_and_sends_no_k(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)

        async def reused(payload, original, stream, held):
            if payload.startswith(b"vAttach"):
                for p in g.stub.processes:
                    if p.pid == 42:
                        p.name = "menu"
            return await original(stream, payload, held)

        intercept(g.stub, reused)
        with pytest.raises(GdbError):
            await g.client.kill("0MCPTEST")
        assert g.stub.sent("vKill") == [] and g.stub.sent("k") == [] and g.stub.count("detach") == 2 and g.stub.attached is None


async def test_kill_has_a_halt_budget(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL, halt_s=0.3)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)

        async def stall_k(payload, original, stream, held):
            if payload.startswith(b"vKill"):
                await anyio.sleep_forever()
            return await original(stream, payload, held)

        intercept(g.stub, stall_k)
        start = anyio.current_time()
        with pytest.raises((HaltExpired, Unknown)):
            await g.client.kill("0MCPTEST")
        assert anyio.current_time() - start < 1.5 and g.stub.attached is None


async def test_kill_of_an_ambiguous_name_is_refused_before_attaching(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        g.stub.processes.append(StubProcess(43, "0MCPTEST"))
        before = len(g.stub.sent("vAttach"))
        with pytest.raises(Refused):
            await g.client.kill("0MCPTEST")
        assert len(g.stub.sent("vAttach")) == before and g.stub.sent("vKill") == [] and g.stub.sent("k") == []


async def test_kill_and_launch_docstrings_record_the_flag_rules(isolated_env):
    from threeds_mcp.gdb import build_gdb_tools

    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        specs = {s.name: s for s in build_gdb_tools(g.rig.console, g.client)}
        assert "gdb_attach" in specs["n3ds_kill"].description and "gdb_kill" in specs["n3ds_kill"].description
        assert "gdb_launch_vrun" in specs["n3ds_launch"].description


# ---- G20: regions ---------------------------------------------------------------------------------------------------------
async def test_manifest_without_regions_refuses_every_read_before_attach(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.rig.manifests._by_name["testapp"] = replace(TESTAPP, regions=())
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.connections == 0


@pytest.mark.parametrize("address, length", [(0x11FFFE, 4), (0xFFFFFFFE, 4), (0x0FFFFF, 4), (0x120000, 1)])
async def test_reads_must_lie_inside_one_declared_region(isolated_env, address, length):
    async with gdb_rig(state_dir()) as g:
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", address, length)
        assert g.stub.sent("vAttach") == []


async def test_the_last_bytes_of_a_region_are_readable(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.memory[0x11FFFC] = b"abcd"
        assert await g.client.read("0MCPTEST", 0x11FFFC, 4) == b"abcd"


async def test_a_build_id_address_outside_the_regions_is_refused_before_attach(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.rig.files.files[BOOT_PATH] = b"build_id=TESTBUILD1\ng_frame_addr=0x100000\ng_build_id_addr=0xFFFF0000\n\n"
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.sent("vAttach") == []


# ---- G15/G16 ----------------------------------------------------------------------------------------------------------------
async def test_preflight_without_a_build_symbol_counts_one_round_trip_less(isolated_env):
    # 3 round trips x 0.5 s = 1.5 s fits a 1.6 s budget; with the build-id read it would be 4 x 0.5 s = 2.0 s
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=1.6, rtt_s=0.5)) as g:
        g.rig.manifests._by_name["testapp"] = replace(TESTAPP, build_id_symbol="")
        await g.client.read("0MCPTEST", "g_frame", 4)
        g.rig.manifests._by_name["testapp"] = TESTAPP
        with pytest.raises(Refused) as caught:
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert caught.value.reason is Reason.HALT_BUDGET


# ---- G21 --------------------------------------------------------------------------------------------------------------------
def test_a_torn_first_line_of_a_new_block_does_not_fall_back_to_the_stale_block():
    text = "build_id=OLD\ng_frame_addr=0x100000\n\nbuild_id=NE"
    block = parse_last_block(text)
    assert block.build_id == "" and block.addresses == {}


def test_complete_blocks_with_a_newline_are_unchanged():
    block = parse_last_block("build_id=B\ng_frame_addr=0x100000\n")
    assert block.build_id == "B" and block.addresses == {"g_frame": 0x100000}


async def test_boot_txt_without_a_complete_line_is_failed(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.rig.files.files[BOOT_PATH] = b"build_id=TESTBUI"
        with pytest.raises(GdbError):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.connections == 0


async def test_a_torn_last_boot_line_means_the_symbol_is_unknown(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.rig.files.files[BOOT_PATH] = b"build_id=TESTBUILD1\ng_build_id_addr=0x110000\ng_frame_addr=0x100000\ng_ms_addr=0x10"
        with pytest.raises(Refused):
            await g.client.read("0MCPTEST", "g_ms", 4)
        assert g.stub.sent("vAttach") == []


# ---- framing (G10..G14, the stop-before-ack observation) -------------------------------------------------------------
async def test_a_stop_packet_where_the_ack_belongs_is_surfaced_not_skipped():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(frame(b"T0b"))
    with pytest.raises(RspUnexpectedStop) as caught:
        await rsp.transact("m100000,4", 1.0)
    assert caught.value.reply == b"T0b"


async def test_a_reply_with_no_ack_is_taken_as_the_reply():
    # R4-M1: Luma's '+' is optional (a context can already be in NoAck mode from a closed connection, server.c:181-215)
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(frame(b"OK"))
    assert await rsp.transact("x", 1.0) == b"OK"


async def test_a_packet_where_only_an_ack_may_come_is_a_protocol_error():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(frame(b"OK"))
    with pytest.raises(RspError):
        await rsp.send_only("c", 1.0)


async def test_a_stop_reply_with_no_ack_to_a_request_that_wants_none_is_unexpected():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(frame(b"T0b"))
    with pytest.raises(RspUnexpectedStop):
        await rsp.transact("qSupported", 1.0)


async def test_bytes_after_a_packet_are_kept_for_the_next_one():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(b"+" + frame(b"first") + frame(b"T05"))
    assert await rsp.transact("x", 1.0) == b"first"
    assert await rsp.poll_packet(0.2) == b"T05"


async def test_an_overlong_packet_is_cut_off():
    stream = Scripted()
    rsp = RspStream(stream)  # type: ignore[arg-type]
    stream.feed(b"+$" + b"A" * 5000 + b"#00")
    with pytest.raises(RspError):
        await rsp.transact("x", 1.0)


async def test_osdata_is_bounded_in_bytes():
    chunk = b"m" + b"A" * 0x3E0
    stream = Scripted(auto=lambda _packet: chunk)
    rsp = RspStream(stream)  # type: ignore[arg-type]
    with anyio.fail_after(5), pytest.raises(RspError):
        await rsp.osdata("processes", 1.0)
    assert len(stream.sent) <= 2 * OSDATA_MAX_CHUNKS + 2  # one packet and one ack per chunk


@pytest.mark.parametrize("pid", ["1f", "0x2a", "", "-3", "4 2"])
def test_a_pid_that_is_not_decimal_is_an_error_never_a_guess(pid):
    xml = f'<osdata type="processes"><item><column name="pid">{pid}</column><column name="command">x</column></item></osdata>'
    with pytest.raises(RspError):
        parse_processes(xml)


# ---- connection: a cancel during the handshake closes the socket -----------------------------------------------------
async def test_cancel_during_the_connect_handshake_closes_the_socket(isolated_env):
    async with gdb_rig(state_dir()) as g:
        silent = Scripted()  # never answers qSupported
        closed = anyio.Event()
        original_aclose = silent.aclose

        async def aclose() -> None:
            await original_aclose()
            closed.set()

        silent.aclose = aclose  # type: ignore[method-assign]

        async def connector(_host: str, _port: int):
            return silent

        client = GdbClient(
            host="127.0.0.1", calibration=g.rig.console.calibration, manifests=g.rig.manifests, files=g.rig.files,
            clock=g.rig.clock, run=g.rig.run, reconnect_pause_s=0, connector=connector,
        )  # fmt: skip
        with anyio.move_on_after(0.2):
            await client.check()
        with anyio.fail_after(2):
            await closed.wait()


async def test_crash_save_failure_still_drops_first_and_names_the_failure(isolated_env, tmp_path):
    from threeds_mcp.server.facade import RunInfo

    async with gdb_rig(state_dir()) as g:
        blocker = tmp_path / "file"
        blocker.write_text("x")
        g.rig.run._current = RunInfo(str(blocker), "t", "2027-01-15T08:00:00Z")
        g.stub.crash_reply = b"S0b"
        with pytest.raises(Unknown) as caught:
            await g.client.read("0MCPTEST", "g_frame", 8)
        assert caught.value.reason is Reason.TARGET_CRASHED and "could not be saved" in caught.value.text


_ = FakeRspStub  # re-exported for readers of the fake
