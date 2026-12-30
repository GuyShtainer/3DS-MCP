"""The real console: every lane's service built and connected (PLAN 3.10).

``build_wiring`` returns the ``Console`` the gate uses, the lane tool specs, the status sections and the
``LinkWatch``. Nothing here sends a packet: the services connect on their first call.

Order matters only where two services need each other: ``SdFiles`` asks GDB for the process list (is the ftpd
FTP server running?) and ``GdbClient`` reads ``boot.txt`` through the files service, so the files service gets
a forwarder that reaches the GDB client once it exists.

Fail-closed choices (WIRING-NOTES, "Wiring decisions"):

* no ``console.toml`` (no host) = inert, with "run setup"; no network service is built at all;
* the record reader is ``run.records()`` (HMAC-verified), never a parse of ``transcript.jsonl``;
* a link loss, a kill and a launch forget the readable regions; every ``boot.txt`` read re-resolves them;
* a link loss drops the context and owes a health check before any other input (``LinkWatch``).
"""

from __future__ import annotations

import contextlib
import functools
import logging
import os
import socket
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any

import anyio.lowlevel
import anyio.to_thread

from threeds_mcp.appprobe.hush import HushWindows
from threeds_mcp.appprobe.service import ProbeService
from threeds_mcp.appprobe.tools import build_probe_tools, effect_of
from threeds_mcp.appprobe.transport_files import FilesTransport, ProbeFailed, RealTime
from threeds_mcp.appprobe.transport_memory import MemoryTransport
from threeds_mcp.calibration import Calibration, load_console_calibration
from threeds_mcp.config import (
    DISARM_FAILED_FILE,
    console_state_dir,
    ENV_FTP_PORT,
    ENV_GDB_PORT,
    ENV_VFILE_PORT,
    ConfigError,
    config_dir,
    loopback_port,
    profiles_dir,
    read_app_close,
    resolve_host,
    state_dir,
)
from threeds_mcp.fence.proof import HookFence
from threeds_mcp.files import SdFiles, build_file_tools, cardtag
from threeds_mcp.files.grants import GrantLog, build_grant_tools
from threeds_mcp.appprobe.transport_link import LinkProbeFiles
from threeds_mcp.link import lannet
from threeds_mcp.server import presence
from threeds_mcp.files.tools import LinkFiles, build_link_file_tools, build_save_copy_tool
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.files.treetools import build_tree_tools
from threeds_mcp.files.ftpls import FTPD_PORT
from threeds_mcp.files.records import run_record_reader
from threeds_mcp.files import vfile
from threeds_mcp.files.vfile import VFILE_PORT
from threeds_mcp.gdb import GDB_PORT, GdbClient, build_gdb_tools
from threeds_mcp.gdb.hang import HangDeps, SourceFailed, SourceUnavailable
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.tools import catch_end_budget_s, end_catch_forced
from threeds_mcp.gdb.breaks import WatchBook, build_break_tools
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.gdb.debugview import DebugSource
from threeds_mcp.gdb.comeback import build_comeback_tools
from threeds_mcp.gdb.inspect import build_inspect_tools
from threeds_mcp.gdb.waitvalue import build_wait_value_tool
from threeds_mcp.gdb.symprovider import make_symbolize_provider
from threeds_mcp.input import input_specs
from threeds_mcp.input.holds import build_hold_tools, link_picture
from threeds_mcp.install.confirm import InstallConfirms
from threeds_mcp.server import lastwrite
from threeds_mcp.server.ftprun import FtpRunner
from threeds_mcp.gdb.hostfence import HostFence, is_host
from threeds_mcp.install.hbldr_route import HbldrRoute, HostRunState
from threeds_mcp.install.hbput import LinkHbFiles
from threeds_mcp.install import scan as c10_scan
from threeds_mcp.install.hbtools import build_hb_tools, repo_of
from threeds_mcp.install.link_launch import build_link_hooks
from threeds_mcp.install.link_tools import TitleManifest, build_link_title_tools
from threeds_mcp.install.tools import build_install_tools
from threeds_mcp.manifests import ManifestRegistry, build_manifest_tools, default_recipes_dir
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.netfix.api import NetStop
from threeds_mcp.netfix.host import FixtureHost
from threeds_mcp.netfix.tools import build_netfix_tools, stop_async
from threeds_mcp.run import ClockStore, RecordError, RunStore
from threeds_mcp.link.armctl import release_link_armed_bits
from threeds_mcp.link.client import ResultKind, default_link_target
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.link.livefiles import FOLDER_NAME
from threeds_mcp.link.streamhub import StreamHub
from threeds_mcp.recipes.emu_bind import EmuBinding
from threeds_mcp.recipes.emu_tool import build_emu_tools
from threeds_mcp.screens import Screens, build_screen_specs
from threeds_mcp.server.results import Reason, Refused, ToolResult, ok, refused
from threeds_mcp.appprobe.sound_source import LinkSoundSource
from threeds_mcp.screens.audio import build_audio_tools
from threeds_mcp.screens.consent import build_consent_tools
from threeds_mcp.screens.stimuli import build_stimuli_tools
from threeds_mcp.screens.streamtools import build_stream_specs
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.facade import Console, DirectNeutral, ProcessInfo, RunFacade
from threeds_mcp.server.latchfiles import NET_FIX_CLASS, ONE_CONSOLE_ID
from threeds_mcp.server.linkarm import ArmLink
from threeds_mcp.server.linkrun import FILE_MARGIN_S, GrantView, LinkRunner, render
from threeds_mcp.install.kit_guard import KIT_TITLE_ID, load_reviewed
from threeds_mcp.kit.client import KitClient
from threeds_mcp.kit.tools import RunDeps, build_kit_tools
from threeds_mcp.kit.transport_link import PUT_PATH, LinkKitFiles
from threeds_mcp.server import switches
from threeds_mcp.reset_to import JOB_POLL_S, ResetDeps, build_reset_tool
from threeds_mcp.server.linktools import build_link_tools, caught_refusal
from threeds_mcp.server.poweroff import build_power_watch
from threeds_mcp.server.releaserecord import build_release_watch
from threeds_mcp.server.radiorecord import build_radio_gate, off_in_force
from threeds_mcp.server.linkwatch import LinkWatch
from threeds_mcp.server.routing import FtpLook, RouteTable
from threeds_mcp.server.spec import ToolSpec
from threeds_mcp.server.unbuilt import UnbuiltFiles, UnbuiltGdb
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.standing.log import StandingLog
from threeds_mcp.testapp import source_folder
from threeds_mcp.unattended.installs import InstallPolicy
from threeds_mcp.unattended.oneway import STORE_FOLDER, OneWay
from threeds_mcp.unattended.policy import load_installed
from threeds_mcp.unattended.toolswitch import SwitchBoard

LOG = logging.getLogger("threeds_mcp.server")
SETUP_HINT = "no console.toml: run `python -m threeds_mcp setup --host <console ip>`, then restart the server"


@dataclass
class Wiring:
    """The assembled console and what ``assemble`` needs besides it.

    ``bind_gate`` must be called with the gate once it exists (the run's in-flight count reads it)."""

    console: Console
    link: LinkWatch
    routes: RouteTable | None = None  # the route table (PLAN 9.2); ``refresh`` it once at server start
    specs: list[ToolSpec] = field(default_factory=list)
    extras: list[Callable[[], Mapping[str, Any]]] = field(default_factory=list)
    seen_extras: list[Callable[[presence.Presence | None], Mapping[str, Any]]] = field(default_factory=list)  # sections that depend on the ping
    _gates: list[Any] = field(default_factory=list)
    jobs: TreeJobs = field(default_factory=TreeJobs)  # the folder copies of this server
    # The services behind the specs, for a caller that is not the gate (the Phase 3 sitting script, tools/phase3_rig.py). All None
    # for an inert console (no host).
    files: SdFiles | None = None
    service: ProbeService | None = None
    client: GdbClient | None = None
    memory: MemoryTransport | None = None
    arm_link: ArmLink | None = None  # the link's ARM for the gate (M5-1); None for an inert console
    arming: Any = None  # the one LaunchArming (KIT-PLAN R1.11): every launch and every DISARM goes through it
    runner: LinkRunner | None = None  # its links carry the catch session's STATUS observer (S5, N8)
    symbolize: Any = None  # the catch's frame-hook provider (S4): process name -> hook
    overrides_left: Any = None  # () -> list[str], local state only: what n3ds_run_end reports as still overridden (K9b B-R1)
    effects: EffectLedger | None = None  # R15: the server's one ledger (K18)
    effects_left: Callable[[], list[str]] | None = None  # K18: the ledger's local view for n3ds_run_end (it sends nothing)
    console_id: str = ONE_CONSOLE_ID  # the console this wiring serves (a slot's id)
    emu_binding: Any = None  # K13-BIND: the emulator tool's seams; ``assemble_wiring`` binds its recipe services
    power: Any = None  # ``poweroff.PowerWatch``: this console's power off record
    release: Any = None  # L5: this console's release-pending reader (``releaserecord.ReleaseWatch``)
    radio: Any = None  # the "off until" record's reader for the gate and n3ds_status (WO-3); None: none is looked for
    switches: SwitchBoard | None = None  # which tools the unattended policy lets run
    oneway: OneWay | None = None  # the look before a press under a keeper
    net_host: FixtureHost | None = None  # the network fixture of this console; None for an inert console
    stream_live: Callable[[], bool] | None = None  # True while this server's own stream runs (the live view steps aside)

    def signed_rules(self):  # noqa: ANN201
        """The installed signed rules as this console's gate reads them, or None (no gate yet, or none installed)."""
        return self._gates[0].rules() if self._gates else None

    def bind_gate(self, gate: Any) -> None:
        """Give the run store its in-flight source (``gate.in_flight``) and the gate its view of the folder-copy job (a running
        job counts as busy, and keeps foreground console tools out)."""
        self._gates[:] = [gate]
        gate.release = self.release  # L5: a console on a release is REFUSED released before any packet
        gate.power = self.power  # a console switched off on purpose is REFUSED powered_off
        gate.radio = self.radio  # WO-3: a console tool meets the record of a Wi-Fi off the Mac asked for
        gate.arm_link = self.arm_link  # M5-1: the link's ARM for check 7 and the first play (None: no host, nothing to send to)
        gate.switches = self.switches  # the unattended policy's switches (None: refused while unattended)
        gate.oneway = self.oneway  # the one-way screens under a keeper (None: refused while unattended)
        gate.disarm = partial(self.shutdown_disarm, at="release")  # a lock let go under a keeper leaves the console not armed

        def renew() -> None:
            """What was kept of the console while another session may have restarted it."""
            if self.routes is not None:
                self.routes.renew()  # the STATUS, the grant view, the probe's link
            if self.client is not None:
                self.client.renew()  # the debugger's connection, at its next use
            if self.files is not None:
                self.files.close()  # the vFile connection; the next call connects again

        gate.renew = renew
        if self.stream_live is not None:
            gate.view_probe = self.stream_live
        gate.set_job_probe(lambda: running.job_id if (running := self.jobs.running()) is not None else None)
        if self.net_host is not None:
            gate.add_latch_listener(self._stop_net_on_latch)
        if self.client is not None:
            self._configure_catch(gate)

    def _configure_catch(self, gate: Any) -> None:
        """Give the client what a catch run needs (KIT-PLAN R1.4): the durable latch, the lock's touch and the link-loss hook."""
        from threeds_mcp.gdb.client import CatchDeps  # noqa: PLC0415 - gdb imports nothing of the gate; the wiring joins them

        client, watch = self.client, self.link

        arming, runner, run = self.arming, self.runner, getattr(self.console, "run", None)
        if arming is not None:
            arming.load_owed(gate.owed_arm_bits.get(gate.console_id, 0))  # a killed server's arm: the first end after the clear pays it

        def hooks(session: Any) -> list[Callable[[], None]]:
            removers = [watch.subscribe(session.on_link_lost)]
            if runner is not None:  # N8: the link calls from a worker thread; the callback hops to this loop
                removers.append(runner.add_status_observer(session.status_observer(anyio.lowlevel.current_token())))
            return removers

        def run_dir() -> Path | None:
            info = run.current() if run is not None else None
            return Path(info.folder) if info is not None else None

        client.configure_catch(CatchDeps(latch=lambda _cid, reason, text: gate.latch_from_task(_cid, reason, text),
                                         console_id=gate.console_id, touch=gate.lock.touch, hooks=hooks, run_dir=run_dir,
                                         record_dir=gate.directory,
                                         symbolize=self.symbolize,
                                         mark_owed=arming.mark_owed if arming is not None else None,
                                         armed_bits=arming.bits if arming is not None else None))  # fmt: skip
        gate.set_catch_probe(lambda: (live := client.catch_session) is not None and live.ended is None)  # R1.5: the lock is kept while a session is live

    def start_catch(self, spawn: Callable[..., object]) -> None:
        """The server's task group is open: catch runs may start (before this a catch is REFUSED ``catch_unready``)."""
        if self.client is not None:
            self.client.set_spawn(spawn)

    async def shutdown_catch(self) -> None:
        """Server exit, first of all (R1.10): a stopped session latches ``catch_lost_stopped``, a running one is detached. Then
        no new catch can start."""
        if self.client is None:
            return
        session = self.client.catch_session
        try:
            if session is not None:
                await session.shutdown()
        finally:
            self.client.set_spawn(None)

    def job_note(self, job_id: str, cls: str, reason: str, call_id: str) -> None:
        """A job's end line in the run transcript (SPEED S5); raises ``RecordError``."""
        if self._gates:
            self._gates[0].note_job_end(job_id, cls, reason, call_id)

    def job_latched(self) -> str | None:
        """The latch reason as the folder-copy job reads it before each change; with no gate bound it fails closed."""
        return self._gates[0].latch_reason() if self._gates else "no gate is bound"

    def job_latch(self, reason: str, *, cls: str = "other") -> bool | None:
        """A job's UNKNOWN latches through the gate (the same steps as a foreground UNKNOWN), under the latch class ``cls``."""
        if not self._gates:  # no gate to route through: the guard's own pending record still holds the latch
            self.console.guard.latch_pending(self.console_id, reason, cls=cls)
            return None
        return self._gates[0].latch_from_thread(reason, cls=cls)

    def _stop_net_on_latch(self, _reason: str) -> None:
        """The gate's latch listener: a helper thread stops the fixture; nothing here waits."""
        self.net_host.stop_in_background("latch", self.net_unconfirmed)

    def net_unconfirmed(self, detail: str) -> None:
        """Latch for a stop the fixture made by itself that was not confirmed. Runs on the host's helper thread only:
        ``job_latch`` hops onto the event loop, so a call from the loop's own thread would deadlock."""
        self.job_latch(f"{Reason.NET_STOP_UNCONFIRMED.value}: {detail}", cls=NET_FIX_CLASS)

    def net_stop(self, reason: str) -> NetStop | None:
        """The stop of the fixture for a site that is not a tool call (a run's end, a recipe's end, the server's exit), or
        None when no fixture can be up. A start under way counts, and so does ``stop_unconfirmed``: asking again latches again."""
        host = self.net_host
        if host is None or not host.may_be_up:
            return None
        return partial(stop_async, host, self._gates[0], self.console_id, reason)

    def shutdown_jobs(self, wait_s: float = 3.0) -> str | None:
        """Server exit: cancel a running folder copy, wait briefly, and when a change of its is still out record the pending latch
        (a human clears it). Returns the reason it latched, or None. Blocking: call it in a worker thread."""
        stopped = self.jobs.shutdown(wait_s)
        if stopped is None:
            return None
        job, path = stopped
        what = f"{path} was being written" if path else "its own unknown result was being latched"
        if getattr(job, "kind", "") == "title install":  # the record stays only when the latch missed the disk
            reason = f"title install {job.job_id}: the server stopped while {f'{path} was being sent' if path else what}; look at the console's titles"
            if self.job_latch(reason, cls="install") is True:  # on disk: one latch for one event, not one more at each start
                job.drop_record()
            return reason
        reason = f"folder copy {job.job_id}: the server stopped while {what}; the card may hold a half change"
        self.job_latch(reason, cls="link_write")
        return reason

    def shutdown_disarm(self, budget_s: float = 10.0, at: str = "exit") -> str | None:
        """Server exit or a let-go lock with nobody at the window: stop what the link armed (never what a person switched on) on this console,
        within ``budget_s`` seconds. Returns what it did (or why it could not), None when there was nothing to do. An unproven
        ``DISARM`` latches; a FAILED or REFUSED one is logged only. ``at`` names the caller in the texts. Blocking: call it in a worker thread."""
        runner = self.runner
        if runner is None:
            return None
        lk = runner.open_link()
        if lk is None:
            return None
        proven = False
        try:
            lk.set_limit(lk.clock.now() + budget_s)  # the connect and both STATUS reads end with the budget too
            problem, stopped = release_link_armed_bits(lk, budget_s, arm_carried=runner.arm_carried)
            proven = problem is None
        finally:
            if not proven:  # the lock is emptied all the same: this keeps the switch-off owed (housekeeping.py)
                with contextlib.suppress(OSError):
                    (console_state_dir(self.console_id) / DISARM_FAILED_FILE).touch(mode=0o600)
            if proven:
                runner.routes.note_status(lk.last_status)  # else a play soon after still reads "input is on" and sends no ARM
            else:
                runner.routes.forget_recent()  # the same, when no STATUS after the DISARM says what is on
            lk.close()
        if problem is None:
            return f"what the link armed was stopped (DISARM bits {stopped})" if stopped else None
        text = f"{problem.code}: {problem.message}"
        if problem.kind is ResultKind.UNKNOWN:
            reason = f"{at}: DISARM could not be proven: {text}"
            self.job_latch(reason)
            return reason
        LOG.warning("console %s: %s DISARM %s: %s", self.console_id, at, problem.kind.name, text)
        return f"{at} DISARM not done: {text}"

    def in_flight(self) -> int:
        """The gate's count of console calls; raises ``LookupError`` before ``bind_gate`` (RunStore: PASS refused)."""
        if not self._gates:
            raise LookupError("no gate yet")
        counted = int(self._gates[0].in_flight)
        counted = max(0, counted - max(0, int(getattr(self.emu_binding, "outer_calls", 0) or 0)))  # the emulator tool's own outer call, while it writes its end line
        return counted + (1 if self.jobs.running() is not None else 0)  # a folder copy is a console call in flight

    async def presence(self) -> presence.Presence:
        """Ping this console now and read what is remembered of its module (``n3ds_status``)."""
        return await presence.look(None if self.routes is None else self.routes.lan_host, self.routes)

    def status_extras(self, seen: presence.Presence | None = None) -> dict[str, Any]:
        """Every section the lanes add to ``n3ds_status``; one failing section is reported, never raised. ``seen`` is what
        ``presence`` just found, so the ``route`` section says the same."""
        data: dict[str, Any] = {"link": self.link.describe()}
        route = [] if self.routes is None else [lambda: {"route": self.routes.describe(seen)}]
        aged = [lambda add=add: add(seen) for add in self.seen_extras]
        for extra in [*route, *aged, *self.extras]:
            try:
                data.update(extra())
            except Exception as exc:  # noqa: BLE001 - status must answer even when one section is broken
                LOG.exception("status section failed")
                data.setdefault("status_errors", []).append(f"{type(exc).__name__}: {exc}")
        return data


def _catch_status(client: GdbClient, arming: Any, seen: presence.Presence | None = None) -> dict[str, Any]:
    """``n3ds_status``'s catch section: the session's line (running since / STOPPED on / ended) and a debugger the link left on.
    A console that gives no answer now (``seen``) makes a live session's line last known, with the age of what was last heard."""
    session = client.catch_session
    data: dict[str, Any] = {}
    if session is not None:
        line = session.status_line()
        if seen is not None and seen.on_network is False and session.ended is None:
            line = (f"catch: {session.name} last known {line.removeprefix(f'catch: {session.name} ')}, last heard "
                    f"{presence.age_words(session.heard_age_s())} ago; the console gives no answer now")
        data["catch"] = line
    note = arming.describe()
    if note is not None:
        data["catch_arming"] = note
    return data


class _GdbProcesses:
    """What ``SdFiles`` needs from GDB (the process list), forwarded to the client once it exists."""

    def __init__(self) -> None:
        self.client: GdbClient | None = None

    async def processes(self) -> list[ProcessInfo]:
        if self.client is None:
            raise RuntimeError("the GDB client is not wired yet")
        return await self.client.processes()


def _port_connector(port: int, *, nodelay: bool = False) -> Callable[[str, int, float], socket.socket]:
    """A vFile connector that dials ``port`` instead of the one asked for (the loopback test hook). ``nodelay`` is the
    ``vfile_nodelay`` flag: it sets ``TCP_NODELAY`` on each connection (``vfile.tcp_connector``)."""
    return vfile.tcp_connector(nodelay=nodelay, port=port)


def _resolve_host(console_id: str = ONE_CONSOLE_ID) -> tuple[str | None, str]:
    try:
        return resolve_host(None, console_id), ""
    except ConfigError as exc:
        return None, f"{SETUP_HINT} ({exc})"


def build_wiring(
    guard: AsyncGuard | None = None,
    *,
    neutral: DirectNeutral,
    calibration: Calibration | None = None,
    directory: Path | None = None,
    run: RunFacade | None = None,
    transport_factory: Callable[[SdFiles, Calibration, RealTime], FilesTransport] | None = None,
    console_id: str = ONE_CONSOLE_ID,
    fence: HookFence | None = None,
    inert_reason: str | None = None,
) -> Wiring:
    """Build the real console. ``neutral`` is the direct UDP path. Without a host the console is inert.

    ``run`` replaces the run store (the sitting script owns its run and hands the services a forwarder to it); and
    ``transport_factory`` builds the probe service's transport (the script's ``RecordingTransport``). Both default to the server's own."""
    where = directory or console_state_dir(console_id)  # ``n1``: today's state folder; any other id: its own folder (MULTI-CONSOLE 2.1)
    loaded = calibration or load_console_calibration(console_id)  # per console: an id but n1 without a file runs on defaults, flags off
    host, host_problem = _resolve_host(console_id)
    if inert_reason is not None:  # a console the set audit barred (CONSOLE_HOST_DUPLICATE, KEY_SHARED): no host, so nothing is sent to it
        host, host_problem = None, inert_reason
    if host is None and not loaded.inert:
        loaded = loaded.as_inert(host_problem)
    console_ref: list[Console] = []

    def live_calibration() -> Calibration:
        return console_ref[0].calibration if console_ref else loaded  # type: ignore[return-value]

    clock = ClockStore(where, max_age_s=lambda: live_calibration().param("clock_max_age_min") * 60.0)
    link = LinkWatch()
    wiring = Wiring(console=None, link=link, console_id=console_id)  # type: ignore[arg-type]  # set below
    routes = RouteTable(_detector(host, console_id), time.monotonic, lan_host=host,
                        lan_check=lannet.local_network_blocked if host else None)  # HF-R1: no_route names Local Network
    wiring.routes = routes
    wiring.radio = build_radio_gate(routes, lambda: where)
    wiring.release = build_release_watch(routes, console_id, lambda: where)
    wiring.power = build_power_watch(console_id, lambda: where, routes)
    # An ELF placed in <state>/elf/ wins over the repo's own build in testapp/ (searched in this order).
    manifests = ManifestRegistry(where, recipes_dir=default_recipes_dir(),
                                 elf_dirs=[where / "elf", default_recipes_dir().parent / "testapp"])  # fmt: skip
    def live_flag_contexts() -> tuple[str, ...]:
        return tuple(live_calibration().flag_list("shot_contexts"))

    def live_inert_keys() -> frozenset[str] | None:
        cal = live_calibration()
        return frozenset(cal.flag_list("menu_inert_keys")) if cal.flag("menu_inert_keys") else None

    def live_frame_ok() -> bool:
        return live_calibration().flag("vrun_under_menu_pauses")

    screens = Screens(shot_contexts=live_flag_contexts, inert_keys=live_inert_keys, new_process_frame_ok=live_frame_ok)
    gdb_ref = _GdbProcesses()

    def luma_version() -> str:
        info = console_ref[0].gdb.last_luma() if console_ref else None
        return info.version if info else ""

    run = run or RunStore(where, clock, inflight=wiring.in_flight, calibration_digest=lambda: live_calibration().digest,
                          luma_version=luma_version)  # fmt: skip
    console = Console(
        guard=guard or AsyncGuard(), gdb=UnbuiltGdb(), files=UnbuiltFiles(), screens=screens, context=screens.context,
        clock=clock, manifests=manifests, run=run, calibration=loaded, fence=fence or HookFence(where), neutral=neutral,
    )  # fmt: skip
    console_ref.append(console)
    wiring.console = console
    wiring.switches = SwitchBoard(lambda: load_installed(today=date.today()),
                                  lambda app: manifest.title_id if (manifest := manifests.get(app)) is not None else None)  # fmt: skip
    wiring.oneway = OneWay(lambda: load_installed(today=date.today()), TemplateStore(where / STORE_FOLDER),
                           recent_title=routes.recent_title)  # fmt: skip
    screens.bind(console)
    wiring.extras.append(lambda: _manifest_status(manifests))
    wiring.extras.append(lambda: {"clock": {"load_problem": clock.load_problem, "save_error": clock.save_error}})
    if host is None:
        wiring.extras.append(lambda: {"host": host_problem})
        return wiring
    bind = getattr(neutral, "bind", None)
    if bind is not None:
        bind(host)  # SR-6: the direct neutral targets the host resolved here, like GDB, vFile and FTP
    with contextlib.suppress(OSError):  # no note: the recovery checks of this console cannot run, which is the safe side
        lastwrite.begin(console_state_dir(console_id))
    grant_view = GrantView()  # the console's GRANT_LIST folders, read at every link connect (PLAN 6.3a)
    runner = LinkRunner(routes, grant_view, link_target=lambda: default_link_target(console_id))
    wiring.arm_link = ArmLink(runner)
    files = SdFiles(
        host, manifests=manifests, run=run, gdb=gdb_ref, calibration=loaded,  # type: ignore[arg-type]
        connect=_vfile_connect(host, nodelay=loaded.flag("vfile_nodelay")),
        record_reader=run_record_reader(run),
    )  # fmt: skip
    link_files = LinkFiles(runner, files.policy, save_check=files.check_saves)  # the Mac's first wall and read list; grants widen the link wall only
    link_files.tag_writer = cardtag.LinkTagWriter(where, lambda: len(consoles.configured_ids()))  # FULL-FTP-PLAN 4.6
    ftp = _ftp_runner(host, console_id, routes, luma_version, where)  # FTP-F2a: this console's FTP road and its look at port 5000
    # Phase 3: the probe service reads the process list through the same forwarder as ``SdFiles`` (the client does not exist
    # yet), and the client hands it the two hooks ``gdb/`` may not import: ``hello_seen`` (a boot file of a probe manifest is
    # read only after a ``hello``) and ``note_processes`` (every osdata read prunes hush entries of pids that are gone).
    probe_files = LinkProbeFiles(runner, files, record=run.record)  # K5: the probe's request/answer files go over the link when it is up
    service = ProbeService(
        files=probe_files, gdb=gdb_ref, manifests=manifests, calibration=loaded, run=run, hush=HushWindows(where, time.time),
        transport=None if transport_factory is None else transport_factory(probe_files, loaded, RealTime()),
    )  # fmt: skip
    client = GdbClient(
        host=host, calibration=loaded, manifests=manifests, files=files, clock=clock, run=run,
        port=loopback_port(ENV_GDB_PORT, host, GDB_PORT),
        on_event=lambda event, name: _on_gdb_event(console, manifests, link, event, name),
        on_boot=lambda name, text: manifests.refresh_boot(name, text),
        hello_seen=service.hello_seen, on_processes=service.note_processes, boot_get=probe_files.get_own,
    )  # fmt: skip
    run_id_of = _run_id_of(run)
    _wire_host_fence(client, run_id_of)
    gdb_ref.client = client
    console.gdb, console.files = client, files
    memory = MemoryTransport(client)
    probe_specs, _probe_prechecks = build_probe_tools(console, service, memory)
    wiring.files, wiring.service, wiring.client, wiring.memory = files, service, client, memory
    wiring.overrides_left = service.overrides_left  # B-R1: n3ds_run_end names the apps still overridden; it sends nothing
    # mcp-358: the newest picture of each screen, for the screens window; per console, in that console's state folder
    stream_hub = StreamHub(lambda: default_link_target(console_id), live_dir=where / FOLDER_NAME)
    wiring.stream_live = lambda: stream_hub.live() is not None
    inputs = input_specs()
    sequence = next(spec for spec in inputs if spec.name == "n3ds_sequence")

    async def play(session: Any, steps: list[dict[str, Any]]) -> Any:
        return await sequence.fn(session, steps=steps)  # n3ds_catch_attach's start action: the same script n3ds_sequence plays

    app_close, app_close_note = read_app_close()  # CLOSE-SWITCH part B: once, at start; off unless console.toml says app_close = true
    link_hooks = build_link_hooks(runner, app_close=app_close, load=lambda: load_installed(today=date.today()))
    wiring.oneway.keep_copy = link_hooks.keep_copy  # full control: an app opened from HOME gets the day's copy at its first press
    arming = LaunchArming(client, link_hooks)  # R1.11: built once; every launcher and every DISARM goes through it
    wiring.arming, wiring.runner = arming, runner
    wiring.symbolize = make_symbolize_provider(client.resolve_target, manifests.crash_symbols, state_dir() / "symcache")
    wiring.seen_extras.append(lambda seen: _catch_status(client, arming, seen))
    if app_close or app_close_note:
        wiring.extras.append(lambda: {"app_close": {"on": app_close, "note": app_close_note}})
    effects = EffectLedger()  # R15: the one ledger of this server; a dead server's open effects are read before any tool is served
    effects.recover_at_start()
    wiring.effects = effects
    wiring.extras.append(effects.status_section)
    wiring.effects_left = lambda: effects.left_on(console_id)
    debug = DebugSource(client.resolve_target, manifests.crash_symbols, config_dir, load_boot=client.read_boot)  # K6: the caught app's ELF and its build-record check
    kit_client = _kit_client(client, manifests, runner, arming, effects, link_files=link_files, wiring=wiring, console_id=console_id)
    hbldr = _hbldr_route(kit_client, client, manifests, arming, run_id_of, link_files, wiring)  # K4b: None (route not_built) without the kit client
    wiring.specs = [
        *inputs,
        *build_hold_tools(client, console.calibration, hush_check=service.check_hush, shot=link_picture),  # AT1b, AT2
        *build_gdb_tools(console, client, hush_check=service.check_hush, link_hooks=link_hooks, arming=arming, play=play,
                        radio_off=lambda: off_in_force(where), hang=_hang_deps(service, screens, lambda: _shot_noise(console))),
        *build_comeback_tools(client, console.calibration, arming, link_hooks, shot=link_picture),
        *build_inspect_tools(client, debug, console.calibration),
        *build_wait_value_tool(client, console.calibration, hush_check=service.check_hush),  # AT3
        *build_break_tools(client, debug, console.calibration, WatchBook(), effects),  # N8: one book per wiring (one client, so one per console)
        *probe_specs,
        *build_file_tools(console, files, link_files=link_files, ftp=ftp, records=where),
        *build_link_file_tools(link_files, console, crash_symbols=manifests.crash_symbols, ftp=ftp),
        *build_tree_tools(link_files, console, jobs=wiring.jobs, latched=wiring.job_latched,
                          on_unknown=functools.partial(wiring.job_latch, cls="link_write"), ftp=ftp, records=where, on_unknown_read=wiring.job_latch),
        *build_grant_tools(runner, grant_view, GrantLog.for_console(console_id), load=lambda: load_installed(today=date.today())),
        build_save_copy_tool(console, files),
        *build_install_tools(lambda app: _title_id_of(manifests, app)),
        *build_link_title_tools(runner, console, manifest_of=lambda app: _title_manifest(manifests, app), confirms=InstallConfirms(where),
                                jobs=wiring.jobs, records=where, latched=wiring.job_latched,  # SPEED S5: a direct install is a job
                                on_unknown=functools.partial(wiring.job_latch, cls="install"), note_end=wiring.job_note,
                                policy=InstallPolicy(lambda: load_installed(today=date.today()), StandingLog(where / "unattended-installs.log"))),
        *build_hb_tools(console, host_of=_console_host, runner=runner, link_files=link_files, hbldr=hbldr, saves=files,
                        log=GrantLog.for_console(console_id)),
        *build_screen_specs(screens, console, routes=routes, stream=stream_hub),
        *build_audio_tools(console, sound_source=LinkSoundSource(service, probe_files, runner), console_id=console_id),  # K14: no production ndsp reader yet (dry_reader=None); mcp-336: the link input
        *build_consent_tools(console),  # K15
        *build_stimuli_tools(console, console_id=console_id),  # K15
        *build_link_tools(routes, catch_client=lambda: console.gdb, radio_directory=lambda: where, release=wiring.release, power=wiring.power,
                          end_catch=lambda session: end_catch_forced(client, arming, session),
                          end_catch_budget_s=lambda: catch_end_budget_s(console.calibration, link_hooks), jobs=wiring.jobs,
                          rules=wiring.signed_rules, console_id=console_id),
        *build_stream_specs(stream_hub, routes, record_root=lambda: _record_root(console)),
        *build_manifest_tools(manifests),
    ]
    wiring.net_host = FixtureHost(note=partial(_net_note, console))
    wiring.specs.extend(build_netfix_tools(console, wiring.net_host, latch_reason=wiring.job_latched,  # the gate's, once bound
                                           on_unconfirmed=wiring.net_unconfirmed, console_ip=_console_host, state_dir=state_dir()))
    wiring.specs.append(build_reset_tool(_reset_deps(wiring.specs, client, wiring.jobs, grant_view, link_files, manifests, arming=arming, link_hooks=link_hooks, calibration=console.calibration,
                                                  save_wall=partial(_save_wall, wiring, console_id, manifests))))  # K12
    wiring.specs.extend(build_kit_tools(kit_client, _run_deps(kit_client, console, client, manifests, arming, effects, screens, link_hooks, console_id)))  # K10, K11: kit_absent unless the kit manifest and a reviewed hash exist
    runs_root = lambda: getattr(console.run, "runs_root", None) or state_dir() / "runs"  # noqa: E731
    binding = EmuBinding(runs_root=runs_root, environ=os.environ, noise=lambda: _shot_noise(console), workdir=lambda: state_dir() / "emu-jobs")
    wiring.emu_binding = binding  # bound to the recipe services in assemble_wiring (they need the registry)
    wiring.specs.extend(build_emu_tools(runs_root=runs_root, seams=binding.seams(), harness_factory=binding.harness_factory(),
                                        ring_where=binding.ring_where, hardware_ring=binding.hardware_ring,
                                        calibrated_noise=binding.calibrated_noise))  # K13-BIND: the seams are bound
    wiring.extras.append(lambda: _files_status(files))
    return wiring


def _net_note(console: Console, entry: Mapping[str, Any]) -> None:
    """The network fixture's own transcript line, from its helper thread (``RunStore.record`` locks). It never raises."""
    try:
        console.run.record(dict(entry))
    except Exception as exc:  # noqa: BLE001 - a line that cannot be written must not keep the fixture up
        LOG.error("could not record the netfix line: %s", type(exc).__name__)


def _run_id_of(run: Any) -> Callable[[], str | None]:
    """The open run's id (its folder name, which carries the start time), or None: the one source of ``run_dir``."""
    def run_id() -> str | None:
        info = run.current() if run is not None else None
        return None if info is None else Path(info.folder).name

    return run_id


def _wire_host_fence(client: GdbClient, run_id_of: Callable[[], str | None]) -> HostFence:
    """K4b: the one fence of the homebrew host (inert until it has the run id); the hbldr route opens the very same object."""
    client.host_fence = HostFence(run_id_of)
    return client.host_fence


def _hbldr_route(kit: KitClient | None, client: GdbClient, manifests: ManifestRegistry, arming: Any, run_id_of: Callable[[], str | None],
                 link_files: LinkFiles, wiring: Any) -> HbldrRoute | None:
    """K4b: route ``hbldr`` of ``n3ds_3dsx_run``. None (the route answers ``not_built``) while the kit client does not exist."""
    if kit is None:
        return None

    def host() -> Any | None:
        found = [m for m in (manifests.get(name) for name in manifests.names()) if m is not None and is_host(m)]
        return found[0] if len(found) == 1 else None  # none or more than one accepted host: the route refuses

    files = LinkHbFiles(link_files, wiring.jobs, stage_dir=lambda: _hb_stage_dir(), latched=wiring.job_latched, on_unknown=functools.partial(wiring.job_latch, cls="link_write"))
    return HbldrRoute(kit=kit, files=files, arming=arming, fence=client.host_fence, host=host, processes=client.processes,
                      state=HostRunState(run_id_of))


def _hb_stage_dir() -> Path:
    folder = state_dir() / "hb-stage"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _kit_client(client: GdbClient, manifests: ManifestRegistry, runner: LinkRunner, arming: Any, effects: EffectLedger, *,
                link_files: LinkFiles | None = None, wiring: Any = None, console_id: str = ONE_CONSOLE_ID) -> KitClient | None:
    """K10: the real kit client, or None (every kit tool is then REFUSED ``kit_absent``) unless the kit manifest (title ``KIT_TITLE_ID``)
    is registered and ``REVIEWED-HASHES.txt`` holds at least one reviewed hash."""
    from threeds_mcp.gdb.catch import catch_guard  # noqa: PLC0415

    if KIT_TITLE_ID is None or not load_reviewed():
        return None
    kit = next((m for m in (manifests.get(name) for name in manifests.names()) if m is not None and _same_title(m.title_id, KIT_TITLE_ID)), None)
    if kit is None:
        return None
    put = None
    if link_files is not None and wiring is not None:  # K11: the plugin and mod files go through the hbldr route's put seam, with the kit's own name wall
        put = LinkHbFiles(link_files, wiring.jobs, stage_dir=lambda: _hb_stage_dir(), latched=wiring.job_latched, on_unknown=functools.partial(wiring.job_latch, cls="link_write"),
                          allowed=PUT_PATH, where="the kit's plugins/ and mods/ folders", tool="kit")
    return KitClient(console_id, state_dir(), LinkKitFiles(runner, put), processes=client.processes, arming=arming, manifest=kit,
                     effects=effects, catch_live=lambda: catch_guard(client) is not None)


def _run_deps(kit: KitClient | None, console: Any, client: GdbClient, manifests: ManifestRegistry, arming: Any, effects: EffectLedger,
              screens: Any, link_hooks: Any, console_id: str) -> RunDeps | None:
    """K11: every seam of ``RunDeps`` set (None without the kit client: the run tools then answer ``kit_absent``).

    ``faulted`` is the safe default ``lambda t: False``: K19 (the fault state of a caught title) is not merged, and ``catch_live`` is
    tested first by the run tools, so a title stopped on a fault under this server's catch is already refused as ``catch_live``.
    ``owned`` is the console's own list through the link (``link_hooks.owned``, the call the launch tool makes): a title it does not
    list, or a list that cannot be read, is not owned and a ``code.ips`` is then refused ``kit_refused``."""
    if kit is None:
        return None
    from threeds_mcp.gdb.catch import catch_guard  # noqa: PLC0415

    def vet(path: Path) -> c10_scan.Vetted:
        repo = repo_of(console, path, config_dir())
        if repo is None:
            raise c10_scan.Untracked("no manifest project names a repo that holds this file")
        return c10_scan.vet(path, repo)

    def run_dir() -> Path | None:
        info = console.run.current() if console.run is not None else None  # the open run's folder, as the catch's run_dir reads it
        return Path(info.folder) if info is not None else None

    async def shot(session: Any) -> dict[str, Any]:
        got = await screens.shot(session, "top")
        return {"status": got.status, "paths": dict(got.paths)}

    return RunDeps(manifests, arming, console_id, effects, vet=vet, owned=link_hooks.owned,
                   guard_of=lambda session: getattr(session.console, "guard", None), log=GrantLog.for_console(console_id),
                   catch_live=lambda: catch_guard(client) is not None, faulted=lambda title: False, run_dir=run_dir,
                   kill=arming.kill, shot=shot)


def _same_title(text: str, wanted: int) -> bool:
    try:
        return int(text, 16) == wanted
    except ValueError:
        return False


def _save_wall(wiring: Wiring, console_id: str, manifests: ManifestRegistry, tool: str,
               args: Mapping[str, Any]) -> ToolResult | None:
    """A save write inside another tool's body passes the ``saves`` switch and, under a keeper, the rules' own check, as
    the same tool would when the agent calls it (TOGGLES-PLAN 10)."""
    refusal = switches.require_save_write(tool, args, manifests)
    state = switches.CURRENT.get()
    if refusal is None and state is not None and state.unattended and wiring.switches is not None:
        refusal = wiring.switches.check_save_write(console_id, tool, args)
    return None if refusal is None else refused(refusal.reason, refusal.text)


def _reset_deps(specs: list[ToolSpec], client: GdbClient, jobs: TreeJobs, grants: GrantView, link_files: LinkFiles,
                manifests: ManifestRegistry, *, ops_of: Callable[[Any], Any] = FsOps, arming: Any = None, link_hooks: Any = None,
                calibration: Any = None, save_wall: Callable[[str, Mapping[str, Any]], ToolResult | None] | None = None) -> ResetDeps:
    """K12: ``n3ds_reset_to`` calls the tools already built (each keeps its own gate rules); the kit's save part is None until K10."""
    import anyio  # noqa: PLC0415

    from threeds_mcp.gdb.catch import catch_guard  # noqa: PLC0415

    fn = {spec.name: spec.fn for spec in specs}

    async def is_running(app: str) -> bool:
        name = client.resolve_target(app).process_name
        return any(process_key(p.name) == process_key(name) for p in await client.processes())

    async def wait_job(job_id: str) -> tuple[str, str]:
        if not job_id:  # N10: jobs.get(None) answers the newest job, which is not this copy's
            return "unknown", "the folder copy gave no job id"
        while (job := jobs.get(job_id)) is not None and (snap := job.snapshot())["state"] == "running":
            await anyio.sleep(JOB_POLL_S)
        if job is None:
            return "unknown", "the folder copy is not in this server's list"
        return snap["state"], str(snap["message"] or "")

    async def ls(session: Any, path: str) -> ToolResult:
        """S5: list a folder the way ``remove_tree`` does, with the delete wall (a granted folder is write-only for n3ds_ls's read list)."""
        target = link_files.path(path)
        decision = await link_files.runner.decide("n3ds_reset_to", link_only=True)

        def call(lk: Any, budget_s: float) -> Any:
            refusal = link_files.wall("delete", f"{target.rstrip('/')}/x", None, link_files.runner.grants.folders)
            return refusal if refusal is not None else ops_of(lk).list(target, budget_s)

        def done(settled: Any) -> ToolResult:
            if settled.kind is not ResultKind.OK:
                return render(settled, f"ls {path}")
            rows = [{"name": e.name, "size": e.size, "is_dir": e.is_dir, "mtime": e.mtime} for e in settled.value]
            return ok(f"{len(rows)} entries in {path}", entries=rows, seen=len(rows), route="link")

        return await link_files.runner.run(session, "n3ds_reset_to", f"ls {path}", call, decision=decision, render_with=done, margin_s=FILE_MARGIN_S)

    async def tree_put(session: Any, local: str, path: str) -> ToolResult:
        args = {"local": local, "path": path}
        if save_wall is not None and (no := save_wall("n3ds_tree_put", args)) is not None:
            return no
        return await fn["n3ds_tree_put"](session, local, path, route="link", replace="yes")

    async def rm(session: Any, path: str, recursive: bool) -> ToolResult:
        if save_wall is not None and (no := save_wall("n3ds_rm", {"path": path, "recursive": recursive})) is not None:
            return no
        return await fn["n3ds_rm"](session, path, recursive)

    async def reboot(session: Any, force: bool) -> ToolResult:
        if force and (no := switches.require_current("restart_open")) is not None:  # the profile's forced restart
            return refused(no.reason, no.text)
        return await fn["n3ds_reboot"](session, force)

    def install_key(app: str) -> str:
        """S1: the title id (hex, from the manifest) and the console's address; the app's name when there is no title id."""
        tid = _title_id_of(manifests, app)
        return f"{app}|{tid:016x}|{_console_host() or ''}" if tid is not None else f"{app}||{_console_host() or ''}"

    return ResetDeps(
        catch_held=lambda: None if (held := catch_guard(client)) is None else caught_refusal(held, "set reboot_first in the profile to end it first"),
        end_catch=None if arming is None else (lambda session: end_catch_forced(client, arming, session)),
        catch_end_budget_s=lambda: 0.0 if calibration is None else catch_end_budget_s(calibration, link_hooks),
        is_running=is_running, install_key=install_key,
        reboot=reboot,
        install=lambda session, path, app, apps_closed: fn["n3ds_title_install"](session, path, app, apps_closed=apps_closed),
        tree_put=tree_put,
        wait_job=wait_job,
        ls=ls,
        rm=rm,
        launch=lambda session, app, catch: fn["n3ds_launch"](session, app, catch),
        time_offset=lambda session, app, ms: fn["n3ds_probe_override"](session, app, {"time_offset_ms": ms}),
        granted=lambda: grants.folders, save=None,  # K10 sets save; until then the save part is REFUSED kit_absent
        profiles_dir=profiles_dir, state_dir=state_dir,
    )  # fmt: skip


def _shot_noise(console: Any) -> float | None:
    """The calibration's ``shot_noise`` (what ``n3ds_run_diff`` uses), or ``None`` while HK1 has not measured it."""
    try:
        return float(console.calibration.param("shot_noise"))
    except Exception:  # noqa: BLE001 - a calibration without the value means "not measured yet"
        return None


def _hang_deps(
    service: ProbeService,
    screens: Screens,
    shot_noise: Callable[[], float | None] = lambda: None,
    link_target: Callable[[], Any] | None = None,
) -> HangDeps:
    """The hang check's sources (K3): the probe's counters and the top screen's shot. The probe's own refusals mean "no probe here"
    (nothing was sent); a probe failure after a send is the tool's FAILED. No stream is wired: ``source="stream"`` is refused.
    The shot goes over the link when a link target exists (no verified context, no clock); the stock Rosalina-menu macro only
    when no frame was sent over the link."""
    from threeds_mcp.link import client as link_client  # noqa: PLC0415 - here: link.convert imports screens.image (import cycle)
    from threeds_mcp.link.frames import SCREEN_TOP  # noqa: PLC0415

    unsent = (link_client.LinkNotPaired, link_client.LinkUnreachable, link_client.LinkInert, link_client.LinkBadKey, link_client.LinkUnsupported)

    async def counters(session: Any, name: str) -> dict[str, Any]:
        try:
            service.precheck("counters", name)
            return await service.counters(name, effect_of(session))
        except Refused as exc:
            if exc.reason is Reason.PROBE_HUSHED:  # S1: a hush window is a refusal of the whole check (no halt in it), never a fall-through to shots
                raise
            raise SourceUnavailable(str(exc)) from None
        except ProbeFailed as exc:
            raise SourceFailed(exc.reason, exc.text) from None

    def link_top() -> bytes | None:
        """One exact top-screen PNG over the link, or None when no frame was sent (the stock route may then be tried)."""
        from threeds_mcp.screens.image import encode_png  # noqa: PLC0415

        try:
            target = (link_target or link_client.default_link_target)()
        except Exception:  # noqa: BLE001 - an unreadable config means "no link target here": nothing was sent
            return None
        if target is None:
            return None
        try:
            with link_client.LinkClient(target.host, target.port, target.key) as link:
                pixels = link.shot_exact(SCREEN_TOP).pixels.get("top")
        except unsent:
            return None
        except link_client.LinkError as exc:
            raise SourceFailed(Reason.INTERNAL, f"the link screenshot for the hang check failed: {exc}") from None
        if pixels is None:
            raise SourceFailed(Reason.INTERNAL, "the link screenshot for the hang check had no top picture")
        return encode_png(pixels)

    route = {"last": ""}

    async def shot(session: Any) -> bytes:
        route["last"] = ""
        png = await anyio.to_thread.run_sync(link_top)
        if png is not None:
            route["last"] = "link"
            return png
        got = await screens.shot(session, "top")
        if got.status != "ok" or "top" not in got.images:
            reason = Reason.CANCELLED if got.status == "cancelled" else Reason.INTERNAL if got.status in {"pull_failed", "png_failed"} else Reason.PLAY_FAILED
            raise SourceFailed(reason, f"the screenshot for the hang check failed: {got.status} {got.note}".strip())  # N2: n3ds_screen's own mapping
        return got.images["top"]

    def shot_deadline_s() -> float:
        return max(link_client.SHOT_DEADLINE_S, screens.shot_budget().deadline_s)

    return HangDeps(counters=counters, shot=shot, noise=shot_noise, shot_deadline_s=shot_deadline_s, shot_route=lambda: route["last"])


def _console_host() -> str | None:
    """The console's address from console.toml for the 3dsx sender, or None when the file is unusable."""
    from threeds_mcp.config import ConfigError, read_console_config  # noqa: PLC0415

    try:
        return read_console_config().host
    except ConfigError:
        return None


def _ftp_runner(host: str, console_id: str, routes: RouteTable, luma_version: Callable[[], str], state: Path) -> FtpRunner:
    """The FTP road of one console (FTP-PLAN 3.4, 3.1, 4.7): host, the FTP port (``THREEDS_MCP_FTP_PORT`` on a loopback host), the look's
    memory, and the two words the table of 3.1 needs: whether this Mac holds a link key for the console, and how many consoles are
    configured. The login is read by the client from the console's settings (``login="config"``)."""
    from threeds_mcp import consoles  # noqa: PLC0415
    from threeds_mcp.config import ENV_FTP_PORT, loopback_port, read_rosalina_key  # noqa: PLC0415
    from threeds_mcp.install.push import push_open  # noqa: PLC0415

    port = loopback_port(ENV_FTP_PORT, host, FTPD_PORT)

    def holds_key() -> bool:
        try:
            return read_rosalina_key(console_id) is not None
        except (OSError, ConfigError, ValueError):
            return False  # an unreadable key file is "no key" here, as in ``_detector``

    def answers() -> object:  # what the look's silent listener waits for: the link's or the debugger's answer changing
        found = routes.detection
        return (None if found is None else (found.route, found.code), bool(luma_version()))

    look = FtpLook(time.monotonic, answers=answers, pushing=lambda: push_open(host, port))
    def other_tags() -> list[Path]:
        return [console_state_dir(other) for other in consoles.configured_ids() if other != console_id]

    return FtpRunner(host, port, look, routes, holds_key=holds_key, consoles=lambda: len(consoles.configured_ids()), console_id=console_id,
                     tag_dir=state, other_tag_dirs=other_tags)


def _detector(host: str | None, console_id: str = ONE_CONSOLE_ID) -> Callable[[], Any] | None:
    """The route table's detector: HELLO (and AUTH, when a key is stored) at the console. None without a host."""
    if host is None:
        return None

    def detect_now() -> Any:
        from threeds_mcp.config import ENV_LINK_PORT, loopback_port, read_rosalina_key  # noqa: PLC0415
        from threeds_mcp.link import client as link  # noqa: PLC0415
        from threeds_mcp.link.detect import detect  # noqa: PLC0415

        try:
            key = read_rosalina_key(console_id)
        except (OSError, ConfigError, ValueError):
            key = None  # an unreadable key is "no key" here; pairing and the tools say more
        return detect(host, loopback_port(ENV_LINK_PORT, host, link.DEFAULT_PORT), key)

    return detect_now


def _title_id_of(manifests: ManifestRegistry, app: str) -> int | None:
    """The accepted manifest's title ID as an integer, or None (no such manifest, or a title ID that is not hex)."""
    manifest = manifests.get(app)
    if manifest is None:
        return None
    try:
        return int(manifest.title_id, 16)
    except ValueError:
        return None


def _title_manifest(manifests: ManifestRegistry, app: str) -> TitleManifest | None:
    """What the link install needs of the accepted manifest ``app``, or None."""
    tid, manifest, digest = _title_id_of(manifests, app), manifests.get(app), manifests.widening_digest(app)
    if tid is None or manifest is None or digest is None:
        return None
    return TitleManifest(app, tid, manifest.install_proof, digest, manifest.save_size, source_folder(manifest.title_id, manifest.repo))


def _vfile_connect(host: str, *, nodelay: bool = False) -> Callable[[str, int, float], socket.socket] | None:
    port = loopback_port(ENV_VFILE_PORT, host, VFILE_PORT)
    return None if port == VFILE_PORT else _port_connector(port, nodelay=nodelay)


def _on_gdb_event(console: Console, manifests: ManifestRegistry, link: LinkWatch, event: str, name: str) -> None:
    """The GDB client's events. A kill or launch forgets that manifest's regions and the context; a lost link forgets every
    manifest's regions, drops the context, owes a health check and writes one transcript line (best effort).
    A kill or launch also drops the context, whatever the call's result class (SR-4)."""
    if event == "process_changing":
        manifests.invalidate_regions(name)
        console.context.invalidate()  # a different process may be in front: no input rule may keep the old context
        return
    if event != "link_lost":
        LOG.error("unknown GDB event %r", event)
        return
    for each in manifests.names():
        manifests.invalidate_regions(each)
    console.context.invalidate()
    link.lost("the GDB link was lost (the console may have rebooted)")
    try:
        console.run.record({"event": "link_lost", "console": False})
    except (RecordError, OSError) as exc:  # an informational line: the health check owed above is the safety
        LOG.error("could not record the link loss: %r", exc)


def _manifest_status(manifests: ManifestRegistry) -> dict[str, Any]:
    manifests.reload()  # status re-reads the manifests (W1: the registry reloads on accept; status shows the disk)
    return {"manifests": manifests.describe()}


def _record_root(console: Console) -> Any:
    """Where recordings and contact sheets go: the open run's folder, else ``<state dir>/records``."""
    run = console.run.current()
    return Path(run.folder) if run is not None else state_dir() / "records"


def _files_status(files: SdFiles) -> dict[str, Any]:
    return {"files": {"policy_ignored": list(files.policy.ignored), "transcript_skipped": files.transcript_skipped,
                      "records_problem": files.records.problem}}  # fmt: skip
