"""Phase 3 main-loop wiring: the probe tools in the real registry, the hooks ``gdb/`` may not import, the one deadline
formula, the ``n3ds_peek`` precheck and the sub-agent fence for every new tool."""

from __future__ import annotations

import io
import json

import pytest

from tests.appprobe_support import PCal
from tests.fakes.fence import FakeFence
from tests.fakes.gdb import gdb_calibration, gdb_rig
from tests.test_appprobe_memory import HELLO, harness, setup
from tests.test_wiring_app import CLEARED, wire, write_calibration
from threeds_mcp.appprobe.hush import HushWindows
from threeds_mcp.appprobe.service import ProbeService
from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import state_dir
from threeds_mcp.fence import hook
from threeds_mcp.server.calaccept import record_acceptance
from threeds_mcp.server.deadlines import (
    probe_frame_budget,
    probe_hush_budget,
    probe_memory_budget,
    probe_state_budget,
)

pytestmark = pytest.mark.anyio
FILES_TOOLS = {"n3ds_probe_status", "n3ds_probe_counters", "n3ds_probe_log", "n3ds_probe_hush"}
ALL_PROBE = FILES_TOOLS | {"n3ds_probe_frame", "n3ds_probe_mem"}


def with_flags(*flags: str):
    write_calibration("".join(f"[flags.{flag}]\non = true\n{CLEARED}\n" for flag in flags))
    record_acceptance(load_calibration(), state_dir())
    return wire()


# ---------------------------------------------------------------- the registry
def test_with_every_flag_off_no_probe_tool_is_registered_and_peek_waits_for_gdb_attach(isolated_env):
    _, registry, _ = with_flags()
    assert not ({"n3ds_peek"} | ALL_PROBE) & set(registry.names())
    _, registry, _ = with_flags("gdb_attach")
    assert "n3ds_peek" in registry.names() and not ALL_PROBE & set(registry.names())


def test_each_probe_tool_needs_exactly_its_own_flags(isolated_env):
    _, registry, _ = with_flags("probe_files")
    assert set(registry.names()) & ALL_PROBE == FILES_TOOLS
    _, registry, _ = with_flags("probe_files", "probe_frame")
    assert set(registry.names()) & ALL_PROBE == FILES_TOOLS | {"n3ds_probe_frame"}
    _, registry, _ = with_flags("probe_frame")  # probe_frame without probe_files adds nothing
    assert not ALL_PROBE & set(registry.names())
    _, registry, _ = with_flags("probe_memory")  # memory needs gdb_attach too
    assert not ALL_PROBE & set(registry.names())
    _, registry, _ = with_flags("probe_memory", "gdb_attach")
    assert set(registry.names()) & ALL_PROBE == {"n3ds_probe_mem"}
    _, registry, _ = with_flags("probe_files", "probe_frame", "probe_memory", "gdb_attach")
    assert ALL_PROBE <= set(registry.names())


def test_every_probe_tool_is_a_console_tool_with_a_precheck_and_needs_gdb(isolated_env):
    wiring, _, _ = with_flags("probe_files", "probe_frame", "probe_memory", "gdb_attach")
    specs = {spec.name: spec for spec in wiring.specs}
    for name in ALL_PROBE:
        assert specs[name].kind.value == "console" and specs[name].needs_gdb and specs[name].precheck is not None, name
    assert specs["n3ds_peek"].precheck is not None and specs["n3ds_peek"].needs_gdb


def test_the_client_gets_the_services_hooks_and_the_hush_record_lives_in_the_state_dir(isolated_env):
    wiring, _, _ = with_flags()
    client = wiring.console.gdb
    service = client._hello_seen.__self__  # noqa: SLF001
    assert isinstance(service, ProbeService) and client._on_processes.__self__ is service  # noqa: SLF001
    assert client._hello_seen == service.hello_seen and client._on_processes == service.note_processes  # noqa: SLF001
    assert isinstance(service.hush_windows, HushWindows) and service.hush_windows.path == state_dir() / "hush.json"
    assert service.gdb.client is client  # the forwarder SdFiles also uses: the service reads the process list through it


# ---------------------------------------------------------------- GdbClient._list -> note_processes
async def test_every_osdata_read_of_the_client_is_passed_to_the_hook_and_a_failing_hook_never_fails_the_read(isolated_env):
    seen = []
    async with gdb_rig(state_dir(), on_processes=seen.append) as g:
        found = await g.client.processes()
        assert seen and seen[-1] == found and any(p.name == "0MCPTEST" for p in found)
    def boom(found):  # noqa: ANN001, ANN202
        raise RuntimeError("the hook is broken")

    async with gdb_rig(state_dir(), on_processes=boom) as g:
        assert any(p.name == "0MCPTEST" for p in await g.client.processes())


async def test_another_tools_process_list_drops_a_hush_entry_whose_pid_is_gone(isolated_env):
    """PLAN 3.6 m9(b): the hush record is pruned by the osdata read of ANY other tool, through the wired hook."""
    calls = {}
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        hush = HushWindows(state_dir(), lambda: 1_800_000_000.0, lambda: 1000.0, "boot")
        service = ProbeService(files=None, gdb=None, manifests=g.rig.manifests, calibration=PCal(), run=g.rig.run, hush=hush)  # type: ignore[arg-type]
        g.client._on_processes = service.note_processes  # noqa: SLF001
        pid = next(p.pid for p in await g.client.processes() if p.name == "0MCPTEST")
        hush.begin("testapp", pid + 100, 0x5EED1234, 1_800_000_000.0 + 300)  # an entry for an earlier pid of the same app
        assert hush.active("testapp") is not None
        await g.client.processes()  # the app runs under a different pid now: the entry goes
        calls["after"] = hush.active("testapp")
        hush.begin("testapp", pid, 0x5EED1234, 1_800_000_000.0 + 300)  # an entry for the pid that IS running stays
        await g.client.processes()
    assert calls["after"] is None and hush.active("testapp") is not None


# ---------------------------------------------------------------- the one deadline formula
def test_the_tools_take_their_budget_from_the_one_table_and_the_frame_check_uses_the_same_number(isolated_env):
    from tests.test_appprobe_service import Rig
    from tests.test_appprobe_tools import tools
    from threeds_mcp.appprobe.request import CMD_FRAME
    from threeds_mcp.appprobe.service import files_deadline_s, frame_estimate_bytes
    from threeds_mcp.appprobe.transport_files import Timing

    rig = Rig()
    specs, _ = tools(rig)
    cal, service = rig.cal, rig.service
    assert specs["n3ds_probe_status"].budget_for({"app": "testapp"}) == probe_state_budget(cal, service, "testapp")
    assert specs["n3ds_probe_log"].budget_for({"app": "testapp"}) == probe_state_budget(cal, service, "testapp")
    assert specs["n3ds_probe_counters"].budget_for({"app": "testapp", "reset_max": True}) == probe_state_budget(cal, service, "testapp", reset=True)
    assert specs["n3ds_probe_hush"].budget_for({"app": "testapp", "seconds": 5}) == probe_hush_budget(cal)
    frame = specs["n3ds_probe_frame"].budget_for({"app": "testapp", "screen": "bottom"})
    assert frame == probe_frame_budget(cal, service, "testapp") and frame.deadline_s == pytest.approx(118.0)
    # PROBE_FRAME_TOO_SLOW compares this very number with probe_frame_max_s: it passes at exactly the bound and not below
    assert frame.deadline_s == files_deadline_s(Timing.of(cal), CMD_FRAME, frame_bytes=frame_estimate_bytes(service.frame_capacity("testapp")))
    assert probe_state_budget(cal, service, "testapp").deadline_s == pytest.approx(86.0, abs=0.01)
    assert probe_state_budget(cal, service, "testapp").lease_required_s == probe_state_budget(cal, service, "testapp").deadline_s + 2.0
    assert probe_memory_budget(cal, service, "log", "testapp").deadline_s > probe_memory_budget(cal, service, "status", "testapp").deadline_s


# ---------------------------------------------------------------- the n3ds_peek precheck
async def test_peek_refusals_that_need_no_console_send_no_packet_and_do_not_even_connect(isolated_env):
    async with gdb_rig(state_dir(), hello_seen=HELLO) as g:
        await setup(g)
        h = harness(g)
        for args, fragment in (
            ({"app": "0MCPTEST", "names": []}, "distinct"),
            ({"app": "0MCPTEST", "names": ["g_frame", "g_frame"]}, "distinct"),
            ({"app": "0MCPTEST", "names": ["not_a_symbol"]}, "not a symbol"),
            ({"app": "nope", "names": ["g_frame"]}, "not a manifest process"),
        ):
            text = await h.text("n3ds_peek", **args)
            assert text.startswith("REFUSED bad_argument") and fragment in text, text
        assert g.client.connections == 0 and g.stub.sent("vAttach") == []  # check 7 never ran: the precheck came first
        assert (await h.text("n3ds_peek", app="0MCPTEST", names=["g_frame"])).startswith("OK")
        assert g.client.connections == 1


# ---------------------------------------------------------------- the fence
@pytest.mark.parametrize("tool", sorted(ALL_PROBE | {"n3ds_peek"}))
def test_a_sub_agent_cannot_call_any_probe_tool_and_the_main_agent_can(isolated_env, tool):
    """The hook's matcher is ``mcp__.*__n3ds_.*`` and only ``n3ds_cia_inspect`` is exempt: no new tool needs an entry."""
    def run(extra: dict) -> int:
        payload = {"session_id": "s", "hook_event_name": "PreToolUse", "tool_name": f"mcp__3ds-mcp__{tool}", "tool_input": {},
                   "tool_use_id": "toolu_1", **extra}  # fmt: skip
        return hook.run(io.BytesIO(json.dumps(payload).encode()), io.StringIO())

    assert run({}) == 0
    assert run({"agent_id": "sub-1"}) == 2
    assert tool not in hook.SUB_AGENT_OK


# ---------------------------------------------------------------- B-R1: n3ds_run_end through the real wiring and gate
async def test_run_end_through_the_real_wiring_names_the_overridden_app_and_sends_nothing(isolated_env):
    """The budget of n3ds_run_end is 10 s; a probe exchange needs more. So it sends nothing: it reports local state."""
    wiring, registry, _ = with_flags("probe_files")
    service = wiring.service
    wiring.console.fence = FakeFence(allow_all=True)  # the real gate, the real wiring; only the hook's record is faked

    touched: list[str] = []

    class NoSend:
        def __getattr__(self, name):  # noqa: ANN001, ANN204
            touched.append(name)  # kept even when a caller swallows the error (a best-effort send)
            raise AssertionError(f"n3ds_run_end touched the probe transport: {name}")

    service.transport, service.files = NoSend(), NoSend()
    service._ovr_set.add("testapp")  # noqa: SLF001 - an override this server sent
    mcp = registry.build_mcp()
    await mcp.call_tool("n3ds_run_start", {"label": "br1"})
    text = (await mcp.call_tool("n3ds_run_end", {"verdict": "FAIL"})).content[0].text
    assert "testapp: overrides set in this run are still on" in text and "n3ds_probe_override_clear" in text
    assert '"overrides_left"' in text
    assert touched == []
