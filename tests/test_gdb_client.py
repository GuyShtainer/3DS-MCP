"""Lane G: the fenced GDB client against a socket-level fake of Luma's stub (PLAN 3.5)."""

import socket

import anyio
import pytest

from tests.fakes.gdb import gdb_calibration, gdb_rig
from tests.fakes.manifests import TESTAPP
from threeds_mcp.config import state_dir
from threeds_mcp.gdb.client import BuildMismatch, GdbClient, GdbError, HaltExpired
from threeds_mcp.gdb.policy import NEVER_ATTACH, is_denied
from threeds_mcp.server.facade import Manifest, RunInfo
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

DENYLIST = "fs pm sm am loader pxi nwm hid rosalina ns socket gsp dsp ptm cfg menu ErrDisp ac http ssl".split()
FLAGS_ALL = ("gdb_attach", "gdb_kill", "link_launch_app")


def dead_port() -> int:
    """A loopback port with nothing listening."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


async def refused(coro, reason: Reason) -> Refused:
    with pytest.raises(Refused) as caught:
        await coro
    assert caught.value.reason is reason
    return caught.value


# ---- the denylist, name by name ---------------------------------------------------------------------------
def test_denylist_is_exactly_the_plan_list():
    assert NEVER_ATTACH == {n.lower() for n in DENYLIST}


@pytest.mark.parametrize("name", DENYLIST)
async def test_denylisted_name_is_refused_before_any_packet(isolated_env, name):
    async with gdb_rig(state_dir()) as g:
        for spelling in (name, name.upper(), name.title()):
            assert is_denied(spelling)
            await refused(g.client.read(spelling, 0x100000, 4), Reason.BAD_ARGUMENT)
        # even a manifest that names a system process cannot be attached to
        g.rig.manifests._by_name["evil"] = Manifest("evil", "0", name, build_id_symbol="")
        await refused(g.client.read("evil", 0x100000, 4), Reason.BAD_ARGUMENT)
        assert g.stub.connections == 0 and g.stub.log == []


async def test_non_manifest_target_is_refused_before_any_packet(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await refused(g.client.read("SOMEAPP", 0x100000, 4), Reason.BAD_ARGUMENT)
        assert g.stub.connections == 0


async def test_attach_flag_off_refuses_before_any_packet(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=())) as g:
        await refused(g.client.read("0MCPTEST", "g_frame", 4), Reason.FLAG_OFF)
        assert g.stub.connections == 0


# ---- check / last_luma ----------------------------------------------------------------------------------------
async def test_check_is_cached_per_connection_and_status_never_connects(isolated_env):
    async with gdb_rig(state_dir()) as g:
        assert g.client.last_luma() is None and g.stub.connections == 0
        first = await g.client.check()
        second = await g.client.check()
        assert first.ok and first.version == "v13.4" and first.debugger_on and second is first
        assert g.stub.connections == 1 and g.stub.cfw_reads == 1
        info = g.client.last_luma()
        assert info is not None and info.version == "v13.4" and info.debugger_on
        assert g.client.last_luma() is info and g.stub.connections == 1


async def test_check_after_reboot_is_a_new_check(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await g.client.check()
        await g.stub.drop_connections()
        await anyio.sleep(0.05)
        again = await g.client.check()
        assert again.ok and g.stub.connections == 2 and g.stub.cfw_reads == 2


async def test_debugger_off_is_reported_not_raised(isolated_env):
    async with gdb_rig(state_dir()) as g:
        off = GdbClient(host="127.0.0.1", port=dead_port(), calibration=g.rig.console.calibration, manifests=g.rig.manifests,
                        files=g.rig.files, clock=g.rig.clock, run=g.rig.run, reconnect_pause_s=0)  # fmt: skip
        result = await off.check()
        assert result.ok and not result.debugger_on
        await refused(off.read("0MCPTEST", "g_frame", 4), Reason.DEBUGGER_OFF)


async def test_wrong_luma_version_is_refused_by_read_too(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.luma = "Luma3DS v14.0"
        await refused(g.client.read("0MCPTEST", "g_frame", 4), Reason.LUMA_VERSION)
        assert g.stub.sent("vAttach") == []


# ---- read: the happy path and its fences ------------------------------------------------------------------------
async def test_read_attaches_checks_build_reads_and_detaches(isolated_env):
    async with gdb_rig(state_dir()) as g:
        data = await g.client.read("0MCPTEST", "g_frame", 8)
        assert data == (7).to_bytes(4, "little") + (1234).to_bytes(4, "little")
        log = g.stub.log
        # the LAST boot.txt block was used (0x110000 / 0x100000, not the older 0x210000 / 0x200000)
        assert log.index("m110000,b") < log.index("m100000,8") and any(p.startswith("D;") for p in log)
        assert [e for e, _ in g.stub.events if e in ("attach", "detach", "continue")] == ["attach", "detach"]
        assert g.stub.sent("vKill") == [] and g.stub.sent("k") == [] and g.stub.attached is None
        assert g.client.last_read is not None and g.client.last_read.halted


async def test_read_by_address_and_manifest_name(isolated_env):
    async with gdb_rig(state_dir()) as g:
        assert (await g.client.read("testapp", 0x100000, 4)) == (7).to_bytes(4, "little")
        assert (await g.client.read("0MCPTEST", "0x100004", 4)) == (1234).to_bytes(4, "little")
        await refused(g.client.read("0MCPTEST", "g_nothing", 4), Reason.BAD_ARGUMENT)


async def test_build_id_mismatch_fails_the_read_and_still_detaches(isolated_env):
    # G18: packets were sent and the process was halted, so this is FAILED build_mismatch, never REFUSED
    async with gdb_rig(state_dir()) as g:
        g.stub.memory[0x110000] = b"OTHERBUILD\0"
        with pytest.raises(BuildMismatch) as caught:
            await g.client.read("0MCPTEST", "g_frame", 8)
        assert caught.value.reason is Reason.BUILD_MISMATCH and "mismatch" in str(caught.value)
        assert g.stub.sent("m100000") == [] and g.stub.count("detach") == 1 and g.stub.attached is None


async def test_unverifiable_build_refuses_before_attaching(isolated_env):
    async with gdb_rig(state_dir()) as g:
        from tests.fakes.files import BOOT_PATH

        g.rig.files.files[BOOT_PATH] = b"build_id=TESTBUILD1\ng_frame_addr=0x100000\n\n"  # no g_build_id_addr
        await refused(g.client.read("0MCPTEST", "g_frame", 4), Reason.BAD_ARGUMENT)
        assert g.stub.sent("vAttach") == []


async def test_manifest_without_a_build_symbol_skips_the_check(isolated_env):
    async with gdb_rig(state_dir()) as g:
        from dataclasses import replace

        g.rig.manifests._by_name["testapp"] = replace(TESTAPP, build_id_symbol="")
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.sent("m110000") == []


async def test_process_not_running_is_refused_without_attaching(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]
        await refused(g.client.read("0MCPTEST", "g_frame", 4), Reason.BAD_ARGUMENT)
        assert g.stub.sent("vAttach") == []


# ---- the halt budget ------------------------------------------------------------------------------------------
async def test_read_that_cannot_fit_the_halt_budget_is_refused_before_connecting(isolated_env):
    # G16: every round trip counts: vAttach + build-id read + chunks + D (8 bytes: 4 x 0.3 = 1.2 s; 513 bytes: 5 x 0.3 = 1.5 s)
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=1.4, rtt_s=0.3)) as g:
        await g.client.read("0MCPTEST", "g_frame", 8)
        before = g.stub.connections
        error = await refused(g.client.read("0MCPTEST", 0x100000, 513), Reason.HALT_BUDGET)
        assert "halt" in error.text and g.stub.connections == before
        for bad in (0, -1, 10**6):
            await refused(g.client.read("0MCPTEST", 0x100000, bad), Reason.BAD_ARGUMENT)


async def test_stalled_m_closes_the_socket_within_the_budget_and_the_process_resumes(isolated_env):
    budget, margin = 0.3, 0.25
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=budget, rtt_s=0.05, rsp_s=1.0)) as g:
        g.stub.stall_m = True
        with pytest.raises(HaltExpired) as caught:
            await g.client.read("0MCPTEST", "g_frame", 8)
        attach_at, closed_at = g.stub.when("attach"), g.stub.when("closed")
        assert attach_at is not None and closed_at is not None
        assert closed_at - attach_at <= budget + margin
        assert g.stub.count("resumed_on_close") == 1 and g.stub.attached is None
        assert caught.value.process_running and caught.value.halt_s <= budget + margin
        assert g.stub.connections == 2  # reconnected to confirm via osdata
        assert g.stub.sent("vKill") == []


async def test_a_vanished_process_after_expiry_is_unknown(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=0.3)) as g:
        g.stub.stall_m = True

        async def gone() -> None:
            while g.stub.count("attach") == 0:
                await anyio.sleep(0.01)
            g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(gone)
            with pytest.raises(Unknown):
                await g.client.read("0MCPTEST", "g_frame", 8)


async def test_cancel_while_halted_closes_the_socket(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(halt_s=2.0)) as g:
        g.stub.stall_m = True
        with anyio.move_on_after(0.2):
            await g.client.read("0MCPTEST", "g_frame", 8)
        await anyio.sleep(0.1)
        assert g.stub.count("resumed_on_close") == 1


# ---- gdb_read_running ---------------------------------------------------------------------------------------------
async def test_read_running_off_detaches_each_time(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.count("attach") == 2 and g.stub.count("detach") == 2 and g.stub.count("continue") == 0


async def test_read_running_on_leaves_the_process_continued_and_reuses_the_attachment(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=("gdb_attach", "gdb_read_running"))) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.count("continue") == 1 and g.stub.count("detach") == 0
        second = await g.client.read("0MCPTEST", "g_ms", 4)
        assert second == (1234).to_bytes(4, "little")
        assert g.stub.count("attach") == 1 and g.stub.connections == 1
        assert len(g.stub.sent("m110000")) == 2  # the build id is re-checked on every read, attached or not


async def test_crash_of_a_continued_process_is_unknown(isolated_env, tmp_path):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=("gdb_attach", "gdb_read_running"))) as g:
        g.rig.run._current = RunInfo(str(tmp_path), "t", "2027-01-15T08:00:00Z")
        await g.client.read("0MCPTEST", "g_frame", 4)
        await g.stub.push_stop(b"S0b")
        with pytest.raises(Unknown):
            await g.client.read("0MCPTEST", "g_frame", 4)
        assert "S0b" in next(tmp_path.glob("gdb-stop-reply-*.txt")).read_text()


# ---- failure rows -----------------------------------------------------------------------------------------------
async def test_crash_while_attached_saves_the_stop_reply_and_is_unknown(isolated_env, tmp_path):
    async with gdb_rig(state_dir()) as g:
        g.rig.run._current = RunInfo(str(tmp_path), "t", "2027-01-15T08:00:00Z")
        g.stub.crash_reply = b"S0b"
        with pytest.raises(Unknown) as caught:
            await g.client.read("0MCPTEST", "g_frame", 8)
        saved = list(tmp_path.glob("gdb-stop-reply-0mcptest-*.txt"))
        assert len(saved) == 1 and "S0b" in saved[0].read_text() and saved[0].name in caught.value.text
        assert str(tmp_path) not in caught.value.text and "/" not in caught.value.text and "S0b" not in caught.value.text
        assert "stop reply saved to" in caught.value.text and "signal 11" in caught.value.text and "in the run folder" in caught.value.text
        assert g.stub.sent("vKill") == [] and g.stub.sent("k") == []  # a crash never sends k by itself
        await anyio.sleep(0.05)
        assert g.stub.attached is None and g.stub.count("resumed_on_close") == 1


async def test_crash_without_a_run_folder_saves_to_the_state_dir(isolated_env):
    async with gdb_rig(state_dir()) as g:
        g.stub.crash_reply = b"T0b"
        with pytest.raises(Unknown) as caught:
            await g.client.read("0MCPTEST", "g_frame", 8)
        saved = list((state_dir() / "gdb-stop-replies").glob("gdb-stop-reply-*.txt"))
        assert saved
        text = caught.value.text
        assert saved[0].name in text and "/" not in text and "T0b" not in text and "gdb-stop-replies" in text


async def test_reconnect_after_a_reboot_is_a_new_luma_check(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert g.stub.connections == 1 and g.stub.cfw_reads == 1
        await g.stub.drop_connections()
        await anyio.sleep(0.05)
        assert await g.client.read("0MCPTEST", "g_frame", 4) == (7).to_bytes(4, "little")
        assert g.stub.connections == 2 and g.stub.cfw_reads == 2


async def test_a_new_connection_that_reports_another_luma_is_refused(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        await g.stub.drop_connections()
        await anyio.sleep(0.05)
        g.stub.luma = "Luma3DS v99.0"
        await refused(g.client.read("0MCPTEST", "g_frame", 4), Reason.LUMA_VERSION)


async def test_reads_are_serialised_on_one_connection(isolated_env):
    async with gdb_rig(state_dir()) as g:
        async with anyio.create_task_group() as tasks:
            for _ in range(3):
                tasks.start_soon(g.client.read, "0MCPTEST", "g_frame", 4)
        sequence = [e for e, _ in g.stub.events if e in ("attach", "detach")]
        assert sequence == ["attach", "detach"] * 3 and g.stub.connections == 1


# ---- processes ----------------------------------------------------------------------------------------------------
async def test_processes_lists_osdata_without_attaching(isolated_env):
    async with gdb_rig(state_dir()) as g:
        found = await g.client.processes()
        assert {(p.pid, p.name) for p in found} == {(11, "menu"), (42, "0MCPTEST")}
        assert g.stub.sent("vAttach") == []


# ---- kill ------------------------------------------------------------------------------------------------------------
async def test_kill_needs_its_flag(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        await refused(g.client.kill("0MCPTEST"), Reason.FLAG_OFF)
        assert g.stub.sent("vKill") == []


async def test_kill_only_a_process_this_server_attached_or_launched(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await refused(g.client.kill("0MCPTEST"), Reason.BAD_ARGUMENT)  # known to the manifest, never touched by us
        await refused(g.client.kill("menu"), Reason.BAD_ARGUMENT)  # denylisted
        assert g.stub.sent("vKill") == [] and g.stub.sent("k") == [] and g.stub.sent("vAttach") == []


async def test_kill_after_an_attach_terminates_it(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert await g.client.kill("0MCPTEST") is True
        assert len(g.stub.sent("vKill;")) == 1 and g.stub.sent("k") == [] and g.stub.sent("k") == [] and all(p.name != "0MCPTEST" for p in g.stub.processes)
        await refused(g.client.kill("0MCPTEST"), Reason.BAD_ARGUMENT)  # no longer ours to kill


# ---- launch ----------------------------------------------------------------------------------------------------------
async def test_launch_needs_its_flag(isolated_env):
    async with gdb_rig(state_dir()) as g:
        await refused(g.client.launch(), Reason.FLAG_OFF)
        assert g.stub.connections == 0


async def test_launch_runs_the_test_app_title_only_then_detaches(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]
        proc = await g.client.launch()
        title = "000400000F3DE700".encode().hex()
        assert g.stub.sent("vRun") == [f"vRun;{title};{'1'.encode().hex()}"]
        assert proc is not None and proc.name == "0MCPTEST" and g.stub.attached is None and g.stub.count("detach") == 1
        await refused(g.client.launch(), Reason.BAD_ARGUMENT)  # already running
        await g.client.kill("0MCPTEST")  # launched by us, so ours to kill


async def test_launch_refuses_when_the_manifest_title_differs(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        from dataclasses import replace

        g.rig.manifests._by_name["testapp"] = replace(TESTAPP, title_id="0004000000000001")
        await refused(g.client.launch(), Reason.BAD_ARGUMENT)
        assert g.stub.sent("vRun") == []


async def test_failed_vrun_is_an_error_not_a_crash(isolated_env):
    async with gdb_rig(state_dir(), calibration=gdb_calibration(flags=FLAGS_ALL)) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]
        g.stub.vrun_reply = b"E01"
        with pytest.raises(GdbError):
            await g.client.launch()


# ---- no raw address and no host path in the texts (mcp-353) ---------------------------------------------------------
OUTSIDE_FRAME = b"build_id=TESTBUILD1\ng_frame_addr=0xFFFF0000\ng_build_id_addr=0x110000\n\n"
OUTSIDE_BUILD = b"build_id=TESTBUILD1\ng_frame_addr=0x100000\ng_build_id_addr=0xFFFF0000\n\n"


async def test_a_symbol_outside_the_regions_is_named_without_its_address_by_read(isolated_env):
    from tests.fakes.files import BOOT_PATH

    async with gdb_rig(state_dir()) as g:
        g.rig.files.files[BOOT_PATH] = OUTSIDE_FRAME
        error = await refused(g.client.read("0MCPTEST", "g_frame", 4), Reason.BAD_ARGUMENT)
        assert "g_frame" in error.text and "testapp" in error.text and "0x" not in error.text


async def test_a_symbol_outside_the_regions_is_named_without_its_address_by_read_symbol_span(isolated_env):
    from dataclasses import replace

    from tests.appprobe_support import Sym
    from tests.fakes.files import BOOT_PATH

    async with gdb_rig(state_dir()) as g:
        g.rig.manifests._by_name["testapp"] = replace(TESTAPP, symbols=(Sym("g_frame", 4, "u32"),))
        g.rig.files.files[BOOT_PATH] = OUTSIDE_FRAME
        error = await refused(g.client.read_symbol_span("0MCPTEST", "g_frame", 0, 4), Reason.BAD_ARGUMENT)
        assert "g_frame" in error.text and "testapp" in error.text and "0x" not in error.text


async def test_a_build_id_symbol_outside_the_regions_is_named_without_its_address(isolated_env):
    from tests.fakes.files import BOOT_PATH

    async with gdb_rig(state_dir()) as g:
        g.rig.files.files[BOOT_PATH] = OUTSIDE_BUILD
        error = await refused(g.client.read("0MCPTEST", "g_frame", 4), Reason.BAD_ARGUMENT)
        assert "g_build_id" in error.text and "testapp" in error.text and "0x" not in error.text


async def test_an_address_the_caller_typed_is_still_echoed(isolated_env):
    async with gdb_rig(state_dir()) as g:
        error = await refused(g.client.read("0MCPTEST", "0xFFFF0000", 4), Reason.BAD_ARGUMENT)
        assert "0xffff0000" in error.text
