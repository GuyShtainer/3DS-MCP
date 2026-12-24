"""``n3ds_3dsx_run`` (KIT-PLAN 2.K4a): send a ``.3dsx`` of a manifest project to the Homebrew Menu's network loader and start it.

Order, so that nothing reaches the console before it is reviewed (R10): arguments, the route, the console's address (a send
that cannot happen is never put to the human), the build record and its commit
(``c10_untracked``), the scan and the human's yes (``c10_scan_hit``), the screen check, and only then the first socket. The tool
does not open the Homebrew Menu: the AI does (HOME and taps, by template). The tool checks the screen matches the template
``hbmenu-netloader``; if it matches ``hbmenu`` it presses Y and checks again. Two-core apps stay ``.cia`` (a ``.3dsx`` cannot
claim core 2 reliably). Route ``hbldr`` (K4b) is ``install/hbldr_route.py``: it needs the kit link's seams, and is REFUSED ``not_built`` without them.
"""

from __future__ import annotations

import hashlib
import logging
import os
import time
from datetime import datetime, timezone
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import anyio.to_thread

from threeds_mcp.appprobe.transport_files import PRE_MARKER_SLACK_S
from threeds_mcp.config import config_dir, state_dir
from threeds_mcp.files.grants import GrantLog
from threeds_mcp.input._rules import check_script, configured_combo, forbidden_combos, hold_cap_ms
from threeds_mcp.input.tools import press_steps
from threeds_mcp.install import scan
from threeds_mcp.install.hbldr_route import HbldrRoute, extra_budget_s
from threeds_mcp.install.kitledger import FILE_NAME, KitEntry, KitLedger
from threeds_mcp.install import threedslink as tl
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.screens.image import ImageError, decode_png
from threeds_mcp.screens.templates import DEFAULT_TOLERANCE, TemplateError, TemplateStore, matches
from threeds_mcp.server import lastwrite
from threeds_mcp.server.deadlines import SHOT_GFRAME_DEADLINE_S, ToolBudget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ToolResult, Unknown, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

NOT_WIRED_TEXT = '(the default; NOT WIRED YET: it answers not_built until the server join lands, so use route "3dslink")'
ROUTES = ("hbldr", "3dslink")
TEMPLATE_NETLOADER = "hbmenu-netloader"
TEMPLATE_MENU = "hbmenu"
UPLOAD_BYTES_PER_S = 100 * 1024  # a slow Wi-Fi floor for the budget, not a promise
STDIO_EXTRA_S = 30.0
FIRST_LINES = 8
LOADER_ERROR_SCREEN = "; the Homebrew Menu shows a network loader error screen; close it before the next send"
LOADER_WAITING = "; the Homebrew Menu is still waiting on its network loader (press B)"
TIDY_OP_S = 5.0  # one hash or one delete (K4-T: at most 3 of each)
TIDY_MAX = 3
TIDY_TOTAL_S = 6 * TIDY_OP_S + 6.0  # three hashes, three deletes and the connect; inside ``run_budget``
KIT_FOLDER = "/3ds"
TIDY_SLACK_S = PRE_MARKER_SLACK_S  # what stays of the gate's time after the tidy: its ledger writes and notes run outside the link limit
LOG = logging.getLogger(__name__)
FILE_PENDING = "3dsx send: the file may be on the SD card and started"


class MenuProbe(Protocol):
    """What the tool needs of the screen: which Homebrew Menu screen is up, and a press of Y."""

    async def state(self, session: GateSession) -> str:
        """``netloader`` (the network loader is waiting), ``hbmenu`` (the menu) or ``other``."""
        ...

    async def press_y(self, session: GateSession) -> bool:
        """Press Y once; True when the press played."""
        ...


class ScreenMenuProbe:
    """The real probe: one bottom-screen picture (over the link when it is up, else the stock shot) compared with the saved
    templates, and one Y press through the session."""

    def __init__(self, console: Console, templates_dir: Callable[[], Path] | None = None, link_target: Callable[[], Any] | None = None,
                 link_shot: Callable[[], Any] | None = None) -> None:
        """``link_target`` () -> LinkTarget or None (None: the config folder's). ``link_shot`` () -> the bottom screen's ``Pixels``
        or None, run in a thread (tests give it; the default takes one exact shot over the link)."""
        self._console = console
        self._store = lambda: TemplateStore(templates_dir() if templates_dir else state_dir() / "templates")
        self._link_target = link_target
        self._link_shot = link_shot

    def _over_link(self) -> Callable[[], Any] | None:
        """The link shot, when the link is up (the fork is paired): it needs no verified context, which the menu never has."""
        if self._link_shot is not None:
            return self._link_shot
        from threeds_mcp.link import client as link_client  # here: link.convert imports screens.image (import cycle)
        from threeds_mcp.link.frames import SCREEN_BOTTOM

        target = (self._link_target or link_client.default_link_target)()
        if target is None:
            return None

        def shot() -> Any:
            try:
                with link_client.LinkClient(target.host, target.port, target.key) as link:
                    return link.shot_exact(SCREEN_BOTTOM).pixels.get("bottom")
            except link_client.LinkError:
                return None  # no picture: the check fails closed

        return shot

    async def _bottom(self, session: GateSession) -> Any:
        link = self._over_link()
        if link is not None:
            return await anyio.to_thread.run_sync(link)
        shot = await self._console.screens.shot(session, "bottom")  # the stock route: refuses without a verified context
        png = shot.images.get("bottom")
        if shot.status != "ok" or png is None:
            return None
        try:
            return decode_png(png)
        except ImageError:
            return None

    async def state(self, session: GateSession) -> str:
        pixels = await self._bottom(session)
        if pixels is None:
            return "other"
        try:
            for name, label in ((TEMPLATE_NETLOADER, "netloader"), (TEMPLATE_MENU, "hbmenu")):
                template = self._store().load(name)
                if matches(pixels.crop(template.region), template.pixels, DEFAULT_TOLERANCE):
                    return label
        except (ImageError, TemplateError):
            return "other"
        return "other"

    async def press_y(self, session: GateSession) -> bool:
        calibration = session.console.calibration
        steps = press_steps(["Y"], hold_cap_ms(calibration), min(int(calibration.param("press_gap_ms")), 500))
        script = check_script(steps, combos=forbidden_combos(configured_combo), cap_ms=hold_cap_ms(calibration), allow_touch=False)
        return bool((await session.play(script)).ok)


def kit_name(build_id: str) -> str:
    """The name a sent file gets on the SD card: ``mcp-`` and the first 8 letters or digits of the build id."""
    return f"mcp-{''.join(c for c in build_id.lower() if c.isalnum())[:8] or 'app'}.3dsx"


PID_LOOKS = 3  # reads of the process list after a send, until a process that was not there before shows up
PID_LOOK_PAUSE_S = 1.0
PID_LOOK_BUDGET_S = 10.0  # one read before the send, PID_LOOKS after it
NOT_SEEN_NOTE = ("; its process could not be told apart in the process list, so a later save change is not refused for it: "
                 "close the app before you change its saves")


async def _new_processes(saves: Any, before: frozenset[Any]) -> frozenset[Any]:
    """The processes listed now that were not listed before the send; empty when none shows up or the list cannot be read."""
    for look in range(PID_LOOKS):
        if look:
            await anyio.sleep(PID_LOOK_PAUSE_S)
        now = await saves.processes_or_none()
        if now is None:
            break
        if now - before:
            return now - before
    return frozenset()


def run_budget(args: dict[str, Any]) -> ToolBudget:
    """Three shots and a press for the screen check, the transfer at a floor rate, the app's output wait and the kit tidy's caps."""
    try:
        size = os.path.getsize(str(args.get("local_file", "")))
    except OSError:
        size = 0
    extra = STDIO_EXTRA_S if args.get("stdio") else 0.0
    rearm = extra_budget_s(size) if args.get("route", "hbldr") == "hbldr" else 0.0  # N8: a bulk put is followed by two re-arms
    return ToolBudget.of(3 * SHOT_GFRAME_DEADLINE_S + 20.0 + size / UPLOAD_BYTES_PER_S + extra + 20.0 + PID_LOOK_BUDGET_S + TIDY_TOTAL_S + rearm)


def apps_of(console: Console, path: Path, base: Path) -> list[str]:
    """The names of every manifest whose repo folder holds ``path``."""
    target = path.resolve()
    return [name for name in console.manifests.names() if (repo := repo_of_app(console, name, base)) is not None and repo in target.parents]


def repo_of(console: Console, path: Path, base: Path) -> Path | None:
    """The repo folder of the manifest project that holds ``path`` (a manifest's ``repo``; relative: against ``base``), or None."""
    target = path.resolve()
    for name in console.manifests.names():
        manifest = console.manifests.get(name)
        text = getattr(manifest, "repo", "") if manifest is not None else ""
        if not text:
            continue
        repo = (Path(text) if os.path.isabs(text) else base / text).resolve()
        if repo in target.parents:
            return repo
    return None


def repo_of_app(console: Console, app: str, base: Path) -> Path | None:
    """The repo folder of the manifest ``app`` (resolved the way ``repo_of`` does), or None when it has none or is unknown."""
    manifest = console.manifests.get(app)
    text = getattr(manifest, "repo", "") if manifest is not None else ""
    if not text:
        return None
    return (Path(text) if os.path.isabs(text) else base / text).resolve()


class _RouteWatch:
    """True while the route table's next routed call would run a detection (after a ``mark_lost``, or an old cached no): the
    tidy never starts one, so it asks ``redetect_due``, the same rule as ``LinkProbeFiles._route_is_stale`` (HF-R1b)."""

    def __init__(self, runner: Any) -> None:
        self._routes = runner.routes

    def stale(self) -> bool:
        return self._routes.redetect_due()


class _Tidy:
    """K4-T (SD-LEFTOVERS-PLAN B.3): after an OK send, delete the older kits this tool sent, only when the console's bytes are the
    bytes the ledger hashed (or the file is empty). A failure is a transcript note and nothing else: the send's result stays what
    it was (plan section 1; a cancel is never swallowed, the tidy catches ``Exception`` only)."""

    def __init__(self, console: Console, runner: Any, link_files: Any, ops_of: Callable[[Any], Any]) -> None:
        self._console, self._runner, self._files, self._ops_of = console, runner, link_files, ops_of
        self._watch = _RouteWatch(runner)

    def _note(self, **fields: Any) -> None:
        """A best-effort transcript line (never the ``deleting`` one: that one must succeed or no packet goes out)."""
        try:
            self._console.run.record({"event": "kit_tidy", **fields})
        except Exception:  # noqa: BLE001 - a note that cannot be written is lost, never an error of the send
            LOG.warning("kit tidy note could not be written: %s", fields, exc_info=True)

    async def run(self, session: GateSession, ledger: KitLedger, just_sent: str) -> dict[str, list[str]]:
        """The report for ``data["tidy"]``: ``deleted`` and ``kept`` names (empty lists are left out)."""
        report: dict[str, list[str]] = {"deleted": [], "kept": []}
        try:
            candidates = ledger.tidy_candidates(just_sent)[:TIDY_MAX]
            if not candidates or self._watch.stale():
                return {}
            if min(TIDY_TOTAL_S, session.time_left_s() - TIDY_SLACK_S) < TIDY_OP_S:
                return {}  # a tidy starts only with time left (plan section 1 a)
            decision = await self._runner.decide("n3ds_3dsx_run", link_only=True)
            if decision.refusal is not None or decision.route != "link":
                return {}
            left = session.time_left_s()  # read after ``decide``, which may have taken time
            total = min(TIDY_TOTAL_S, left - TIDY_SLACK_S)
            if total < TIDY_OP_S:
                return {}
            gate_end = time.monotonic() + left
            await self._runner.run(
                session, "n3ds_3dsx_run", "kit tidy", lambda lk, budget_s: self._call(lk, budget_s, gate_end, ledger, candidates, report),
                decision=decision, render_with=lambda settled: ok("kit tidy"), own_budget_s=total, notices=False)
        except Exception as exc:  # noqa: BLE001 - section 1 (d): Exception only; a cancel passes through
            self._note(phase="failed", error=type(exc).__name__)
        return {key: names for key, names in report.items() if names}

    def _call(self, lk: Any, budget_s: float, gate_end: float, ledger: KitLedger, candidates: list[KitEntry], report: dict[str, list[str]]) -> link.Settled:
        """In the worker thread: per candidate the wall, the hash, the ``deleting`` line, the delete. A candidate starts only when
        the gate's time left (``gate_end``) covers its hash, its delete and ``TIDY_SLACK_S`` for the ledger write and the note, so the
        tidy never moves the gate's deadline. A candidate whose hash fails is noted and skipped; a failed delete ends the tidy."""
        end = min(time.monotonic() + budget_s, gate_end - TIDY_SLACK_S)
        ops = self._ops_of(lk)
        done = link.Settled(link.ResultKind.OK, "ok", "kit_tidy")
        for entry in candidates:
            if gate_end - time.monotonic() < 2 * TIDY_OP_S + TIDY_SLACK_S:
                self._note(phase="no_time", name=entry.name)
                return done
            path = f"{KIT_FOLDER}/{entry.name}"
            refusal = self._files.wall("delete", path, None, self._files.runner.grants.folders)
            if refusal is not None:
                self._note(phase="refused", name=entry.name, why=refusal.message)
                return done
            hashed = self._op(ops.hash, path, end)
            if hashed is None:
                return done  # no time left
            if hashed.kind is link.ResultKind.FAILED and hashed.code == "not_found":
                self._forget(ledger, entry.name, "gone")
                continue
            if hashed.kind is not link.ResultKind.OK:
                self._note(phase="hash_failed", name=entry.name, code=hashed.code)
                if hashed.kind is link.ResultKind.UNKNOWN:
                    return hashed  # the link may be gone: no further packet on it
                continue
            digest, size = hashed.value  # type: ignore[misc]
            if size != 0 and not (entry.state in ("ok", "deleting") and (digest, size) == (entry.sha256, entry.size)):
                report["kept"].append(entry.name)  # reported once, then its line is dropped: this file is not ours to delete
                self._forget(ledger, entry.name, "kept")
                continue
            settled = self._delete(ops, ledger, entry, path, end)
            if settled is None:
                continue  # the row changed under us: noted, nothing sent
            if settled.kind is not link.ResultKind.OK:
                return settled
            report["deleted"].append(entry.name)
        return done

    def _op(self, op: Callable[..., link.Settled], path: str, end: float) -> link.Settled | None:
        """One packet with its own cap (``TIDY_OP_S``), started only with time left in the whole tidy."""
        budget = min(TIDY_OP_S, end - time.monotonic())
        return op(path, budget) if budget > 0 else None

    def _delete(self, ops: Any, ledger: KitLedger, entry: KitEntry, path: str, end: float) -> link.Settled | None:
        """The ``deleting`` line goes into the transcript and the ledger first; if either cannot be written, no packet is sent.
        None: the row the ledger held was not the candidate (another server process wrote it); it is put back and nothing is sent."""
        try:
            self._console.run.record({"event": "kit_tidy", "phase": "deleting", "name": entry.name, "path": path, "route": "link",
                                      "sha256": entry.sha256, "size": entry.size})
            prior = ledger.set_state(entry.name, "deleting")
            if prior is None:
                raise OSError("no ledger line")
            if prior != entry:
                ledger.set_state(prior.name, prior.state)  # not our row: leave it as the other process wrote it
                self._note(phase="ledger_changed", name=entry.name)
                return None
        except Exception as exc:  # noqa: BLE001 - no line, no packet (plan section 1 c)
            self._note(phase="not_sent", name=entry.name, error=type(exc).__name__)
            return link.Settled(link.ResultKind.FAILED, "no_line", "nothing_sent")
        settled = self._op(ops.delete, path, end)
        if settled is None:
            self._restore(ledger, entry)
            return link.Settled(link.ResultKind.FAILED, "deadline", "nothing_sent")
        if settled.kind is link.ResultKind.OK or (settled.kind is link.ResultKind.FAILED and settled.code == "not_found"):
            self._forget(ledger, entry.name, "removed")
            return link.Settled(link.ResultKind.OK, "ok", "kit_tidy")
        self._restore(ledger, entry)  # it did not settle: the file may be there or not; the line goes back to what it was
        self._note(phase="delete_failed", name=entry.name, code=settled.code)
        return settled

    def _forget(self, ledger: KitLedger, name: str, phase: str) -> None:
        try:
            ledger.drop(name)
        except OSError as exc:
            self._note(phase="ledger_not_written", name=name, error=type(exc).__name__)
        self._note(phase=phase, name=name)

    def _restore(self, ledger: KitLedger, entry: KitEntry) -> None:
        try:
            ledger.set_state(entry.name, entry.state)
        except OSError as exc:
            self._note(phase="ledger_not_written", name=entry.name, error=type(exc).__name__)


def build_hb_tools(console: Console, *, probe: MenuProbe | None = None, host_of: Callable[[], str | None] | None = None,
                   log: scan.ApprovalLog | None = None, config_base: Callable[[], Path] = config_dir,
                   port: int = tl.NETLOADER_PORT, stdio_port: int = tl.NETLOADER_PORT, git: Callable[..., Any] | None = None, runner: Any = None, link_files: Any = None,
                   ops_of: Callable[[Any], Any] = FsOps, hbldr: HbldrRoute | None = None, saves: Any = None) -> list[ToolSpec]:
    """``probe`` and ``host_of`` are given by the wiring (tests give fakes). Without a host, every send is REFUSED. ``runner`` (a
    ``LinkRunner``) and ``link_files`` (a ``LinkFiles``) switch the kit tidy on; without them nothing is ever deleted. ``hbldr`` (K4b) switches route "hbldr" on;
    without it that route is REFUSED ``not_built`` before anything is read. ``saves`` (the ``SdFiles``) is told which process
    a sent app runs in, so that its saves are left alone while it runs; without it nothing is told."""
    menu = probe or ScreenMenuProbe(console)
    tidy = _Tidy(console, runner, link_files, ops_of) if runner is not None and link_files is not None else None
    approvals = log if log is not None else GrantLog()

    async def n3ds_3dsx_run(session: GateSession, local_file: str, args: list[str] | None = None, route: str = "3dslink",
                            stdio: bool = False, app: str | None = None) -> ToolResult:
        """Send a .3dsx of a manifest project to the Homebrew Menu's network loader (route "3dslink") and start it with args
        (at most 16, each at most 128 characters). stdio=true also returns the app's first output lines. The file must come from
        a clean, committed build of a manifest project (its build-record.json; a manifest's repo path may be relative: it is read from the config folder, `..` is refused); a scan lists any reach beyond an ordinary app
        (system services, kernel calls, NAND ids) and then needs the human's yes at the guard window. Open the Homebrew Menu and
        its network loader first (the tool presses Y if only the menu is up). Two-core apps stay .cia. ``app`` (a recipe passes its app's name): the file must be in that manifest's repo, else REFUSED bad_argument before any send. Route "3dslink" is the default. Route "hbldr" (NOT WIRED YET: it answers not_built until the server join lands) puts the file on the SD card, sets the loader's target through the kit app and starts the homebrew host title with a crash catch (stdout is in the catch log); a file over 1 MiB is a bulk put and the start after it re-arms input and the debugger (the reply says so). It keeps the last 3 kits it sent; older ones it sent are deleted when their bytes match."""
        arguments = list(args or [])
        if route not in ROUTES:
            return refused(Reason.BAD_ARGUMENT, f"route is one of {', '.join(ROUTES)}")
        if len(arguments) > tl.MAX_ARGS or any(len(a) > tl.MAX_ARG_CHARS or not a.isascii() or not a.isprintable() for a in arguments):
            return refused(Reason.BAD_ARGUMENT, f"at most {tl.MAX_ARGS} printable ASCII arguments of {tl.MAX_ARG_CHARS} characters each")
        path = Path(local_file)
        if path.suffix.lower() != ".3dsx":
            return refused(Reason.BAD_ARGUMENT, "local_file must be a .3dsx (a two-core app stays .cia: n3ds_title_install)")
        if route == "hbldr" and hbldr is None:
            return refused(Reason.NOT_BUILT, "route hbldr needs the kit link, which is not wired on this server; use route=\"3dslink\"")
        host = host_of() if host_of else None
        if route != "hbldr" and not host:
            return refused(Reason.LINK_UNREACHABLE, "no console address is configured")
        repo = repo_of(console, path, config_base())
        if app is not None:  # the recipe's app: its own repo must hold the file, whatever order the manifests list their repos in
            app_repo = repo_of_app(console, app, config_base())
            if app_repo is None or app_repo not in path.resolve().parents:
                return refused(Reason.BAD_ARGUMENT, "the .3dsx is not in the recipe app's repo")
            repo = app_repo
        if repo is None:
            return refused(Reason.C10_UNTRACKED, "no manifest project names a repo that holds this file")
        try:
            vetted = await anyio.to_thread.run_sync(lambda: scan.vet(path, repo, **({"git": git} if git else {})))
        except scan.Untracked as exc:
            return refused(Reason.C10_UNTRACKED, str(exc))
        approved = await scan.approve(vetted.hits, path.name, getattr(session.console, "guard", None), tool="n3ds_3dsx_run", log=approvals)
        if not approved and scan.refusal(vetted.hits) == scan.REASON_SECURE_VALUE:  # R10.2a: no yes window was opened
            return refused(Reason.C10_SECURE_VALUE, f"{scan.describe(vetted.hits)} ({scan.SCAN_NOTE})")
        if not approved:
            return refused(Reason.C10_SCAN_HIT, f"{scan.describe(vetted.hits)} ({scan.SCAN_NOTE})")
        if route == "hbldr":
            assert hbldr is not None  # noqa: S101 - refused above
            return await hbldr.run(session, vetted.data, arguments, path.name)
        screen = await menu.state(session)
        pressed = False
        if screen == "hbmenu":
            pressed = True
            if await menu.press_y(session):
                screen = await menu.state(session)
        if screen != "netloader":
            if pressed:  # a Y press went out: not "nothing was sent"
                return failed(Reason.CONTEXT_UNKNOWN, "pressed Y; the network loader did not appear")
            return refused(Reason.CONTEXT_UNKNOWN, "the Homebrew Menu's network loader is not on screen")
        sent_name = kit_name(vetted.record.build_id)  # never the user's own file name: a same-named file on the SD card stays
        lines: list[str] = []
        ledger = KitLedger(state_dir() / FILE_NAME)
        ledger_note = ""
        try:  # the record goes down before the first socket (K4-L); a ledger that cannot be written never blocks a send
            ledger.record_sent(sent_name, vetted.data, vetted.record.build_id, datetime.now(timezone.utc).isoformat(timespec="seconds"))
        except OSError as exc:
            ledger_note = f"the kit ledger could not be written ({exc.__class__.__name__}); nothing on the console is tidied"

        before = await saves.processes_or_none() if saves is not None else None

        def send() -> tl.SendResult:
            return tl.send_file(host, sent_name, vetted.data, arguments, port=port, stdio=stdio, stdio_port=stdio_port, sink=lines.append,
                                on_file_start=lambda: session.mark_effect_pending(FILE_PENDING))  # a plain attribute write: safe from the worker

        try:  # before the send: a file the loader half wrote is not the write noted before it
            lastwrite.note_unknown(lastwrite.here(), lastwrite.FILE_SLOT, "a file sent through the network loader")
        except OSError:
            return failed(Reason.STATE_DIR_UNUSABLE, "the note of the last write could not be kept on this Mac, so no file was sent")
        try:
            sent = await anyio.to_thread.run_sync(send)
            await anyio.lowlevel.checkpoint()  # a gate cut that came during the send lands here, and the mark stays: UNKNOWN + latch
            session.clear_effect_pending()  # the send reached its verdict
        except tl.NetloaderAbsent as exc:
            return failed(Reason.NETLOADER_ABSENT, str(exc))
        except tl.SendRefused as exc:
            return failed(Reason.LINK_ERROR, f"{exc}{LOADER_ERROR_SCREEN}", code=exc.code)
        except tl.SendLost as exc:
            tail = LOADER_WAITING if exc.loader_waiting else f"{LOADER_ERROR_SCREEN} (an empty file may be left on the SD card)"
            return failed(Reason.LINK_LOST, f"{exc}{tail}")
        except tl.SendUnsettled as exc:
            raise Unknown(Reason.LINK_UNSETTLED, str(exc)) from exc  # the gate latches it and keeps this reason and text
        if not ledger_note:
            try:
                ledger.mark_ok(sent_name)
            except OSError as exc:
                ledger_note = f"the kit ledger could not be marked ({exc.__class__.__name__})"
        guard_note = ""
        new: frozenset[Any] = frozenset()
        if saves is not None:  # which process holds the app now: the save check counts it as running while it is listed
            if before is not None:
                new = await _new_processes(saves, before)
            saves.note_started([app] if app is not None else apps_of(console, path, config_base()), new)
            guard_note = "" if new else NOT_SEEN_NOTE
        data: dict[str, Any] = {"route": route, "bytes": sent.sent_bytes, "compressed": sent.compressed_bytes, "scan_note": scan.SCAN_NOTE,
                                "hits": [h.text() for h in vetted.hits],
                                "sd_path": f"sdmc:/3ds/{sent_name}", "sha256": hashlib.sha256(vetted.data).hexdigest()}
        if new:
            data["pids"] = sorted(p.pid for p in new)
        if ledger_note:
            data["ledger"] = ledger_note
        if stdio:
            data["stdout"] = sent.stdio[:FIRST_LINES]
        if tidy is not None and not ledger_note:
            report = await tidy.run(session, ledger, sent_name)  # after the OK send, never before: a tidy failure changes nothing above
            if report:
                data["tidy"] = report
        return ok(f"{path.name} sent as sdmc:/3ds/{sent_name} and started{guard_note}", **data)

    if hbldr is not None and n3ds_3dsx_run.__doc__:  # the "not wired" words stay only where the route is not built
        n3ds_3dsx_run.__doc__ = n3ds_3dsx_run.__doc__.replace(" " + NOT_WIRED_TEXT, " (the default)")
    return [ToolSpec("n3ds_3dsx_run", n3ds_3dsx_run, Kind.CONSOLE, n3ds_3dsx_run.__doc__ or "", run_budget,
                     reasons=frozenset({Reason.C10_UNTRACKED, Reason.C10_SCAN_HIT, Reason.C10_SECURE_VALUE, Reason.NETLOADER_ABSENT}))]


__all__ = ["MenuProbe", "ScreenMenuProbe", "build_hb_tools", "repo_of", "run_budget"]
