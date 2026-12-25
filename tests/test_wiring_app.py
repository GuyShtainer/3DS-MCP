"""The real wiring (``server.wiring.build_wiring``, ``app.assemble_wiring``), in process, no console:

* every lane's real class is in the console and every lane's tools are registered;
* no ``console.toml`` = inert with "run setup", nothing network-facing is built;
* calibration acceptance (``server.calaccept``): a file that changes something is inert until accepted;
  the ``accept-calibration`` command against the real guard;
* GDB events: a kill/launch forgets that manifest's regions, a lost link forgets all of them, drops the
  context and owes a health check (plays refused ``health_due`` until ir_health or a screenshot is OK);
* every ``boot.txt`` read re-resolves the regions (``on_boot``).
"""

from __future__ import annotations

import io
import os

import anyio
import pytest

from tests.fakes.gdb import gdb_calibration, gdb_rig
from tests.server_helpers import build
from tests.test_guard_engine import type_keys
from tests.test_guard_server import LiveGuard
from threeds_mcp.calibration import load_calibration
from threeds_mcp.config import ConsoleConfig, guard_socket_path, state_dir, write_console_config
from threeds_mcp.fence.proof import HookFence
from threeds_mcp.files import SdFiles
from threeds_mcp.gdb import GdbClient
from threeds_mcp.guard import KeyHandler, format_screen
from threeds_mcp.manifests import ManifestRegistry
from threeds_mcp.run import ClockStore, RunStore
from threeds_mcp.screens import Screens
from threeds_mcp.server import app
from threeds_mcp.server.calaccept import (
    ACCEPT_FILE,
    accepted_digest,
    changes,
    confirm_and_record,
    is_accepted,
    record_acceptance,
)
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.wiring import SETUP_HINT, _on_gdb_event, build_wiring

pytestmark = pytest.mark.anyio

INERT = {"n3ds_status", "n3ds_now", "n3ds_stopwatch", "n3ds_run_start", "n3ds_run_end", "n3ds_neutral",
         "n3ds_stop", "n3ds_unattended_switch"}
CLEARED = 'cleared = "RESULTS.md 2026-10-25"'


async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def write_calibration(body: str) -> None:
    (state_dir() / "calibration.toml").write_text(body, encoding="utf-8")


def wire(*, host: bool = True):
    if host:
        write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    wiring = build_wiring(neutral=no_neutral)
    registry, gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    return wiring, registry, gate


# ---------------------------------------------------------------- the console
def test_the_wired_console_holds_every_real_lane(isolated_env):
    write_calibration("")
    wiring, registry, gate = wire()
    console = wiring.console
    assert isinstance(console.gdb, GdbClient) and isinstance(console.files, SdFiles)
    assert isinstance(console.fence, HookFence) and isinstance(console.clock, ClockStore)
    assert isinstance(console.run, RunStore) and isinstance(console.manifests, ManifestRegistry)
    assert isinstance(console.screens, Screens) and console.context is console.screens.context
    names = set(registry.names())
    lanes = {"n3ds_press", "n3ds_sequence", "n3ds_touch", "n3ds_swipe", "n3ds_circle", "n3ds_cstick", "n3ds_home",
             "n3ds_ir_health", "n3ds_processes", "n3ds_exists", "n3ds_get", "n3ds_put", "n3ds_rm", "n3ds_ls",
             "n3ds_context", "n3ds_screenshot", "n3ds_wait_for", "n3ds_wait_for_change", "n3ds_template_save",
             "n3ds_manifest_accept"}  # fmt: skip
    assert lanes <= names, sorted(lanes - names)
    assert not {"n3ds_read", "n3ds_kill", "n3ds_launch", "n3ds_camera_frame"} & names  # their flags are off


def test_kill_is_listed_only_with_both_of_its_flags(isolated_env):
    flags = "".join(f"[flags.{flag}]\non = true\n{CLEARED}\n" for flag in ("gdb_attach", "gdb_kill"))
    write_calibration(flags)
    record_acceptance(load_calibration(), state_dir())
    _, registry, _ = wire()
    assert {"n3ds_read", "n3ds_kill", "n3ds_clock_refresh"} <= set(registry.names())


def test_the_run_store_reads_the_gates_in_flight_count(isolated_env):
    write_calibration("")
    wiring = build_wiring(neutral=no_neutral)
    with pytest.raises(LookupError):
        wiring.in_flight()  # before the gate exists: RunStore refuses PASS on it
    _, gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    gate.in_flight = 3
    assert wiring.in_flight() == 3


async def test_without_console_toml_the_server_is_inert_and_says_run_setup(isolated_env):
    write_calibration("")
    wiring, registry, _ = wire(host=False)
    assert wiring.console.calibration.inert and SETUP_HINT in wiring.console.calibration.reason
    assert set(registry.names()) <= INERT and wiring.specs == []
    status = await registry.build_mcp().call_tool("n3ds_status", {})
    text = status.content[0].text
    assert "setup --host" in text and '"inert": true' in text


async def test_status_carries_every_lane_section(isolated_env):
    write_calibration("")
    _, registry, _ = wire()
    text = (await registry.build_mcp().call_tool("n3ds_status", {})).content[0].text
    for section in ('"link"', '"health_due"', '"manifests"', '"clock"', '"load_problem"', '"files"',
                    '"policy_ignored"', '"transcript_skipped"', '"records_problem"', '"unknown_pending"'):  # fmt: skip
        assert section in text, section


# ---------------------------------------------------------------- calibration acceptance
def test_a_file_that_changes_nothing_needs_no_acceptance(isolated_env):
    write_calibration("")
    calibration = load_calibration()
    assert changes(calibration) == [] and is_accepted(calibration, state_dir())


def test_a_changing_file_is_used_only_once_its_digest_is_accepted(isolated_env):
    write_calibration(f"[params]\npress_hold_ms = 150\n[flags.gdb_attach]\non = true\n{CLEARED}\n")
    calibration = load_calibration()
    assert changes(calibration) == ["press_hold_ms=150 (default 120)", "flag gdb_attach ON"]
    assert not is_accepted(calibration, state_dir())
    path = record_acceptance(calibration, state_dir())
    assert oct(os.stat(path).st_mode & 0o777) == "0o600" and accepted_digest(state_dir()) == calibration.digest
    assert is_accepted(calibration, state_dir())
    write_calibration(f"[params]\npress_hold_ms = 160\n[flags.gdb_attach]\non = true\n{CLEARED}\n")
    assert not is_accepted(load_calibration(), state_dir())  # a new digest needs a new yes


async def test_the_server_stays_inert_until_the_calibration_is_accepted(isolated_env):
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))
    write_calibration(f"[flags.gdb_attach]\non = true\n{CLEARED}\n")
    wiring = build_wiring(neutral=no_neutral)
    assert not await app.accept_calibration(wiring.console)
    (state_dir() / ACCEPT_FILE).write_text('{"digest": "not-this-one"}\n', encoding="utf-8")
    assert not await app.accept_calibration(wiring.console)
    record_acceptance(wiring.console.calibration, state_dir())
    assert await app.accept_calibration(wiring.console)


async def bind_when_hello(live: LiveGuard, handler: KeyHandler) -> None:
    """The user's side of a bind: once a hello is waiting, grant 5 minutes and bind it (g, 5, Enter)."""
    while live.engine.latest_unbound() is None:
        await anyio.sleep(0.02)
    type_keys(handler, "g5\r")


async def _answer(live: LiveGuard, key: str) -> None:
    handler = KeyHandler(live.engine)
    await bind_when_hello(live, handler)
    while live.engine.active_confirm() is None:
        await anyio.sleep(0.01)
    format_screen(live.engine, handler)
    await anyio.sleep(0.45)  # the guard ignores an answer to a question shown for less than 300 ms
    handler.handle(key)


@pytest.mark.parametrize(("key", "code", "recorded"), [("y", 0, True), ("n", 1, False)])
async def test_accept_calibration_asks_the_guard_and_records_only_a_yes(udp_receiver, isolated_env, key, code, recorded):
    write_calibration(f"[flags.gdb_attach]\non = true\n{CLEARED}\n")
    out = io.StringIO()
    with LiveGuard(udp_receiver, guard_socket_path()) as live:
        async with anyio.create_task_group() as tg:
            tg.start_soon(_answer, live, key)
            with anyio.fail_after(15):
                got = await confirm_and_record(load_calibration(), state_dir(), out)
            assert got == code, out.getvalue()
    assert (accepted_digest(state_dir()) == load_calibration().digest) is recorded, out.getvalue()
    assert "bind code" in out.getvalue()


async def test_accept_calibration_without_a_guard_records_nothing(isolated_env):
    write_calibration(f"[flags.gdb_attach]\non = true\n{CLEARED}\n")
    out = io.StringIO()
    assert await confirm_and_record(load_calibration(), state_dir(), out) == 1
    assert "not running" in out.getvalue() and accepted_digest(state_dir()) == ""


# ---------------------------------------------------------------- GDB events, the link watch
class Regions:
    def __init__(self) -> None:
        self.invalidated: list[str] = []
        self.refreshed: list[tuple[str, str]] = []

    def names(self) -> list[str]:
        return ["testapp", "other"]

    def invalidate_regions(self, name: str) -> None:
        self.invalidated.append(name)

    def refresh_boot(self, name: str, text: str) -> None:
        self.refreshed.append((name, text))


async def test_a_kill_or_launch_forgets_that_manifests_regions_and_the_context(isolated_env):
    h = build()
    h.rig.context.set("test_app", "confirm")
    regions = Regions()
    _on_gdb_event(h.rig.console, regions, h.gate.link, "process_changing", "testapp")  # type: ignore[arg-type]
    assert regions.invalidated == ["testapp"] and not h.gate.link.due
    assert h.rig.context.current().name == "unknown"  # SR-4: a process change drops the context too


async def test_a_lost_link_forgets_every_region_drops_the_context_and_owes_a_health_check(isolated_env):
    h = build()
    h.rig.context.set("home", "confirm")
    regions = Regions()
    _on_gdb_event(h.rig.console, regions, h.gate.link, "link_lost", "")  # type: ignore[arg-type]
    assert regions.invalidated == ["testapp", "other"] and h.rig.context.current().name == "unknown"
    assert h.rig.run.entries[-1] == {"event": "link_lost", "console": False}
    text = await h.text("n3ds_t_press")
    assert text.startswith("REFUSED health_due") and h.rig.guard.plays == [], text


async def test_an_ok_health_tool_clears_the_debt(isolated_env):
    from threeds_mcp.server.deadlines import input_budget
    from threeds_mcp.server.results import ok
    from threeds_mcp.server.spec import Kind, ToolSpec
    from tests.server_helpers import PRESS, console_specs

    async def n3ds_ir_health(session):
        await session.play(PRESS)
        return ok("seen")

    h = build(specs=[*console_specs(), ToolSpec("n3ds_ir_health", n3ds_ir_health, Kind.CONSOLE, "h", input_budget(100))])
    h.gate.link.lost("test")
    assert (await h.text("n3ds_t_press")).startswith("REFUSED health_due")
    assert (await h.text("n3ds_ir_health")).startswith("OK")
    assert (await h.text("n3ds_t_press")).startswith("OK") and h.gate.link.due == ""


async def test_the_gdb_client_reports_a_reboot_and_every_boot_read(isolated_env):
    events: list[tuple[str, str]] = []
    boots: list[str] = []
    async with gdb_rig(state_dir(), on_event=lambda e, n: events.append((e, n)),
                       on_boot=lambda name, text: boots.append(name)) as g:  # fmt: skip
        await g.client.check()
        await g.client.read("0MCPTEST", "g_frame", 4)
        assert boots == ["testapp"]
        await g.stub.drop_connections()
        await anyio.sleep(0.05)
        await g.client.check()
    assert ("link_lost", "") in events


async def test_kill_and_launch_tell_the_wiring_before_the_process_changes(isolated_env):
    events: list[tuple[str, str]] = []
    calibration = gdb_calibration(flags=("gdb_attach", "gdb_kill", "link_launch_app"))
    async with gdb_rig(state_dir(), calibration=calibration, on_event=lambda e, n: events.append((e, n))) as g:
        g.stub.processes = [p for p in g.stub.processes if p.name != "0MCPTEST"]
        await g.client.launch()
        await g.client.kill("0MCPTEST")
    assert events.count(("process_changing", "testapp")) == 2, events
