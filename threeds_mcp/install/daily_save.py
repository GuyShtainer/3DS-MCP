"""Full control's daily copy of a save folder (GUI-SITTING-PLAN 1.5), taken before a chat's first open of the app that day.

With nobody at the console a chat may break a save. So the first open in a day of a listed app with a named save folder
copies that folder to ``rosalina-mcp/out/save-copies/<console>/<app>/<day>/`` (git-ignored; ``_prune`` says which days stay),
and the app is then neither opened nor pressed into. It asks nothing and is no tool. The link's launch route and the look
before a press call it (``LinkHooks.keep_copy``).
"""

from __future__ import annotations

import hashlib
import logging
import re
import shutil
from collections.abc import Awaitable, Callable
from datetime import date
from pathlib import Path
from typing import TYPE_CHECKING

from threeds_mcp.config import current_console_id
from threeds_mcp.link import client as link
from threeds_mcp.link.detect import CAP_FILES
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.unattended import policy as pol

if TYPE_CHECKING:
    from threeds_mcp.server.gate import GateSession

LOG = logging.getLogger(__name__)

KEEP_DAYS = 7
COPY_LIMIT_S = 120.0
MAX_FILE_BYTES = 4 * 1024 * 1024  # one link read, as the file tools'
MAX_TOTAL_BYTES = 32 * 1024 * 1024
MAX_ENTRIES = 500
MAX_DEPTH = 4
OUT_ROOT = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "out" / "save-copies"
NONE_SUFFIX = ".none"  # an empty file beside the day folders: that day there was no save folder to copy
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_PLAIN_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9 ._-]{0,63}")
_NOT_OPENED = "there is no copy of this app's save folder today, so it is not opened"

# ``build_link_hooks``'s ``one``: one link call, or None when the link route is not there.
LinkCall = Callable[..., Awaitable["link.Settled | None"]]


def _installed_policy() -> pol.Policy:
    return pol.load_installed(today=date.today())


def _refuse(why: str) -> Refused:
    return Refused(Reason.POLICY_REFUSED, f"{_NOT_OPENED}: {why}")


def _never_made(lk: link.Link, folder: str, budget_s: float) -> bool:
    """True when the folder above ``folder`` lists whole and ``folder``'s name is not in it: the app never ran. Anything
    less clear is False, and the copy then decides."""
    parent, _, name = folder.rpartition("/")
    got = FsOps(lk).list(parent or "/", budget_s, max_entries=MAX_ENTRIES + 1)
    if got.kind is not link.ResultKind.OK or len(got.value) > MAX_ENTRIES:  # type: ignore[arg-type]
        return False
    return all(entry.name.casefold() != name.casefold() for entry in got.value)  # type: ignore[attr-defined]  # FAT: no case


def _walk(lk: link.Link, folder: str, into: Path, budget_s: float) -> tuple[link.Settled, str]:
    """Copy the console's ``folder`` into ``into``. The last link result, and why the copy is not whole ("" when it is)."""
    ops, end = FsOps(lk), lk.clock.now() + budget_s
    pending, total, seen = [(folder, into, 0)], 0, 0
    got = None
    while pending:
        source, target, depth = pending.pop()
        got = ops.list(source, max(end - lk.clock.now(), 0.0), max_entries=MAX_ENTRIES + 1)
        if got.kind is not link.ResultKind.OK:
            return got, f"a folder could not be listed ({got.code})"
        target.mkdir(mode=0o700, exist_ok=True)
        for entry in got.value:  # type: ignore[attr-defined]
            seen += 1
            if seen > MAX_ENTRIES:
                return got, f"it holds more than {MAX_ENTRIES} entries"
            if entry.name in ("", ".", "..") or "/" in entry.name or "\\" in entry.name:
                return got, "it holds a name that cannot be copied"
            child = f"{source}/{entry.name}"
            if entry.is_dir:
                if depth >= MAX_DEPTH:
                    return got, f"its folders go more than {MAX_DEPTH} deep"
                pending.append((child, target / entry.name, depth + 1))
                continue
            total += entry.size
            if entry.size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                return got, "it is too large to copy"
            read = ops.get(child, MAX_FILE_BYTES, max(end - lk.clock.now(), 0.0))
            if read.kind is not link.ResultKind.OK:
                return read, f"a file could not be read ({read.code})"
            (target / entry.name).write_bytes(read.value)  # type: ignore[arg-type]
    assert got is not None  # noqa: S101 - the folder itself was listed
    return got, ""


async def _copy_folder(session: GateSession, one: LinkCall, folder: str, day_folder: Path) -> None:
    part = day_folder.with_name(day_folder.name + ".part")
    why: list[str] = []
    absent: list[bool] = []

    def call(lk: link.Link, budget_s: float) -> link.Settled:
        try:
            if _never_made(lk, folder, budget_s):
                absent.append(True)
                why.append("")
                return FsOps(lk).free()  # a settled answer for the runner
            got, problem = _walk(lk, folder, part, budget_s)
        except OSError as exc:
            got, problem = FsOps(lk).free(), f"the Mac could not write it ({type(exc).__name__})"
        why.append(problem)
        return got

    try:
        part.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if part.exists():
            shutil.rmtree(part)  # left by a copy that did not finish
        async with session.extra_time(COPY_LIMIT_S):
            settled = await one(session, "n3ds_launch", CAP_FILES, call, None)
        if settled is None:
            raise _refuse("the link cannot read files now")
        if why != [""]:
            raise _refuse(why[0] if why else "it did not run")
        if absent:
            LOG.info("nothing to copy: the save folder was never made")
            day_folder.with_name(day_folder.name + NONE_SUFFIX).touch(mode=0o600)  # not asked again today
            return
        part.rename(day_folder)
    except OSError as exc:
        raise _refuse(f"the Mac could not write it ({type(exc).__name__})") from exc
    finally:
        if part.exists():
            shutil.rmtree(part, ignore_errors=True)


def _content(day: Path) -> tuple[tuple[str, str], ...]:
    """The files of one day's copy and their hashes; () for a copy that holds no byte of save."""
    files = [p for p in day.rglob("*") if p.is_file()]
    if not any(p.stat().st_size for p in files):
        return ()
    return tuple(sorted((p.relative_to(day).as_posix(), hashlib.sha256(p.read_bytes()).hexdigest()) for p in files))


def _prune(app_folder: Path, today: Path) -> None:
    """Kept: the oldest copy that holds a save, the last ``KEEP_DAYS`` that hold one and differ from the one before, the
    last ``KEEP_DAYS`` days and ``today``. So an empty or unchanged copy never pushes a good one out."""
    days = sorted(p for p in app_folder.iterdir() if p.is_dir() and _DAY.fullmatch(p.name))
    good: list[Path] = []
    last: tuple[tuple[str, str], ...] = ()
    try:
        for day in days:
            found = _content(day)
            if found and found != last:
                good.append(day)
                last = found
    except OSError:
        return  # what cannot be read is not judged, so nothing goes
    kept = {*days[-KEEP_DAYS:], *good[-KEEP_DAYS:], *good[:1], today}
    for old in days:
        if old not in kept:
            shutil.rmtree(old, ignore_errors=True)  # a copy that stays costs space only
    for marker in sorted(app_folder.glob("*" + NONE_SUFFIX))[:-KEEP_DAYS]:
        marker.unlink(missing_ok=True)


async def copy_before_open(session: GateSession, title_id_hex: str, one: LinkCall, *,
                           load: Callable[[], pol.Policy] = _installed_policy, out_root: Path | None = None,
                           today: Callable[[], date] = date.today) -> None:  # fmt: skip
    """Before an unattended open or press under full control: today's copy of the app's save folder is there (or was found
    never made), or ``Refused``."""
    if session is None or not await session.is_unattended():
        return  # a person is at the console and the window
    try:
        policy = load()
    except pol.PolicyError as exc:
        raise Refused(Reason.POLICY_REFUSED, f"{exc.code}: {exc}") from exc
    console = current_console_id()
    if not pol.allows(policy, console, "full_control"):
        return
    for name, title in policy.titles.items():
        if title_id_hex.upper() not in title.title_ids:
            continue
        if not title.save_folder:
            if title.chats_may_save:
                raise _refuse("a chat may save in it, and the policy names no save folder")
            continue
        label = name if _PLAIN_NAME.fullmatch(name) else hashlib.sha256(name.encode()).hexdigest()[:12]
        app_folder = (out_root or OUT_ROOT) / console / label
        day_folder = app_folder / today().isoformat()
        if not day_folder.is_dir() and not day_folder.with_name(day_folder.name + NONE_SUFFIX).exists():
            await _copy_folder(session, one, title.save_folder.rstrip("/"), day_folder)
            _prune(app_folder, day_folder)


__all__ = ["KEEP_DAYS", "OUT_ROOT", "copy_before_open"]
