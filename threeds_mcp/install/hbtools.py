"""``n3ds_3dsx_run`` (KIT-PLAN 2.K4a): send a ``.3dsx`` of a manifest project to the Homebrew Menu's network loader and start it.

Order, so that nothing reaches the console before it is reviewed (R10): arguments, the route, the console's address (a send
that cannot happen is never put to the human), the build record and its commit
(``c10_untracked``), the scan and the human's yes (``c10_scan_hit``), the screen check, and only then the first socket. The tool
does not open the Homebrew Menu: the AI does (HOME and taps, by template). The tool checks the screen matches the template
``hbmenu-netloader``; if it matches ``hbmenu`` it presses Y and checks again. Two-core apps stay ``.cia`` (a ``.3dsx`` cannot
claim core 2 reliably). Route ``hbldr`` (K4b) is not built yet.
"""

from __future__ import annotations

import os
from datetime import datetime, timezone
from collections.abc import Callable
from pathlib import Path
from typing import Any, Protocol

import anyio.to_thread

from threeds_mcp.config import config_dir, state_dir
from threeds_mcp.files.grants import GrantLog
from threeds_mcp.input._rules import check_script, configured_combo, forbidden_combos, hold_cap_ms
from threeds_mcp.input.tools import press_steps
from threeds_mcp.install import scan
from threeds_mcp.install.kitledger import FILE_NAME, KitLedger
from threeds_mcp.install import threedslink as tl
from threeds_mcp.screens.image import ImageError, decode_png
from threeds_mcp.screens.templates import DEFAULT_TOLERANCE, TemplateError, TemplateStore, matches
from threeds_mcp.server.deadlines import SHOT_GFRAME_DEADLINE_S, ToolBudget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ToolResult, Unknown, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

ROUTES = ("hbldr", "3dslink")
TEMPLATE_NETLOADER = "hbmenu-netloader"
TEMPLATE_MENU = "hbmenu"
UPLOAD_BYTES_PER_S = 100 * 1024  # a slow Wi-Fi floor for the budget, not a promise
STDIO_EXTRA_S = 30.0
FIRST_LINES = 8
LOADER_ERROR_SCREEN = "; the Homebrew Menu shows a network loader error screen; close it before the next send"
LOADER_WAITING = "; the Homebrew Menu is still waiting on its network loader (press B)"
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


def run_budget(args: dict[str, Any]) -> ToolBudget:
    """Three shots and a press for the screen check, the transfer at a floor rate, and the app's output wait."""
    try:
        size = os.path.getsize(str(args.get("local_file", "")))
    except OSError:
        size = 0
    extra = STDIO_EXTRA_S if args.get("stdio") else 0.0
    return ToolBudget.of(3 * SHOT_GFRAME_DEADLINE_S + 20.0 + size / UPLOAD_BYTES_PER_S + extra + 20.0)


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


def build_hb_tools(console: Console, *, probe: MenuProbe | None = None, host_of: Callable[[], str | None] | None = None,
                   log: scan.ApprovalLog | None = None, config_base: Callable[[], Path] = config_dir,
                   port: int = tl.NETLOADER_PORT, stdio_port: int = tl.NETLOADER_PORT, git: Callable[..., Any] | None = None) -> list[ToolSpec]:
    """``probe`` and ``host_of`` are given by the wiring (tests give fakes). Without a host, every send is REFUSED."""
    menu = probe or ScreenMenuProbe(console)
    approvals = log if log is not None else GrantLog()

    async def n3ds_3dsx_run(session: GateSession, local_file: str, args: list[str] | None = None, route: str = "hbldr",
                            stdio: bool = False) -> ToolResult:
        """Send a .3dsx of a manifest project to the Homebrew Menu's network loader (route "3dslink") and start it with args
        (at most 16, each at most 128 characters). stdio=true also returns the app's first output lines. The file must come from
        a clean, committed build of a manifest project (its build-record.json; a manifest's repo path may be relative: it is read from the config folder, `..` is refused); a scan lists any reach beyond an ordinary app
        (system services, kernel calls, NAND ids) and then needs the human's yes at the guard window. Open the Homebrew Menu and
        its network loader first (the tool presses Y if only the menu is up). Two-core apps stay .cia. Route "hbldr" is not built yet."""
        arguments = list(args or [])
        if route not in ROUTES:
            return refused(Reason.BAD_ARGUMENT, f"route is one of {', '.join(ROUTES)}")
        if len(arguments) > tl.MAX_ARGS or any(len(a) > tl.MAX_ARG_CHARS or not a.isascii() or not a.isprintable() for a in arguments):
            return refused(Reason.BAD_ARGUMENT, f"at most {tl.MAX_ARGS} printable ASCII arguments of {tl.MAX_ARG_CHARS} characters each")
        path = Path(local_file)
        if path.suffix.lower() != ".3dsx":
            return refused(Reason.BAD_ARGUMENT, "local_file must be a .3dsx (a two-core app stays .cia: n3ds_title_install)")
        if route == "hbldr":
            return refused(Reason.NOT_BUILT, "route hbldr (K4b) is not built yet; use route=\"3dslink\"")
        host = host_of() if host_of else None
        if not host:
            return refused(Reason.LINK_UNREACHABLE, "no console address is configured")
        repo = repo_of(console, path, config_base())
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

        def send() -> tl.SendResult:
            return tl.send_file(host, sent_name, vetted.data, arguments, port=port, stdio=stdio, stdio_port=stdio_port, sink=lines.append,
                                on_file_start=lambda: session.mark_effect_pending(FILE_PENDING))  # a plain attribute write: safe from the worker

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
        data: dict[str, Any] = {"route": route, "bytes": sent.sent_bytes, "compressed": sent.compressed_bytes, "scan_note": scan.SCAN_NOTE,
                                "hits": [h.text() for h in vetted.hits],
                                "sd_path": f"sdmc:/3ds/{sent_name}"}
        if ledger_note:
            data["ledger"] = ledger_note
        if stdio:
            data["stdout"] = sent.stdio[:FIRST_LINES]
        return ok(f"{path.name} sent as sdmc:/3ds/{sent_name} and started", **data)

    return [ToolSpec("n3ds_3dsx_run", n3ds_3dsx_run, Kind.CONSOLE, n3ds_3dsx_run.__doc__ or "", run_budget,
                     reasons=frozenset({Reason.C10_UNTRACKED, Reason.C10_SCAN_HIT, Reason.C10_SECURE_VALUE, Reason.NETLOADER_ABSENT}))]


__all__ = ["MenuProbe", "ScreenMenuProbe", "build_hb_tools", "repo_of", "run_budget"]
