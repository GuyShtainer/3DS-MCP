"""The kit tools (KIT-PLAN 2.K10 "Mac side", section 5.4, and 2.K11, group ``all``): ``n3ds_kit_status``, ``n3ds_kit_save``,
``n3ds_kit_locale``, and K11's ``n3ds_plugin_run`` and ``n3ds_mod_run`` (built only with ``RunDeps``).

Each is a CONSOLE tool: the gate runs checks 1 to 7, the body hands one call to ``KitClient`` and the client's ``Refused``, ``Failed``
and ``Unknown`` (which latches) end the call. With no client (the kit app is not installed with a reviewed hash, K10-3b's guard) every
tool is REFUSED ``kit_absent`` and sends nothing.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import anyio

from threeds_mcp.gdb.catch import CATCH_DEFAULT
from threeds_mcp.install import scan
from threeds_mcp.kit.client import SAVE_OPS, Arming, KitClient, KitReply
from threeds_mcp.run.effects import CODE_IPS, KIT_EFFECTS, PLUGIN, ROMFS_MOD, EffectLedger, local_file_arg
from threeds_mcp.run.tags import Tag
from threeds_mcp.screens.consent import guard_words
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, Unknown, ok
from threeds_mcp.server.spec import Kind, ToolSpec

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from threeds_mcp.server.facade import Manifest

KIT_CALL_BUDGET_S = 150.0  # the launch, the 60 s wait for the kit app to leave, the result and one renumbered resend
SAVE_CALL_BUDGET_S = 300.0  # a save or extdata copy is slower, and an in or wipe takes a fresh copy first

COMMON = frozenset({Reason.KIT_ABSENT, Reason.KIT_REFUSED, Reason.KIT_NO_RESULT, Reason.JOURNAL_UNSURE, Reason.CATCH_LIVE, Reason.BAD_ARGUMENT,
                    Reason.LINK_UNREACHABLE, Reason.LINK_NOT_PAIRED, Reason.LINK_INERT, Reason.LINK_BAD_KEY, Reason.LINK_UNSUPPORTED})
SAVE_ONLY = frozenset({Reason.RESTORE_REFUSED, Reason.ARCHIVE_UNSURE, Reason.RESTORE_PARTIAL})


OFFLINE = "For offline use on your own console, with software you own."
RUN_CALL_BUDGET_S = 300.0  # a status call, the staging, the op and the launch: each its own kit start
RUN_CALL_CAP_S = 1800.0  # the most a size-scaled run budget grows to
UPLOAD_BYTES_PER_S = 100 * 1024  # the same slow Wi-Fi floor as the hbldr tool's budget, not a promise
MAX_MOD_FILE_BYTES = 64 << 20  # the kit's own bound is 64 MiB in all (kitrules_decide); this only stops a huge read on the Mac
CODE_PATCHED_WORDS = Tag.CODE_PATCHED.value
PLUGIN_ONLY = frozenset({Reason.C10_UNTRACKED, Reason.C10_SCAN_HIT, Reason.C10_SECURE_VALUE, Reason.PLUGIN_LOADER_OFF})
MOD_ONLY = frozenset({Reason.GAME_PATCHING_OFF, Reason.MEM_NO_SAVE_COPY})
RUN_COMMON = frozenset({Reason.EFFECTS_CLASH, Reason.TITLE_FAULTED})


@dataclass
class RunDeps:
    """What the two run tools need besides the kit client (the wiring fills it; tests give fakes). Nothing here writes a file or sends
    a packet except ``arming.launch`` (R1.11) and the guard's question."""

    manifests: Any  # ``.get(name) -> Manifest | None``
    arming: Arming
    console_id: str
    effects: EffectLedger
    vet: Callable[[Path], scan.Vetted] | None  # R10.1 and R10.2: raises ``scan.Untracked``; None means no build record is reachable (REFUSED)
    owned: Callable[[Any, str], Awaitable[bool]]  # (session, 16-hex title): does the console's owned list hold it? Required: no default decides for the wiring
    guard_of: Callable[[Any], Any]  # the session's guard window (None from it: every yes is a no)
    log: scan.ApprovalLog  # the private grant log; a yes that cannot be logged is a no
    catch_live: Callable[[], bool]
    faulted: Callable[[str], bool]  # the title is stopped on a fault under this server's catch
    run_dir: Callable[[], Path | None]  # for ``effects.jsonl``
    kill: Callable[[Any, Manifest], Awaitable[bool]]  # N9: end a title and prove it gone (``LaunchArming.kill``); False when it cannot be ended
    shot: Callable[[Any], Awaitable[dict[str, Any]]] | None = None  # the first screen after the launch, when the wiring has one


def _result(reply: KitReply, what: str) -> ToolResult:
    return ok(f"{what} (request {reply.n})", **reply.fields, **({"journal": reply.journal} if reply.journal else {}))


async def _read_all(paths: dict[str, Path]) -> dict[str, bytes]:
    """Every local file, whole, off the event loop. REFUSED ``bad_argument`` for one that is not a regular file or is too big."""

    def read() -> dict[str, bytes]:
        out: dict[str, bytes] = {}
        for rel, path in paths.items():
            try:
                if not path.is_file() or path.stat().st_size > MAX_MOD_FILE_BYTES:
                    raise Refused(Reason.BAD_ARGUMENT, f"{rel}: not a regular local file of at most 64 MiB")
                out[rel] = path.read_bytes()
            except OSError as exc:
                raise Refused(Reason.BAD_ARGUMENT, f"{rel}: the local file cannot be read ({type(exc).__name__})") from exc
        return out

    return await anyio.to_thread.run_sync(read)


async def _ask_code_ips(session: Any, d: RunDeps, name: str, data: bytes) -> None:
    """The yes at the guard window, every time (a patch's effect cannot be scanned), logged. No guard, no answer, a no, or a log that
    cannot be written: REFUSED ``kit_refused`` before anything is put."""
    question = (f"A code patch ({len(data)} bytes, sha256 {hashlib.sha256(data).hexdigest()[:16]}) will change the code of {name} at its next load. "
                "Its effect cannot be scanned. It is undone at the run's end. Apply it? y/N")
    guard, said = d.guard_of(session), "no guard"
    yes = False
    if guard is not None:
        try:
            answer = await guard.confirm(question, "n3ds_mod_run")
            yes = getattr(answer, "yes", None) is True
            said = "yes" if yes else (guard_words(getattr(answer, "reason", "")) or "no")
        except OSError:
            said = "the guard did not answer"
    try:
        d.log.append("code_ips", name, f"{len(data)} bytes", "yes" if yes else f"no: {said}")
    except OSError:
        yes = False
    if not yes:
        raise Refused(Reason.KIT_REFUSED, f"code.ips needs the human's yes at the guard window ({said})")


def build_kit_tools(kit: KitClient | None, deps: RunDeps | None = None) -> list[ToolSpec]:
    """The kit tools. ``kit`` is None while no reviewed kit app is installed: every tool is then REFUSED ``kit_absent``. ``deps`` None
    (no manifests, arming or ledger wired) leaves ``n3ds_plugin_run`` and ``n3ds_mod_run`` REFUSED ``kit_absent`` the same way."""

    def need() -> KitClient:
        if kit is None:
            raise Refused(Reason.KIT_ABSENT, "the kit app is not installed with a reviewed hash")
        return kit

    launched: dict[str, Manifest] = {}  # title id -> the manifest this server launched with a kit effect (N9's kill list)

    async def end_running_titles(session: GateSession, d: RunDeps) -> list[str]:
        """N9, R15 "The end": kill every title launched with a mod, plugin or code.ips of this run before ``undo all``. The names of
        the ones that could not be ended (the kit app cannot start while one runs; its files wait for the next kit start's undo)."""
        stuck: list[str] = []
        for title, manifest in list(launched.items()):
            if not KIT_EFFECTS.intersection(d.effects.live_effects(d.console_id, title)):
                continue
            try:
                ended = await d.kill(session, manifest)
            except Refused as exc:
                if exc.reason is Reason.CLOSE_FROM_HOME:  # LF-CLOSE: the title is still listed and closes are refused: it is not ended
                    ended = False
                elif exc.reason is Reason.BAD_ARGUMENT:
                    # LF-CLOSE-FIX1 H: a title this run launched leaves the client's owned set only when a fresh process list showed it
                    # gone (the person closed it from HOME and ``n3ds_kill`` saw that), so the client says "not launched by this server":
                    # that is ended. A list that cannot be read is another reason and still raises.
                    ended = True
                else:
                    raise
            if ended:
                launched.pop(title, None)  # ended once: a second undo (the first one's later kit step failed) does not look for it again
            else:
                stuck.append(manifest.name)
        return stuck

    async def n3ds_kit_status(session: GateSession, undo_all: bool = False) -> ToolResult:
        """Ask the kit app what it allows and what is open: its allow-lists, the plugin loader and game patching state, the journal's last
        lines, every open unsure seq and every not-undone change it would undo (status undoes nothing). With undo_all=true it sends
        the op undo with seq=all instead (the end of a run that used locale or mod_write; n3ds_run_end sends no kit packet) and
        answers the seqs undone. REFUSED catch_live while a catch is live. UNKNOWN kit_no_result when the kit app left no answer
        of ours: look at the journal before anything else. UNKNOWN archive_unsure comes when the answer reports archive_unsure=<seq>:
        a cut-off save or extdata op was found unsettled and closed by the kit's first look; it latches until you clear it."""
        client = need()
        if undo_all and deps is not None:
            stuck = await end_running_titles(session, deps)
            if stuck:
                return ok(f"not undone: {', '.join(stuck)} could not be ended; its files stay for the next run's first kit write or undo "
                          "(the kit app cannot start while the title runs); close it from HOME, then ask again", stuck=stuck)
        reply = await client.status(session, undo_all=undo_all)
        return _result(reply, "undone: see the seqs" if undo_all else "kit status")

    async def n3ds_kit_save(session: GateSession, title: str, op: str, copy: int = 0) -> ToolResult:
        """Copy or restore one title's save with the kit app. op: out (copy the save out), in (put copy back: copy=<seq>, 0 is the newest
        this server recorded), wipe, ext_out, ext_in (the same for the extdata). The title is a 16-hex id the kit app lists or owns.
        An in or ext_in is REFUSED bad_argument unless a copy of the same title and kind, made through this tool, is on record. OK
        answers carry the copy's seq and manifest hash; archive=none or extdata=none says the title has none (that counts as a copy
        for a later write). UNKNOWN archive_unsure or restore_partial latches: put back the fresh copy named in the reply."""
        if op not in SAVE_OPS:
            raise Refused(Reason.BAD_ARGUMENT, f"op must be one of {', '.join(SAVE_OPS)}")
        reply = await need().save(session, title, op, copy)
        return _result(reply, f"save {op} done")

    async def n3ds_kit_locale(session: GateSession, title: str, region: str = "", language: str = "", clear: bool = False) -> ToolResult:
        """Set (region and language) or clear (clear=true) a title's Luma locale file through the kit app. The change is undone by
        n3ds_kit_status(undo_all=true) or by the next run's first kit write or undo. REFUSED game_patching_off when Luma's game patching is off."""
        reply = await need().locale(session, title, region, language, clear)
        return _result(reply, "locale changed; undone by undo_all or the next run's first kit write or undo")

    def run_deps() -> RunDeps:
        if deps is None:
            raise Refused(Reason.KIT_ABSENT, "the kit app is not installed with a reviewed hash")
        return deps

    def target(app: str) -> Manifest:
        manifest = run_deps().manifests.get(app)
        if manifest is None:
            raise Refused(Reason.BAD_ARGUMENT, f"{app!r} is not a manifest app")
        return manifest

    def front(session: GateSession, manifest: Manifest, effect: str) -> RunDeps:
        """The checks every run tool makes before a byte moves: no live catch, no clashing effect, no fault."""
        d = run_deps()
        if d.catch_live():
            raise Refused(Reason.CATCH_LIVE, "a catch run is live; end it first")
        if d.faulted(manifest.title_id.upper()):
            raise Refused(Reason.TITLE_FAULTED, "the title is stopped on a fault")
        d.effects.check_clash(d.console_id, manifest.title_id.upper(), effect)
        return d

    async def launch(session: GateSession, d: RunDeps, manifest: Manifest, catch: bool, effects: tuple[str, ...]) -> dict[str, Any]:
        """The effects are live before the launch (the kit already changed the card); a launch that fails leaves them for ``undo_all``."""
        title = manifest.title_id.upper()
        for effect in effects:
            d.effects.begin(d.console_id, title, effect)
        launched[title] = manifest
        process = await d.arming.launch(session, manifest, catch=catch)
        data: dict[str, Any] = {"app": manifest.name, "pid": getattr(process, "pid", None), "catch": catch}
        if d.shot is not None:
            data["shot"] = await d.shot(session)
        return data

    async def n3ds_plugin_run(session: GateSession, local_3gx: str, app: str, catch: bool = CATCH_DEFAULT) -> ToolResult:
        """Run a 3GX plugin of a manifest project inside a manifest app (owned or listed). The file must be a clean, committed build of
        a manifest project (its build-record.json); a scan lists any reach beyond an ordinary plugin (system services, kernel calls,
        NAND ids) and then needs the human's yes at the guard window. The kit app arms it for the next load of the app (once, not
        persistent) and the app is launched; catch=true launches it under the crash catch. REFUSED plugin_loader_off when Luma's plugin
        loader is off (turn it on in the Rosalina menu, by hand), catch_live while a catch is live.
        For offline use on your own console, with software you own."""
        client = need()
        manifest = target(app)
        title = manifest.title_id.upper()
        path = Path(local_file_arg(local_3gx))
        if path.suffix.lower() != ".3gx":
            raise Refused(Reason.BAD_ARGUMENT, "local_3gx must be a .3gx file")
        d = front(session, manifest, PLUGIN)
        if d.vet is None:
            raise Refused(Reason.C10_UNTRACKED, "no manifest project names a repo that holds this file")
        try:
            vetted = await anyio.to_thread.run_sync(d.vet, path)
        except scan.Untracked as exc:
            raise Refused(Reason.C10_UNTRACKED, str(exc)) from exc
        approved = await scan.approve(vetted.hits, path.name, d.guard_of(session), tool="n3ds_plugin_run", log=d.log)
        if not approved:
            reason = Reason.C10_SECURE_VALUE if scan.refusal(vetted.hits) == scan.REASON_SECURE_VALUE else Reason.C10_SCAN_HIT
            raise Refused(reason, f"{scan.describe(vetted.hits)} ({scan.SCAN_NOTE})")
        reply = await client.plugin_next(session, title, vetted.data)
        info = await launch(session, d, manifest, catch, (PLUGIN,))
        return ok(f"{path.name} armed for the next load of {manifest.name} and launched", plugin=reply.fields.get("path", ""), **info)

    async def n3ds_mod_run(session: GateSession, files: dict[str, str], app: str, catch: bool = CATCH_DEFAULT) -> ToolResult:
        """Run a manifest app with game files replaced. files maps a target path under the title's romfs/ (or code.ips) to a local file
        of yours. The kit app writes them where Luma's game patching reads them, the app is launched, and the change is undone at the
        run's end by n3ds_kit_status(undo_all=true) (n3ds_run_end only names it) or by the next run's first kit write. A code.ips is only
        for a title you own, needs the human's yes at the guard window every time, needs this run's save and extdata copies first
        (n3ds_kit_save) and tags the verdict "code patched". REFUSED game_patching_off when Luma's game patching is off, catch_live
        while a catch is live.
        For offline use on your own console, with software you own."""
        client = need()
        manifest = target(app)
        title = manifest.title_id.upper()
        paths = {rel: Path(local_file_arg(src)) for rel, src in files.items()}
        patched = "code.ips" in paths
        d = front(session, manifest, CODE_IPS if patched else ROMFS_MOD)
        if patched:
            if not await d.owned(session, title):
                raise Refused(Reason.KIT_REFUSED, "code.ips is for a title you own; a listed title's code.ips is not built")
            d.effects.require_save_copy(d.console_id, title)
        data_of = await _read_all(paths)
        if patched:
            await _ask_code_ips(session, d, manifest.name, data_of["code.ips"])
        effects = ((CODE_IPS,) if patched else ()) + ((ROMFS_MOD,) if any(rel != "code.ips" for rel in paths) else ())
        # R15: the live records come BEFORE the step that changes the card: a failure after them leaves them for ``undo_all``
        if patched:
            d.effects.open_entry(d.console_id, CODE_IPS, title)  # an OSError here means: do not write
            d.effects.tag(d.console_id, Tag.CODE_PATCHED)
        for effect in effects:
            d.effects.begin(d.console_id, title, effect)
        run_dir = d.run_dir()

        def audit(result: str) -> None:
            for rel, data in sorted(data_of.items()):
                d.effects.audit(run_dir, d.console_id, 0, manifest.name, CODE_IPS if rel == "code.ips" else ROMFS_MOD, rel, len(data), None, data, result)

        try:
            reply = await client.mod_write(session, title, data_of)
        except Refused:
            for effect in effects:
                d.effects.finish(d.console_id, title, effect)  # the kit refused: nothing changed, nothing to undo
            if patched:
                with contextlib.suppress(OSError):
                    d.effects.close_entry(d.console_id, CODE_IPS, title)
            with contextlib.suppress(OSError):
                audit("refused")
            raise
        except Unknown:
            with contextlib.suppress(OSError):
                audit("unknown")
            raise  # the card may have changed: the records stay
        except BaseException:
            with contextlib.suppress(OSError):
                audit("failed")
            raise
        audit("written")
        info = await launch(session, d, manifest, catch, ())
        text = f"{len(data_of)} file(s) written for {manifest.name} and launched; undone at run end (n3ds_kit_status undo_all)"
        return ok(text + (f"; {CODE_PATCHED_WORDS}" if patched else ""), files=len(data_of), journal=reply.journal,
                  **({"tags": [CODE_PATCHED_WORDS]} if patched else {}), **info)

    def size_of(path: object) -> int:
        try:
            return os.path.getsize(str(path))
        except OSError:
            return 0  # a missing or odd name is refused by the tool itself; the base budget is enough

    def plugin_budget(args: dict[str, Any]) -> ToolBudget:
        return ToolBudget.of(min(RUN_CALL_BUDGET_S + size_of(args.get("local_3gx", "")) / UPLOAD_BYTES_PER_S, RUN_CALL_CAP_S))

    def mod_budget(args: dict[str, Any]) -> ToolBudget:
        files = args.get("files")
        total = sum(size_of(p) for p in files.values()) if isinstance(files, dict) else 0
        return ToolBudget.of(min(RUN_CALL_BUDGET_S + total / UPLOAD_BYTES_PER_S, RUN_CALL_CAP_S))

    def spec(fn: Callable[..., object], seconds: float | Callable[[dict[str, Any]], ToolBudget], extra: frozenset[Reason], flag: str | None = None) -> ToolSpec:
        return ToolSpec(fn.__name__, fn, Kind.CONSOLE, fn.__doc__ or "", (ToolBudget.of(seconds) if isinstance(seconds, (int, float)) else seconds), needs_gdb=True, reasons=COMMON | extra,
                        requires_flag=flag)  # type: ignore[arg-type]

    return [
        spec(n3ds_kit_status, KIT_CALL_BUDGET_S, frozenset({Reason.ARCHIVE_UNSURE}), "link_launch_app"),
        spec(n3ds_kit_save, SAVE_CALL_BUDGET_S, SAVE_ONLY, "link_launch_app"),
        spec(n3ds_kit_locale, KIT_CALL_BUDGET_S, frozenset({Reason.GAME_PATCHING_OFF, Reason.ARCHIVE_UNSURE}), "link_launch_app"),
        spec(n3ds_plugin_run, plugin_budget, PLUGIN_ONLY | RUN_COMMON, "link_launch_app"),
        spec(n3ds_mod_run, mod_budget, MOD_ONLY | RUN_COMMON, "link_launch_app"),
    ]


__all__ = ["build_kit_tools"]
