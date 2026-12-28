"""``n3ds_reset_to(profile)``: put the console and an app into a known state, part by part (KIT-PLAN section 2.K12, mcp-312).

A profile is a local file ``<config>/profiles/<name>.toml`` (never tracked). Its parts run in this order, and each one that the
profile lists reports OK, REFUSED, FAILED or UNKNOWN: ``reboot`` (``reboot_first``), ``install`` (``cia``, only when its hash
differs from the one this tool installed last), ``save`` (a kit copy; REFUSED ``kit_absent`` until K10 is built), ``sd`` (a tree
copy, then the extras deleted inside the granted folder only), ``launch`` (always uncaught, N8) and ``time`` (K9b's
``time_offset_ms``; never the system clock, R6).

The call is OK only if every part is; otherwise it is the worst kind (UNKNOWN over FAILED over REFUSED). A part that fails does not
stop the others (their results are listed), except that after an UNKNOWN nothing more is sent (the gate latches). The tool is
REFUSED ``catch_live`` before anything (``catch_stopped`` for a stopped app, always; a running catch with ``reboot_first`` is ended first, checked), and REFUSED ``app_running`` when the profile's app runs and ``reboot_first`` is false, since
the install and the sd copy must not replace files a running app holds open (rev2, S3).

Every console action goes through ``ResetDeps``: the wiring hands it the existing tools (``n3ds_reboot``, ``n3ds_title_install``,
``n3ds_tree_put``, ``n3ds_ls``, ``n3ds_rm``, ``n3ds_launch``, ``n3ds_probe_override``), so each keeps its own gate rules, and a test hands it fakes.
"""

from __future__ import annotations

import contextlib
import dataclasses
import hashlib
import json
import os
import re
import tomllib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread

from threeds_mcp.config import current_console_id
from threeds_mcp.install.link_tools import APP_UNREPORTED_TEXT
from threeds_mcp.server.budgets import bulk_lock
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Failed, Reason, Refused, ResultClass, ToolResult, Unknown, failed, ok, refused, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

# S6: the deadline is the sum of the profile's planned parts (a part the profile does not list adds nothing), never a fixed 1800 s.
BUDGET_BASE_S = 30.0
PART_BUDGET_S = {"reboot": 180.0, "install": 900.0, "save": 300.0, "launch": 60.0, "time": 60.0}
SD_PAIR_BUDGET_S = 600.0  # each folder pair: the tree copy and the extras walk
SMALL_BUDGET_S = 30.0  # a profile that cannot be read: the precheck refuses it before anything is sent
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
KNOWN_KEYS = frozenset({"app", "cia", "save", "sd", "time_offset_ms", "reboot_first"})
MAX_EXTRAS_WALK = 2000  # entries listed on the console for the extras walk; more is REFUSED before any delete
MAX_DEPTH = 8
JOB_POLL_S = 1.0
RESET_UNREPORTED_STEP = ("In a reset: set reboot_first = true in the profile (after a reboot that ends OK no app is open), or take cia out of the "
                         "profile and install it with n3ds_title_install")
PART_ORDER = ("reboot", "install", "save", "sd", "launch", "time")
WORST = {ResultClass.UNKNOWN: 3, ResultClass.FAILED: 2, ResultClass.REFUSED: 1, ResultClass.OK: 0}

Call = Callable[..., Awaitable[ToolResult]]


@dataclass(frozen=True)
class Profile:
    name: str
    app: str
    cia: str | None = None
    save_seq: int | None = None
    sd: tuple[tuple[str, str], ...] = ()
    time_offset_ms: int | None = None
    reboot_first: bool = False


@dataclass
class ResetDeps:
    """What the tool needs of the rest of the server. Each ``Call`` takes the session first and answers a ``ToolResult``."""

    catch_held: Callable[[], ToolResult | None]  # catch_guard of the client: REFUSED catch_live (running) or catch_stopped while a catch run is live
    is_running: Callable[[str], Awaitable[bool]]  # is the app's process in the process list
    reboot: Call  # (session, force)
    install: Call  # (session, path, app, apps_closed)
    tree_put: Call  # (session, local, console_path): starts a job, data["job_id"]
    wait_job: Callable[[str], Awaitable[tuple[str, str]]]  # job id -> (final state, message); waits while it runs
    ls: Call  # (session, path): data["entries"] = [{"name", "is_dir"}]; lists with the delete wall (S5), so a granted folder can be walked
    rm: Call  # (session, path, recursive)
    launch: Call  # (session, app, catch)
    time_offset: Call  # (session, app, ms)
    granted: Callable[[], list[str]]  # the console's granted folders, "/folder" form
    save: Call | None = None  # (session, app, seq); None until K10 is built: the part is REFUSED kit_absent
    install_key: Callable[[str], str] = field(default=lambda app: app)  # S1: app -> "title id + console"; the install record is keyed by it
    profiles_dir: Callable[[], Path] = field(default=lambda: Path())
    state_dir: Callable[[], Path] = field(default=lambda: Path())
    end_catch: Callable[[GateSession], Awaitable[ToolResult]] | None = None  # the checked catch end (gdb.tools.end_catch_forced); None: a live catch always refuses
    catch_end_budget_s: Callable[[], float] = field(default=lambda: 0.0)  # the seconds that catch end needs, added to the budget when it will run


class ProfileError(ValueError):
    pass


def load_profile(name: str, directory: Path) -> Profile:
    """Read ``<directory>/<name>.toml``; raises ``ProfileError`` for a bad name, a missing file or a bad value."""
    if not PROFILE_NAME.fullmatch(name):
        raise ProfileError("a profile name is letters, digits, - and _ (1 to 40 characters, no path)")
    path = directory / f"{name}.toml"
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ProfileError(f"no profile named {name!r} in the profiles folder") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ProfileError(f"the profile {name!r} cannot be read: {exc}") from None
    if unknown_keys := sorted(set(data) - KNOWN_KEYS):
        raise ProfileError(f"the profile {name!r} has keys this tool does not know: {', '.join(unknown_keys)}")
    app = data.get("app")
    if not isinstance(app, str) or not app:
        raise ProfileError("the profile needs app = \"<manifest name>\"")
    cia = data.get("cia")
    if cia is not None and not isinstance(cia, str):
        raise ProfileError("cia is a local path")
    save = data.get("save")
    seq = save.get("seq") if isinstance(save, dict) else save
    if save is not None and (isinstance(seq, bool) or not isinstance(seq, int) or seq < 0):
        raise ProfileError("save is a kit copy number (save = 3, or save = {seq = 3})")
    pairs: list[tuple[str, str]] = []
    for entry in data.get("sd", []):
        if not isinstance(entry, dict) or set(entry) != {"local", "console"} or not all(isinstance(v, str) and v for v in entry.values()):
            raise ProfileError("each sd entry is {local = \"...\", console = \"/folder/...\"}")
        pairs.append((entry["local"], entry["console"]))
    offset = data.get("time_offset_ms")
    if offset is not None and (isinstance(offset, bool) or not isinstance(offset, int)):
        raise ProfileError("time_offset_ms is a whole number of milliseconds")
    reboot_first = data.get("reboot_first", False)
    if not isinstance(reboot_first, bool):
        raise ProfileError("reboot_first is true or false")
    return Profile(name, app, cia, seq, tuple(pairs), offset, reboot_first)


def _entry(part: str, result: ToolResult | None = None, *, status: str | None = None, text: str = "") -> dict[str, Any]:
    if result is None:
        return {"part": part, "kind": status or "SKIPPED", "text": text}
    row: dict[str, Any] = {"part": part, "kind": result.cls.value, "text": result.text}
    if result.reason is not None:
        row["reason"] = result.reason.value
    return row


def under_granted(path: str, granted: list[str]) -> str | None:
    """The normalised console path when it is absolute, free of ``..``, ``.``, empty and backslash parts, and inside (or at) a granted
    folder; else None. The check is on the text, before anything is sent."""
    if not path.startswith("/") or "\\" in path or "\x00" in path:
        return None
    parts = path.split("/")[1:]
    if parts and parts[-1] == "":
        parts = parts[:-1]
    if any(p in ("", ".", "..") for p in parts):
        return None
    clean = "/" + "/".join(parts)
    for folder in granted:
        root = "/" + folder.strip("/")
        if clean == root or clean.startswith(root + "/"):
            return clean
    return None


def plain_name(name: str) -> bool:
    return bool(name) and name not in (".", "..") and "/" not in name and "\\" not in name and "\x00" not in name


def _hash_file(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def planned_budget_s(prof: Profile) -> float:
    """S6: the seconds the profile's own parts can take."""
    total = BUDGET_BASE_S + PART_BUDGET_S["launch"]
    if prof.reboot_first:
        total += PART_BUDGET_S["reboot"]
    if prof.cia is not None:
        total += PART_BUDGET_S["install"]
    if prof.save_seq is not None:
        total += PART_BUDGET_S["save"]
    if prof.time_offset_ms is not None:
        total += PART_BUDGET_S["time"]
    return total + SD_PAIR_BUDGET_S * len(prof.sd)


def build_reset_tool(deps: ResetDeps) -> ToolSpec:
    """The ``n3ds_reset_to`` spec (group ``all``, KIT-PLAN section 5.4)."""

    def record_path(profile: Profile) -> Path:
        # S1: the record belongs to the app on this console (title id and console), not to a profile name: two profiles of one app share it
        key = hashlib.sha256(deps.install_key(profile.app).encode("utf-8")).hexdigest()[:24]
        return deps.state_dir() / "reset" / f"{key}.json"

    def installed_hash(profile: Profile) -> str | None:
        try:
            return json.loads(record_path(profile).read_text(encoding="utf-8")).get("cia_sha256")
        except (OSError, ValueError, AttributeError):
            return None

    def forget_hash(profile: Profile) -> None:
        record_path(profile).unlink(missing_ok=True)

    def remember_hash(profile: Profile, digest: str) -> None:
        path = record_path(profile)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps({"cia_sha256": digest}), encoding="utf-8")
        os.replace(tmp, path)

    async def guarded(call: Awaitable[ToolResult]) -> ToolResult:
        try:
            return await call
        except Refused as exc:
            return refused(exc.reason, exc.text)  # N3: the text only; refused() adds the fix line, str(exc) would repeat the reason
        except Failed as exc:  # N2: a part that raises is a result of its part, so the rows already gathered survive
            return failed(exc.reason, exc.text)
        except Unknown as exc:
            return unknown(exc.reason, exc.text, latch=f"{exc.reason.value}: {exc.text}"[:200])

    async def part_install(session: GateSession, profile: Profile, apps_closed: bool) -> ToolResult:
        assert profile.cia is not None
        try:
            digest = await anyio.to_thread.run_sync(_hash_file, profile.cia)
        except OSError as exc:
            return refused(Reason.BAD_ARGUMENT, f"the cia of the profile cannot be read: {exc}")
        if digest == installed_hash(profile):
            return ok("the cia is the one installed last (same hash); not installed again", sha256=digest)
        try:
            forget_hash(profile)  # S1: cleared before the attempt, so a failed or unproven install leaves no record of an older one
        except OSError as exc:
            return failed(Reason.RESET_PART_FAILED, f"the install record of {profile.app} cannot be cleared ({exc}); nothing was installed")
        result = await guarded(deps.install(session, profile.cia, profile.app, apps_closed))
        if APP_UNREPORTED_TEXT in result.text:
            result = dataclasses.replace(result, text=f"{result.text}. {RESET_UNREPORTED_STEP}")
        if result.cls is ResultClass.OK:
            try:
                remember_hash(profile, digest)
            except OSError as exc:  # the install stands; the next reset installs again
                return ok(f"{result.text}; the install record could not be written ({exc}), so the next reset installs again", sha256=digest)
        return result

    async def part_save(session: GateSession, profile: Profile) -> ToolResult:
        if deps.save is None:
            return refused(Reason.KIT_ABSENT, "the save part needs the kit app (K10), which is not built here")
        return await guarded(deps.save(session, profile.app, profile.save_seq))

    async def extras_of(session: GateSession, local: Path, console: str, budget: list[int]) -> tuple[list[tuple[str, bool]], ToolResult | None]:
        """The console entries below ``console`` that the local folder does not hold, as (path, is_dir); or a result that ends the walk."""
        found: list[tuple[str, bool]] = []

        async def walk(local_dir: Path, path: str, depth: int) -> ToolResult | None:
            if depth > MAX_DEPTH:
                return refused(Reason.PATH_POLICY, f"{path}: deeper than {MAX_DEPTH} levels; no extras are deleted")
            listed = await guarded(deps.ls(session, path))
            if listed.cls is not ResultClass.OK:
                return listed
            rows = listed.data.get("entries", [])
            budget[0] += len(rows)
            if budget[0] > MAX_EXTRAS_WALK:
                return refused(Reason.PATH_POLICY, f"more than {MAX_EXTRAS_WALK} entries below {console}; no extras are deleted")
            try:
                here = {e.name.casefold(): (e.name, e.is_dir()) for e in os.scandir(local_dir)}  # B1: the card compares names without case, as tree_put does
            except OSError as exc:  # N6: an unreadable local folder is not "everything is extra"
                return refused(Reason.PATH_POLICY, f"{local_dir}: cannot be listed ({exc}); no extras are deleted")
            for row in rows:
                name = row["name"] if isinstance(row, dict) else str(row)
                is_dir = bool(row.get("is_dir")) if isinstance(row, dict) else False
                if not plain_name(name):
                    return refused(Reason.PATH_POLICY, f"{path}: the console lists the name {name!r}, which is not a plain name; no extras are deleted")
                child = f"{path.rstrip('/')}/{name}"  # N4: the lister's delete wall already holds every child inside the granted folders
                mine = here.get(name.casefold())
                if mine is None:
                    found.append((child, is_dir))
                elif is_dir and mine[1]:
                    if (ended := await walk(local_dir / mine[0], child, depth + 1)) is not None:
                        return ended
            return None

        ended = await walk(local, console, 0)
        return found, ended

    async def part_sd(session: GateSession, profile: Profile) -> ToolResult:
        granted = deps.granted()
        checked: list[tuple[str, str]] = []
        for local, console in profile.sd:  # every pair is judged before the first copy: a bad one changes nothing
            clean = under_granted(console, granted)
            if clean is None:
                return refused(Reason.NOT_GRANTED, f"{console}: not an absolute path inside a granted folder (no .., no empty parts); nothing was copied")
            if not Path(local).is_dir():
                return refused(Reason.BAD_ARGUMENT, f"{local}: not a local folder; nothing was copied")
            checked.append((local, clean))
        copied = deleted = 0
        for local, console in checked:
            started = await guarded(deps.tree_put(session, local, console))
            if started.cls is not ResultClass.OK:
                return started
            state, message = await deps.wait_job(str(started.data.get("job_id", "")))
            if state == "unknown":
                return unknown(Reason.LINK_UNSETTLED, f"the copy to {console} ended unproven: {message}")
            if state != "done":
                return failed(Reason.LINK_ERROR, f"the copy to {console} ended {state}: {message}")
            copied += 1
            extras, ended = await extras_of(session, Path(local), console, [0])
            if ended is not None:
                return ended
            for path, is_dir in extras:
                gone = await guarded(deps.rm(session, path, is_dir))
                if gone.cls is not ResultClass.OK:
                    return gone
                deleted += 1
        return ok(f"{copied} folders copied, {deleted} extras deleted", copied=copied, deleted=deleted)

    def precheck(args: Mapping[str, Any]) -> None:
        """S4: before any packet (the gate runs it before check 7): a live catch run, a bad profile name or a bad profile file."""
        held = deps.catch_held()
        try:
            prof = load_profile(str(args.get("profile", "")), deps.profiles_dir())
        except ProfileError as exc:
            if held is not None:
                raise Refused(held.reason or Reason.CATCH_LIVE, held.text) from None
            raise Refused(Reason.BAD_ARGUMENT, str(exc)) from None
        if held is not None and not ends_running_catch(prof, held):
            raise Refused(held.reason or Reason.CATCH_LIVE, held.text)
        wanted = args.get("app")
        if wanted is not None and wanted != prof.app:  # A3: a recipe names its app; another app's profile changes nothing
            raise Refused(Reason.BAD_ARGUMENT, "the reset profile is for another app")

    def ends_running_catch(prof: Profile, held: ToolResult | None) -> bool:
        """Q2: reboot_first is the consent that forces the reboot, so it also covers ending a RUNNING catch first; a stopped one never."""
        return held is not None and prof.reboot_first and held.reason is Reason.CATCH_LIVE and deps.end_catch is not None

    def budget(args: Mapping[str, Any]) -> ToolBudget:
        try:
            prof = load_profile(str(args.get("profile", "")), deps.profiles_dir())
        except ProfileError:
            return ToolBudget.of(SMALL_BUDGET_S)
        extra = deps.catch_end_budget_s() if ends_running_catch(prof, deps.catch_held()) else 0.0
        return ToolBudget.of(planned_budget_s(prof) + extra)

    async def n3ds_reset_to(session: GateSession, profile: str, app: str | None = None) -> ToolResult:
        """Put the console and an app into a known state from a profile (a local file in the config folder's profiles folder,
        never tracked: app, and any of cia, save, sd, time_offset_ms, reboot_first). The parts run in this order and each listed one
        reports its own result: reboot (reboot_first), install (the cia, only when its hash differs from the one installed last; a
        reboot that ended OK in this call is what tells it no app is open),
        save (a kit copy; REFUSED kit_absent until the kit app exists), sd (the folders copied, then the extras deleted inside the
        granted folder only), launch (uncaught, always) and time (time_offset_ms, never the system clock). OK only when every
        part is OK; else the worst kind of the parts. Once any part has run, a refused part makes the call FAILED as reset_part_failed
        naming it; REFUSED comes back only when no part ran. REFUSED catch_live while a catch run is live (end it first, or set reboot_first: the
        running catch is then ended, checked, before any part), REFUSED catch_stopped while its app is stopped, and REFUSED
        app_running when the profile's app runs and reboot_first is false: close it from HOME first (press HOME, tap Close, confirm; n3ds_kill sends no close), or set reboot_first. With reboot_first and
        the app running the reboot is forced, which ends the app without saving: its unsaved state is lost. ``app`` (a recipe passes its app's name) must
        be the profile's app, else REFUSED bad_argument before any packet."""
        try:
            precheck({"profile": profile, "app": app})  # the gate ran it already; the body repeats it, so a direct call is as strict (zero packets)
            prof = load_profile(profile, deps.profiles_dir())
        except Refused as exc:
            return refused(exc.reason, exc.text)
        except ProfileError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        catch_ended = False
        if ends_running_catch(prof, deps.catch_held()):  # nothing else is sent before the catch is proved ended
            assert deps.end_catch is not None
            ended = await deps.end_catch(session)
            if ended.cls is not ResultClass.OK:
                return ended
            catch_ended = True
            if (still := deps.catch_held()) is not None:
                return refused(still.reason or Reason.CATCH_LIVE, still.text)
        try:
            running = await deps.is_running(prof.app)
        except Refused as exc:
            if catch_ended:  # C1-E 2: a D went out, so REFUSED ("nothing ran") would hide it
                return failed(Reason.RESET_PART_FAILED, f"the catch ended, then the running check was refused ({exc.text}); no reset part ran")
            return refused(exc.reason, exc.text)
        if running and not prof.reboot_first:
            return refused(Reason.APP_RUNNING, f"{prof.app} is running, and the install and the sd copy must not replace files it holds open; close it from HOME first, or set reboot_first")
        rows: list[dict[str, Any]] = []
        results: list[tuple[str, ToolResult]] = []
        stop_note = ""

        async def run(part: str, call: Awaitable[ToolResult]) -> None:
            nonlocal stop_note
            result = await guarded(call)
            results.append((part, result))
            rows.append(_entry(part, result))
            if result.cls is ResultClass.UNKNOWN:
                stop_note = f"{part} is UNKNOWN and latched; nothing more was sent"

        plan: list[tuple[str, Callable[[], Awaitable[ToolResult]]]] = []
        if prof.reboot_first:
            plan.append(("reboot", lambda: deps.reboot(session, running)))  # force only for the app being reset
        if prof.cia is not None:
            plan.append(("install", lambda: part_install(session, prof, rebooted)))
        if prof.save_seq is not None:
            plan.append(("save", lambda: part_save(session, prof)))
        if prof.sd:
            plan.append(("sd", lambda: part_sd(session, prof)))
        plan.append(("launch", lambda: deps.launch(session, prof.app, False)))  # N8: uncaught, also after the catch flip
        if prof.time_offset_ms is not None:
            plan.append(("time", lambda: deps.time_offset(session, prof.app, prof.time_offset_ms)))  # type: ignore[arg-type]
        rebooted = False  # the reboot of THIS call ended OK: the console restarted, so no app is open
        files_note = ""  # S2: set when the reboot did not end cleanly and the app may still hold its files
        bulk = contextlib.ExitStack()  # MC-1b2: the reboot, the install, the save copy and the sd copy are bulk; one such job at a time across all consoles
        if any(part in ("reboot", "install", "save", "sd") for part, _ in plan):
            try:
                bulk.enter_context(bulk_lock(current_console_id(), "n3ds_reset_to"))
            except Refused as exc:
                return refused(exc.reason, exc.text)
        with bulk:
            for part, make in plan:
                if stop_note:
                    rows.append(_entry(part, status="SKIPPED", text=stop_note))
                    continue
                if files_note and part in ("install", "sd"):
                    rows.append(_entry(part, status="SKIPPED", text=files_note))
                    continue
                await run(part, make())
                if part == "reboot":
                    rebooted = results[-1][1].cls is ResultClass.OK
                if part == "reboot" and not rebooted:
                    try:
                        still = await deps.is_running(prof.app)
                    except Exception:  # noqa: BLE001 - not sure whether the app runs: treat it as running
                        still = True
                    if still:
                        files_note = f"the reboot did not end cleanly and {prof.app} runs or may run; the install and the sd copy must not replace files it holds open"
        worst = max((r for _, r in results), key=lambda r: WORST[r.cls], default=None)
        data = {"profile": prof.name, "app": prof.app, "parts": rows}
        if worst is None or worst.cls is ResultClass.OK:
            return ok(f"reset to {prof.name}: " + ", ".join(f"{r['part']} OK" for r in rows), **data)
        first = next((r for _, r in results if r.cls is worst.cls), worst)
        first_part = next(p for p, r in results if r is first)
        summary = "; ".join(f"{r['part']} {r['kind']}" for r in rows)
        if worst.cls is ResultClass.UNKNOWN:
            return ToolResult(ResultClass.UNKNOWN, first.reason, f"reset to {prof.name}: {summary}. {first.text}", data, first.latch)
        if worst.cls is ResultClass.REFUSED and not any(r.cls is not ResultClass.REFUSED for _, r in results):
            return ToolResult(ResultClass.REFUSED, first.reason, f"reset to {prof.name}: {summary}. {first.text}", data)  # S3: no part ran
        verb = "was refused" if worst.cls is ResultClass.REFUSED else "failed"  # S3: a part ran, so the console changed: FAILED
        return failed(Reason.RESET_PART_FAILED, f"the reset part {first_part} {verb}: {first.text} ({summary})", **data)

    return ToolSpec(
        "n3ds_reset_to", n3ds_reset_to, Kind.CONSOLE, n3ds_reset_to.__doc__ or "", budget, needs_gdb=True,
        requires_flag="link_launch_app", precheck=precheck,
        reasons=frozenset({Reason.KIT_ABSENT, Reason.RESET_PART_FAILED, Reason.CATCH_LIVE, Reason.APP_RUNNING, Reason.BULK_BUSY}),
    )


__all__ = ["Profile", "ProfileError", "ResetDeps", "build_reset_tool", "load_profile", "under_granted"]
