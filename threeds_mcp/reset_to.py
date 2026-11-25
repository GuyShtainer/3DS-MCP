"""``n3ds_reset_to(profile)``: put the console and an app into a known state, part by part (KIT-PLAN section 2.K12, mcp-312).

A profile is a local file ``<config>/profiles/<name>.toml`` (never tracked). Its parts run in this order, and each one that the
profile lists reports OK, REFUSED, FAILED or UNKNOWN: ``reboot`` (``reboot_first``), ``install`` (``cia``, only when its hash
differs from the one this tool installed last), ``save`` (a kit copy; REFUSED ``kit_absent`` until K10 is built), ``sd`` (a tree
copy, then the extras deleted inside the granted folder only), ``launch`` (always uncaught, N8) and ``time`` (K9b's
``time_offset_ms``; never the system clock, R6).

The call is OK only if every part is; otherwise it is the worst kind (UNKNOWN over FAILED over REFUSED). A part that fails does not
stop the others (their results are listed), except that after an UNKNOWN nothing more is sent (the gate latches). The tool is
REFUSED ``catch_live`` before anything, and REFUSED ``app_running`` when the profile's app runs and ``reboot_first`` is false, since
the install and the sd copy must not replace files a running app holds open (rev2, S3).

Every console action goes through ``ResetDeps``: the wiring hands it the existing tools (``n3ds_reboot``, ``n3ds_title_install``,
``n3ds_tree_put``, ``n3ds_ls``, ``n3ds_rm``, ``n3ds_launch``, ``n3ds_probe_override``), so each keeps its own gate rules, and a test hands it fakes.
"""

from __future__ import annotations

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

from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.server.spec import Kind, ToolSpec

RESET_BUDGET = ToolBudget.of(1800.0)  # the install, the tree copy and the reboot are each a long step; the lease is the gate's cap
PROFILE_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,39}")
KNOWN_KEYS = frozenset({"app", "cia", "save", "sd", "time_offset_ms", "reboot_first"})
MAX_EXTRAS_WALK = 2000  # entries listed on the console for the extras walk; more is REFUSED before any delete
MAX_DEPTH = 8
JOB_POLL_S = 1.0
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

    catch_held: Callable[[], ToolResult | None]  # catch_guard of the client: REFUSED catch_live while a catch run is live
    is_running: Callable[[str], Awaitable[bool]]  # is the app's process in the process list
    reboot: Call  # (session, force)
    install: Call  # (session, path, app)
    tree_put: Call  # (session, local, console_path): starts a job, data["job_id"]
    wait_job: Callable[[str], Awaitable[tuple[str, str]]]  # job id -> (final state, message); waits while it runs
    ls: Call  # (session, path): data["entries"] = [{"name", "is_dir"}]
    rm: Call  # (session, path, recursive)
    launch: Call  # (session, app, catch)
    time_offset: Call  # (session, app, ms)
    granted: Callable[[], list[str]]  # the console's granted folders, "/folder" form
    save: Call | None = None  # (session, app, seq); None until K10 is built: the part is REFUSED kit_absent
    profiles_dir: Callable[[], Path] = field(default=lambda: Path())
    state_dir: Callable[[], Path] = field(default=lambda: Path())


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


def build_reset_tool(deps: ResetDeps) -> ToolSpec:
    """The ``n3ds_reset_to`` spec (group ``all``, KIT-PLAN section 5.4)."""

    def record_path(profile: Profile) -> Path:
        return deps.state_dir() / "reset" / f"{profile.name}.json"

    def installed_hash(profile: Profile) -> str | None:
        try:
            return json.loads(record_path(profile).read_text(encoding="utf-8")).get("cia_sha256")
        except (OSError, ValueError, AttributeError):
            return None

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
            return refused(exc.reason, str(exc))

    async def part_install(session: GateSession, profile: Profile) -> ToolResult:
        assert profile.cia is not None
        try:
            digest = await anyio.to_thread.run_sync(_hash_file, profile.cia)
        except OSError as exc:
            return refused(Reason.BAD_ARGUMENT, f"the cia of the profile cannot be read: {exc}")
        if digest == installed_hash(profile):
            return ok("the cia is the one installed last (same hash); not installed again", sha256=digest)
        result = await guarded(deps.install(session, profile.cia, profile.app))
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

    async def extras_of(session: GateSession, local: Path, console: str, granted: list[str], budget: list[int]) -> tuple[list[tuple[str, bool]], ToolResult | None]:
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
                here = {e.name: e.is_dir() for e in os.scandir(local_dir)}
            except OSError:
                here = {}
            for row in rows:
                name = row["name"] if isinstance(row, dict) else str(row)
                is_dir = bool(row.get("is_dir")) if isinstance(row, dict) else False
                if not plain_name(name):
                    return refused(Reason.PATH_POLICY, f"{path}: the console lists the name {name!r}, which is not a plain name; no extras are deleted")
                child = f"{path.rstrip('/')}/{name}"
                if under_granted(child, granted) is None:
                    return refused(Reason.NOT_GRANTED, f"{child} is outside the granted folders; no extras are deleted")
                if name not in here:
                    found.append((child, is_dir))
                elif is_dir and here[name]:
                    if (ended := await walk(local_dir / name, child, depth + 1)) is not None:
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
            extras, ended = await extras_of(session, Path(local), console, granted, [0])
            if ended is not None:
                return ended
            for path, is_dir in extras:
                gone = await guarded(deps.rm(session, path, is_dir))
                if gone.cls is not ResultClass.OK:
                    return gone
                deleted += 1
        return ok(f"{copied} folders copied, {deleted} extras deleted", copied=copied, deleted=deleted)

    async def n3ds_reset_to(session: GateSession, profile: str) -> ToolResult:
        """Put the console and an app into a known state from a profile (a local file in the config folder's profiles folder,
        never tracked: app, and any of cia, save, sd, time_offset_ms, reboot_first). The parts run in this order and each listed one
        reports its own result: reboot (reboot_first), install (the cia, only when its hash differs from the one installed last),
        save (a kit copy; REFUSED kit_absent until the kit app exists), sd (the folders copied, then the extras deleted inside the
        granted folder only), launch (uncaught, always) and time (time_offset_ms, never the system clock). OK only when every
        part is OK; else the worst kind of the parts, FAILED as reset_part_failed naming the first. REFUSED catch_live while a catch
        run is live (end it first), and REFUSED app_running when the profile's app runs and reboot_first is false: kill it first,
        or set reboot_first."""
        if (held := deps.catch_held()) is not None:
            return held
        try:
            prof = load_profile(profile, deps.profiles_dir())
        except ProfileError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        try:
            running = await deps.is_running(prof.app)
        except Refused as exc:
            return refused(exc.reason, str(exc))
        if running and not prof.reboot_first:
            return refused(Reason.APP_RUNNING, f"{prof.app} is running, and the install and the sd copy must not replace files it holds open; kill it first, or set reboot_first")
        # MC-1b2 (not on main yet): take the bulk lock here, before the first part, and free it after the last (reboot, install, sd are bulk).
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
            plan.append(("install", lambda: part_install(session, prof)))
        if prof.save_seq is not None:
            plan.append(("save", lambda: part_save(session, prof)))
        if prof.sd:
            plan.append(("sd", lambda: part_sd(session, prof)))
        plan.append(("launch", lambda: deps.launch(session, prof.app, False)))  # N8: uncaught, also after the catch flip
        if prof.time_offset_ms is not None:
            plan.append(("time", lambda: deps.time_offset(session, prof.app, prof.time_offset_ms)))  # type: ignore[arg-type]
        for part, make in plan:
            if stop_note:
                rows.append(_entry(part, status="SKIPPED", text=stop_note))
                continue
            await run(part, make())
        worst = max((r for _, r in results), key=lambda r: WORST[r.cls], default=None)
        data = {"profile": prof.name, "parts": rows}
        if worst is None or worst.cls is ResultClass.OK:
            return ok(f"reset to {prof.name}: " + ", ".join(f"{r['part']} OK" for r in rows), **data)
        first = next((r for _, r in results if r.cls is worst.cls), worst)
        first_part = next(p for p, r in results if r is first)
        summary = "; ".join(f"{r['part']} {r['kind']}" for r in rows)
        if worst.cls is ResultClass.UNKNOWN:
            out = ToolResult(ResultClass.UNKNOWN, first.reason, f"reset to {prof.name}: {summary}. {first.text}", data, first.latch)
        elif worst.cls is ResultClass.FAILED:
            out = failed(Reason.RESET_PART_FAILED, f"the reset part {first_part} failed: {first.text} ({summary})", **data)
        else:
            out = ToolResult(ResultClass.REFUSED, first.reason, f"reset to {prof.name}: {summary}. {first.text}", data)
        return out

    return ToolSpec(
        "n3ds_reset_to", n3ds_reset_to, Kind.CONSOLE, n3ds_reset_to.__doc__ or "", RESET_BUDGET, needs_gdb=True,
        requires_flag="gdb_launch_vrun",
        reasons=frozenset({Reason.KIT_ABSENT, Reason.RESET_PART_FAILED, Reason.CATCH_LIVE, Reason.APP_RUNNING}),
    )


__all__ = ["Profile", "ProfileError", "ResetDeps", "build_reset_tool", "load_profile", "under_granted"]
