"""The folder copy (PLAN 6.6, acceptance test A2): scan a host folder, preflight it, and copy it to the SD card as a job.

``scan_tree`` reads a host folder once (size, SHA-256 and SHA-1 of every file; links and special files are refused).
``preflight`` asks the walls and the console (read-only) and says go or no-go. ``TreeJob`` is the copy itself: folders
parents-first, then per file ``FS_STAT`` / ``FS_HASH`` (skip when equal) / upload with the resume flag, then the read-back proof
of every file, then ``tree-report.json``. It runs in its own thread on its own ``Link`` and never blocks a tool call.

Rules that carry the safety (M6 re-check 3 N5):

- Every per-entry change (each mkdir and each write) goes through the ``wall`` callable the job is given (``LinkFiles.wall``),
  at the moment it is made, with the grants as the job last read them.
- A write whose reply is lost is settled by ``FsOps`` (``OP_QUERY``, then ``FS_HASH``) with a 10-minute window. Only a write
  that ends without that proof is UNKNOWN, and it is handed to ``on_unknown`` (the latch). A drop between steps is not a result:
  the job waits (every 2 s, up to 10 minutes) and goes on at the same step; after that it stops as ``paused`` and the same call
  made again continues from the files and the part file already on the SD.
- A mismatch in the read-back proof is FAILED and names the files. The job is ``done`` only when every line matches.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.files.local import denied_name, open_tree_file
from threeds_mcp.files.paths import PathError, canonical
from threeds_mcp.files.policy import wall_allows
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armstate import low_memory_notice
from threeds_mcp.link.client import SYSTEM_CLOCK, ResultKind, Settled
from threeds_mcp.link.fsops import RESUMABLE, FileSource, FsOps, SourceChanged
from threeds_mcp.server.linkrun import GrantView
from threeds_mcp.server import lastwrite

LOG = logging.getLogger(__name__)
PAUSE_S = link.RECONNECT_FOLDER_COPY_S  # 10 minutes of reconnecting, then "paused, link lost"
POLL_S = 2.0  # the job asks for the link this often while it is down
FREE_MARGIN = 64 * 1024 * 1024
MIN_BATTERY_PCT = 50
MAX_FILES = 5000
MAX_FILE_RESUMES = 50
MAX_FILE_ATTEMPTS = 10  # turns of one file's stat / hash / write loop that end in a resumable FAILED with the link up
LATCH_POLL_S = 0.25  # real seconds between two latch reads inside an upload (the steps between files read it every time)
NO_WAIT_CODES = frozenset({"not_paired", "inert", "bad_key"})  # a console-answered FAILED that waiting cannot cure
READ_CHUNK = 1 << 20
LOSS_CODES = frozenset({"link_lost", "unreachable"})  # the command did not reach the console, or a read lost its reply
RETRY_CODES = LOSS_CODES | RESUMABLE  # RESUMABLE: settled by the console as "target unchanged", the part file may be kept
TERMINAL = frozenset({"done", "failed", "paused", "cancelled", "unknown"})
# The HOME Menu's battery sign with the plug on it, top screen, x 374 to 395 and y 4 to 15, as SHA-256 of its RGB bytes. The same bytes
# in every exact picture of 2026-12-29 (16 of them). A level without a plug, a dimmed menu, a game or a JPEG gives other bytes.
PLUG_BOX = (374, 4, 22, 12)
PLUG_SIGNS = {
    "2f8686411e666b2f76af122c09ff50c44972821086c82bd80c8d33791414a0a3": "full, on its charger",  # blue
    "efad7500f02a03e01084e9d380cedb1cabf6aa8f45e7ae0dbdebd719ae29db86": "charging",  # orange
}
PLUG_LOOKS = 4  # while it charges the menu shows the plug and the level in turn
PLUG_PAUSE_S = 0.5
STATE_INERT = 1 << 1
STATE_PAUSED = 1 << 2

Wall = Callable[[str, str, Sequence[str]], Settled | None]


# ---- the scan --------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class TreeFile:
    """One source file: path relative to the folder (``/`` separated), where it is, and what the scan measured."""

    rel: str
    src: str
    size: int
    sha256: str
    sha1: str
    mtime_ns: int
    dev: int = 0  # the scan's (st_dev, st_ino); 0 for both means "not recorded" (a model in a test)
    ino: int = 0


@dataclass(frozen=True)
class TreePlan:
    """What a scan found: files in a fixed order and the folders (relative, parents first, empty ones included)."""

    root: str
    files: tuple[TreeFile, ...]
    folders: tuple[str, ...]

    @property
    def total_bytes(self) -> int:
        return sum(f.size for f in self.files)

    @property
    def largest(self) -> int:
        return max((f.size for f in self.files), default=0)

    def manifest(self) -> list[dict[str, Any]]:
        return [{"path": f.rel, "size": f.size, "sha256": f.sha256} for f in self.files]


def scan_tree(root_real: str, open_file: Callable[[str, str], tuple[int, os.stat_result]] = open_tree_file,
              max_files: int | None = MAX_FILES) -> tuple[TreePlan | None, list[str]]:
    """Walk ``root_real`` (already checked by ``check_local_folder``) and hash every file. Returns ``(plan, [])`` or
    ``(None, problems)``: every link, special file, multiply linked file or unreadable file is listed, and an empty tree is a
    problem. Blocking: call it in a worker thread."""
    problems: list[str] = []
    files: list[TreeFile] = []
    folders: list[str] = []

    def walk(directory: str, prefix: str) -> None:
        try:
            names = sorted(os.listdir(directory))
        except OSError as exc:
            problems.append(f"{prefix or '.'}: cannot list ({exc.strerror})")
            return
        for name in names:
            rel = f"{prefix}{name}"
            full = os.path.join(directory, name)
            try:
                info = os.lstat(full)
            except OSError as exc:
                problems.append(f"{rel}: cannot read ({exc.strerror})")
                continue
            if os.path.islink(full):
                problems.append(f"{rel}: is a symbolic link")
            elif (why := denied_name(name)) is not None and (os.path.isdir(full) or os.path.isfile(full)):
                problems.append(f"{rel}: a folder copy does not read {why}")  # the same names a single put refuses; not walked
            elif os.path.isdir(full):
                folders.append(rel)
                walk(full, rel + "/")
            elif os.path.isfile(full):
                measured = _measure(full, rel, info, open_file, root_real, problems)
                if measured is not None:
                    files.append(measured)
            else:
                problems.append(f"{rel}: is not a regular file")

    walk(root_real, "")
    if max_files is not None and len(files) > max_files:
        problems.append(too_many(len(files)))
    if not files and not problems:
        problems.append("the folder holds no files")
    if problems:
        return None, problems
    folders.sort(key=lambda p: (p.count("/"), p))
    return TreePlan(root_real, tuple(files), tuple(folders)), []


def too_many(count: int) -> str:
    return f"{count} files; a folder copy takes at most {MAX_FILES}"


def scan_file(real: str, open_file: Callable[[str, str], tuple[int, os.stat_result]] = open_tree_file) -> tuple[TreePlan | None, list[str]]:
    """``scan_tree`` for one checked file: a plan of that file alone, under its own name. Blocking."""
    problems: list[str] = []
    folder, name = os.path.split(real)
    try:
        info = os.lstat(real)
    except OSError as exc:
        return None, [f"{name}: cannot read ({exc.strerror})"]
    measured = _measure(real, name, info, open_file, folder, problems)
    return (None, problems) if measured is None else (TreePlan(folder, (measured,), ()), [])


def _measure(full: str, rel: str, info: os.stat_result, open_file: Callable[[str, str], tuple[int, os.stat_result]], root_real: str,
             problems: list[str]) -> TreeFile | None:
    from threeds_mcp.server.results import Refused  # noqa: PLC0415 - kept out of module scope: results imports nothing from here

    try:
        fd, opened = open_file(root_real, full)
    except Refused as exc:
        problems.append(f"{rel}: {exc}")
        return None
    sha256, sha1, count = hashlib.sha256(), hashlib.sha1(usedforsecurity=False), 0  # noqa: S324 - the listed hashes are SHA-1
    try:
        while True:
            piece = os.read(fd, READ_CHUNK)
            if not piece:
                break
            sha256.update(piece)
            sha1.update(piece)
            count += len(piece)
    except OSError as exc:
        problems.append(f"{rel}: cannot read ({exc.strerror})")
        return None
    finally:
        os.close(fd)
    if count != opened.st_size:
        problems.append(f"{rel}: changed while it was read")
        return None
    return TreeFile(rel, full, count, sha256.hexdigest(), sha1.hexdigest(), opened.st_mtime_ns, opened.st_dev, opened.st_ino)


def check_hash_list(plan: TreePlan, listed: Mapping[str, str]) -> list[str]:
    """Compare the plan with a list of ``relative path -> SHA-1`` (A2: Guy's list). Every difference is named: a file with another
    hash, a file the list lacks, a listed file the folder lacks. Empty means what is copied is what was listed."""
    wanted = {_norm(k): v.strip().lower() for k, v in listed.items()}
    have = {f.rel: f.sha1 for f in plan.files}
    problems = [f"{rel}: SHA-1 differs from the list" for rel in sorted(have) if rel in wanted and have[rel] != wanted[rel]]
    problems += [f"{rel}: not in the hash list" for rel in sorted(have) if rel not in wanted]
    problems += [f"{rel}: in the hash list, not in the folder" for rel in sorted(wanted) if rel not in have]
    return problems


def _norm(rel: str) -> str:
    rel = rel.replace("\\", "/")
    return rel[2:] if rel.startswith("./") else rel  # a prefix, not lstrip's character set: "./.hidden/x" keeps its dot


def bad_names(plan: TreePlan, sd_folder: str, mac_refusal: Callable[[str], Settled | link.Settled | None], *, walls: bool = True) -> list[str]:
    """Names that cannot be copied, each with its reason: the path rules, the console's wall (as if ``sd_folder`` were granted),
    the Mac's wall (``mac_refusal`` gets the console path), and two names that FAT would treat as one. ``walls`` False: the two
    name checks only (an FTP copy asks its own fence per file and leaves out what it refuses)."""
    out: list[str] = []
    seen: dict[str, str] = {}
    for rel in (*plan.folders, *(f.rel for f in plan.files)):
        dest = f"{sd_folder}/{rel}"
        try:
            canonical(f"sdmc:{dest}")
        except PathError as exc:
            out.append(f"{rel}: {exc}")
            continue
        refusal = mac_refusal(dest)
        if refusal is not None:
            out.append(f"{rel}: {refusal.message}")
        elif walls and not wall_allows("write", dest, [sd_folder]):
            out.append(f"{rel}: the console's wall refuses this name")
        folded = dest.casefold()
        if folded in seen:
            out.append(f"{rel}: the same name as {seen[folded]} on a FAT card")
        seen[folded] = rel
    return out


# ---- the console side of the job ----------------------------------------------------------------------------------------------
class TreeOps(Protocol):
    """What the job needs from a console. ``LinkTreeOps`` is the real one; a test passes a model of a card."""

    def stat(self, path: str) -> Settled: ...
    def hash(self, path: str) -> Settled: ...
    def mkdir(self, path: str) -> Settled: ...
    def free(self) -> Settled: ...
    def status(self) -> Settled: ...
    def on_charger(self) -> bool: ...
    def grants(self) -> list[str] | None: ...
    def write(self, dest: str, file: TreeFile, stop: Callable[[], bool], progress: Callable[[int], None]) -> Settled: ...
    def close(self) -> None: ...


class LinkTreeOps:
    """``TreeOps`` over one ``Link`` (its own, so the job outlives the tool call that started it)."""

    def __init__(self, lk: link.Link, root: str | None = None) -> None:
        self.root = root  # the checked source folder: with it, a send re-checks and holds the file it opens (re-check N5)
        self.link = lk  # no ``set_limit`` on purpose: every op here passes its own reconnect window (``PAUSE_S``), so the job never uses a default
        self.fs = FsOps(lk)

    def stat(self, path: str) -> Settled:
        return self.fs.stat(path)

    def hash(self, path: str) -> Settled:
        return self.fs.hash(path)

    def mkdir(self, path: str) -> Settled:
        return self.fs.mkdir(path, None, PAUSE_S)

    def free(self) -> Settled:
        return self.fs.free()

    def status(self) -> Settled:
        return self.fs.status()

    def on_charger(self) -> bool:
        """True when an exact picture of the top screen shows the HOME Menu's plug sign. No picture, or no plug: False."""
        for look in range(PLUG_LOOKS):
            if look:
                SYSTEM_CLOCK.sleep(PLUG_PAUSE_S)
            settled = self.link.read_only(frames.ROLE_CONTROL, lambda client: client.shot_exact(frames.SCREEN_TOP))
            if settled.kind is not ResultKind.OK:
                return False
            if (top := settled.value.pixels.get("top")) is not None and plug_sign(top) is not None:  # type: ignore[union-attr]
                return True
        return False

    def grants(self) -> list[str] | None:
        settled = GrantView().refresh(self.link)
        return list(settled.value) if settled.kind is ResultKind.OK else None  # type: ignore[call-overload]

    def write(self, dest: str, file: TreeFile, stop: Callable[[], bool], progress: Callable[[int], None]) -> Settled:
        try:
            source = self._open_source(file)
        except SourceChanged as exc:
            return link._failed("source_changed", "nothing_sent", str(exc))
        with source:
            return self.fs.write_source(dest, source, None, resume_first=True, max_resumes=MAX_FILE_RESUMES, reconnect_s=PAUSE_S,
                                        stop=stop, progress=progress)

    def _open_source(self, file: TreeFile) -> FileSource:
        """The upload source for ``file``. With the folder known, the file is opened through the scan's own checks (no link, one hard
        link, inside the folder, not a secret) and must be the very inode the scan hashed; that descriptor is what is sent from."""
        if self.root is None or not (file.dev or file.ino):  # fail closed: a send never falls back to opening by name
            raise SourceChanged(f"{file.rel}: no checked folder or recorded file identity to send from")
        from threeds_mcp.server.results import Refused  # noqa: PLC0415 - as in ``_measure``

        try:
            fd, opened = open_tree_file(self.root, file.src)
        except (Refused, OSError) as exc:
            raise SourceChanged(f"{file.rel}: {exc}") from exc
        if (opened.st_dev, opened.st_ino) != (file.dev, file.ino):
            os.close(fd)
            raise SourceChanged(f"{file.rel}: the file is not the one the scan hashed (replaced by another file or a link)")
        return FileSource(file.src, file.size, file.sha256, fd=fd)

    def close(self) -> None:
        self.link.close()


# ---- the preflight ----------------------------------------------------------------------------------------------------------------
def battery_problems(status: frames.Status) -> list[str]:
    """The battery rule of a folder copy: the charger or 50 %."""
    problems: list[str] = []
    if "battery_pct" not in status.carried or "battery_pct" in status.unread:
        problems.append("battery_unreadable: the battery level is not reported")
    elif status.battery_pct is not None and status.battery_pct < MIN_BATTERY_PCT:
        if "charging" not in status.carried or "charging" in status.unread:
            problems.append(f"battery_low: {status.battery_pct} % and the charging state is not reported")
        elif status.charging is False:
            problems.append(f"battery_low: {status.battery_pct} % and not charging (needs {MIN_BATTERY_PCT} % or the charger)")
    return problems


def plug_sign(top: Any) -> str | None:
    """The words for the plug sign on an exact picture of the top screen (``screens.image.Pixels``), or None."""
    from threeds_mcp.screens.image import Region  # noqa: PLC0415 - the screens import this package

    if (top.width, top.height) != (400, 240):
        return None
    return PLUG_SIGNS.get(hashlib.sha256(top.crop(Region(*PLUG_BOX)).rgb).hexdigest())


def without_seen_plug(problems: list[str], ops: TreeOps) -> list[str]:
    """``problems`` without "the battery level is not reported" when the HOME Menu shows the plug: a module that cannot report
    the battery still shows it on the screen (Guy, 2026-12-30). A level the console did report is never overruled."""
    if not any(p.startswith("battery_unreadable") for p in problems):
        return problems
    if ops.on_charger():
        return [p for p in problems if not p.startswith("battery_unreadable")]
    return [f"{p}, and the top screen shows no HOME Menu with the plug sign (put it on its charger, at the HOME Menu)"
            if p.startswith("battery_unreadable") else p for p in problems]


def tree_problems(status: frames.Status) -> list[str]:
    """Why a folder copy should not start, from one STATUS (PLAN 6.6 step 1): the link healthy, the charger or 50 % battery,
    input and debugger disarmed. A reading the console does not carry counts against it: a go needs the evidence."""
    problems: list[str] = []
    if status.state_flags & STATE_INERT:
        problems.append("link_inert: the fork reports that it is inert")
    if status.state_flags & STATE_PAUSED:
        problems.append("link_paused: the fork paused after a failed start")
    problems += battery_problems(status)
    for name in ("input_arm", "debugger_arm"):
        if name not in status.carried or name in status.unread:
            problems.append(f"{name}_unreadable: whether {name.split('_')[0]} is armed is not reported")
        elif getattr(status, name):
            problems.append(f"{name.split('_')[0]}_armed: turn it off before a folder copy (it slows the Wi-Fi to SD rate)")
    if status.call_seconds > link.STALL_S:
        problems.append(f"call_stalled: one SD or AM call has run for {status.call_seconds} s")
    return problems


@dataclass
class Preflight:
    """The preflight's answer. ``refusal`` is a wall's REFUSED ``Settled`` (not granted, path policy); ``failure`` a read that
    FAILED (nothing was changed); ``problems`` the no-go reasons; ``to_send`` the bytes still to send."""

    refusal: Settled | None = None
    failure: Settled | None = None
    problems: list[str] = field(default_factory=list)
    to_send: int = 0
    free: int = 0


def names_of(rels: Sequence[str]) -> str:
    """The count and the first ten names."""
    return f"{len(rels)} files: " + ", ".join(rels[:10]) + (", ..." if len(rels) > 10 else "")


def preflight(plan: TreePlan, sd_folder: str, ops: TreeOps, wall: Wall, grants: Sequence[str], replace: str = "yes") -> Preflight:
    """Steps 1 of PLAN 6.6 that need the console: the target folder's wall (a refusal names the folder to ask about), every name
    through the wall, STATUS, ``FS_STAT`` of every file (what is already there), and ``FS_FREE``. Read-only.

    ``replace`` is the word of ``TreeJob``: with ``"no"`` a file that is there with another size refuses the whole plan; with
    ``"skip"`` a file that is there counts nothing."""
    result = Preflight()
    result.refusal = wall("mkdir", sd_folder, grants)
    if result.refusal is not None:
        return result
    for rel in plan.folders:
        if (refusal := wall("mkdir", f"{sd_folder}/{rel}", grants)) is not None:
            result.problems.append(f"{rel}: {refusal.message}")
    for item in plan.files:
        if (refusal := wall("write", f"{sd_folder}/{item.rel}", grants)) is not None:
            result.problems.append(f"{item.rel}: {refusal.message}")
    if result.problems:
        return result
    status = ops.status()
    if status.kind is not ResultKind.OK:
        result.failure = status
        return result
    result.problems += without_seen_plug(tree_problems(status.value), ops)  # type: ignore[arg-type]
    other: list[str] = []
    for item in plan.files:
        found = ops.stat(f"{sd_folder}/{item.rel}")
        if found.kind is ResultKind.OK and not found.value.is_dir and replace != "yes" and (  # type: ignore[union-attr]
                replace == "skip" or found.value.size != item.size):  # type: ignore[union-attr]
            if replace == "no":
                other.append(item.rel)
            continue
        if found.kind is ResultKind.OK and not found.value.is_dir and found.value.size == item.size:  # type: ignore[union-attr]
            continue  # the job hashes it; counted as already there
        if found.kind is ResultKind.OK and found.value.is_dir:  # type: ignore[union-attr]
            result.problems.append(f"{item.rel}: is a folder on the card")
        elif found.kind is ResultKind.OK or (found.kind is ResultKind.FAILED and found.code == "not_found"):
            result.to_send += item.size
        else:
            result.failure = found
            return result
    if other:
        result.problems.append(f"exists: the card has other content under these names, nothing was written ({names_of(other)}); "
                               'say replace="yes" or replace="skip"')
    free = ops.free()
    if free.kind is not ResultKind.OK:
        result.failure = free
        return result
    result.free = free.value[0]  # type: ignore[index]
    need = result.to_send + plan.largest + FREE_MARGIN
    if result.free < need:
        result.problems.append(f"space_low: {result.free // (1 << 20)} MB free, {need // (1 << 20)} MB needed "
                               f"({result.to_send // (1 << 20)} MB to send, the largest file and 64 MB)")
    return result


# ---- the job ---------------------------------------------------------------------------------------------------------------------
class TreeJob:
    """One folder copy. ``run()`` blocks until the job ends; ``snapshot()`` and ``cancel()`` may be called from any thread."""

    kind = "folder copy"  # ``TreeJobs`` also holds a module update (``server.moduleupdate.UpdateJob``): texts name the kind

    def __init__(self, job_id: str, plan: TreePlan, sd_folder: str, ops: TreeOps, *, wall: Wall, grants: Sequence[str],
                 clock: Any = SYSTEM_CLOCK, on_unknown: Callable[[str], None] | None = None, report_dir: Path | None = None,
                 pause_s: float = PAUSE_S, poll_s: float = POLL_S, latched: Callable[[], str | None] | None = None,
                 on_end: Callable[[], None] | None = None, replace: str = "yes") -> None:
        """``replace``, for a file that is already on the card with other content: ``"yes"`` writes over it; ``"no"`` ends the
        job before anything is written; ``"skip"`` leaves every file that is there alone, whatever it holds."""
        if replace not in ("no", "skip", "yes"):
            raise ValueError(f"replace is no, skip or yes, not {replace!r}")
        self.job_id, self.plan, self.sd_folder, self.ops = job_id, plan, sd_folder, ops
        self._notes = lastwrite.here()  # read here: the job's own thread does not carry the console's id
        self.replace = replace
        self._there: set[str] = set()  # "no" and "skip": settled before anything was written, neither sent nor proven again
        self.left = self.left_other = 0  # "skip": files left alone, and how many of them have another size
        self.wall, self.grants, self.clock, self.on_unknown = wall, list(grants), clock, on_unknown
        self.report_dir, self.pause_s, self.poll_s = report_dir, pause_s, poll_s
        self.on_end = on_end  # called once when the job thread ends, whatever happened (the bulk lock is given back there)
        self.latched = latched  # the gate's latch read: a latch means no more changes until a human has looked
        self._latch_reason = ""
        self._latch_polled = 0.0
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.state, self.phase, self.code, self.message = "pending", "", "", ""
        self.files_done = self.skipped = self.drops = self.sent = 0
        self.bytes_done = 0  # bytes of finished files (skipped ones included)
        self.cur_bytes = 0  # bytes of the file in flight
        self.current = ""
        self.started = self.ended = 0.0
        self.paused_total = 0.0
        self.paused_since: float | None = None
        self.notice = ""  # what the user must hear about the link (the console came back low on memory): shown before the job settles anything
        self.in_flight = ""  # a state-changing call is out for this path
        self.latching = False  # the job's own UNKNOWN is being handed to ``on_unknown`` (in_flight is already clear by then)
        self.lines: dict[str, dict[str, Any]] = {f.rel: {"path": f.rel, "size": f.size, "sha256": f.sha256, "status": "pending"} for f in plan.files}
        self.mismatches: list[str] = []
        self._last_pos: int | None = None

    # ---- outside views
    @property
    def active(self) -> bool:
        return self.state not in TERMINAL

    def cancel(self) -> None:
        """Ask the job to stop at the next piece or step. The part file is kept; nothing on the card is removed."""
        self._stop.set()

    def _halt(self) -> bool:
        """True when the job must stop: cancelled, or the console is latched (read now). A latch sets the stop flag, so a write in
        flight stops at its next piece and every wait ends."""
        if self._stop.is_set():
            return True
        if self.latched is not None and (reason := self.latched()):
            self._latch_reason = str(reason)
            self._stop.set()
            return True
        return False

    def _halt_piece(self) -> bool:
        """``_halt`` for the upload's per-piece stop callback: the latch is read at most every ``LATCH_POLL_S`` real seconds."""
        if self._stop.is_set():
            return True
        now = time.monotonic()
        if now - self._latch_polled < LATCH_POLL_S:
            return False
        self._latch_polled = now
        return self._halt()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = self.clock.now()
            end = self.ended if self.ended else now
            active_s = max(end - self.started - self.paused_total - (now - self.paused_since if self.paused_since is not None else 0.0), 0.0) if self.started else 0.0
            rate = self.sent / active_s if active_s > 0 and self.sent else 0.0
            done = self.bytes_done + self.cur_bytes
            left = max(self.plan.total_bytes - done, 0)
            return {"job_id": self.job_id, "state": self.state, "phase": self.phase, "code": self.code or None, "message": self.message,
                    "files_done": self.files_done, "files_total": len(self.plan.files), "skipped": self.skipped,
                    "bytes_done": done, "bytes_total": self.plan.total_bytes, "rate_bytes_s": round(rate),
                    "eta_s": round(left / rate) if rate > 0 and self.state == "running" else None, "current": self.current or None,
                    "drops": self.drops, "waiting_for_link_s": round(now - self.paused_since) if self.paused_since is not None else 0,
                    "mismatches": list(self.mismatches), "sd_folder": self.sd_folder, "notice": self.notice or None}

    # ---- the run
    def run(self) -> None:
        """The whole job. Never raises: an unexpected error ends it (UNKNOWN when a change was out, else failed)."""
        with self._lock:
            self.state, self.started, self.phase = "running", self.clock.now(), "folders"
        try:
            if (self.replace == "yes" or self._look()) and self._folders() and self._files() and self._proof():
                self._end("done", "", self._done_message())
        except Exception as exc:  # noqa: BLE001 - a job thread must end with a state, never silently
            LOG.exception("folder copy %s ended with an error", self.job_id)  # a failed latch must reach the log (M6c re-check 2 R2-N4)
            text = f"unexpected {type(exc).__name__}: {exc}"
            if self.in_flight:
                self._unknown("internal_after_send", f"{self.in_flight} may have changed: {text}")
            else:
                self._end("failed", "internal", text)
        finally:
            try:
                self.ops.close()
            except Exception:  # noqa: BLE001, S110 - the link is being dropped; nothing more to do with it
                pass
            if self.on_end is not None:
                try:
                    self.on_end()
                except Exception:  # noqa: BLE001 - the job is over; a failed hand-back must not hide its state
                    LOG.exception("folder copy %s: the end hook failed", self.job_id)

    def _done_message(self) -> str:
        copied = len(self.plan.files) - len(self._there)
        text = f"{copied} files copied and proven by read-back"
        if self.left:
            text = f"{self.left} files already on the card were left as they are ({self.left_other} of another size); {text}"
        elif self._there:
            text = f"{len(self._there)} files were already on the card with the same content; {text}"
        return text

    def _look(self) -> bool:
        """``"no"`` and ``"skip"``: what is already on the card, asked before the first folder or file is made. With ``"no"``
        an equal size is hashed here, and one difference ends the job."""
        with self._lock:
            self.phase = "check"
        other: list[str] = []
        for item in self.plan.files:
            dest = f"{self.sd_folder}/{item.rel}"
            self._set(current=item.rel)
            found = self._retry(lambda p=dest: self.ops.stat(p))  # type: ignore[misc]
            if found is None:
                return False
            if found.kind is not ResultKind.OK:
                if found.kind is ResultKind.FAILED and found.code == "not_found":
                    continue
                return self._fail_from(found, dest)
            if found.value.is_dir:  # type: ignore[union-attr]
                return self._end("failed", "is_dir", f"{dest} is a folder on the card")
            if self.replace == "skip":
                self._keep(item, "left", other_size=found.value.size != item.size)  # type: ignore[union-attr]
                continue
            if found.value.size == item.size:  # type: ignore[union-attr]
                digest = self._retry(lambda p=dest: self.ops.hash(p))  # type: ignore[misc]
                if digest is None:
                    return False
                if digest.kind is not ResultKind.OK:
                    return self._fail_from(digest, dest)
                if digest.value == (item.sha256, item.size):  # type: ignore[comparison-overlap]
                    self.lines[item.rel].update(sd_size=item.size, sd_sha256=item.sha256, match=True)
                    self._keep(item, "skipped")
                    continue
            other.append(item.rel)
        if other:
            return self._end("failed", "exists", f"the card has other content under these names, nothing was written "
                             f'({names_of(other)}); say replace="yes" or replace="skip"')
        return True

    def _keep(self, item: TreeFile, status: str, *, other_size: bool = False) -> None:
        """``item`` is on the card and is not sent."""
        with self._lock:
            self._there.add(item.rel)
            self.files_done += 1
            self.skipped += 1
            self.bytes_done += item.size
            self.lines[item.rel]["status"] = status
            if status == "left":
                self.left += 1
                self.left_other += other_size

    def _ancestors(self) -> list[str]:
        parts = self.sd_folder.strip("/").split("/")
        return ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]

    def _folders(self) -> bool:
        for path in (*self._ancestors(), *(f"{self.sd_folder}/{rel}" for rel in self.plan.folders)):
            self._set(current=path)
            found = self._retry(lambda p=path: self.ops.stat(p))  # type: ignore[misc]
            if found is None:
                return False
            if found.kind is ResultKind.OK:
                if found.value.is_dir:  # type: ignore[union-attr]
                    continue
                return self._end("failed", "is_file", f"{path} is a file where a folder is needed")
            if not (found.kind is ResultKind.FAILED and found.code == "not_found"):
                return self._fail_from(found, path)
            refusal = self.wall("mkdir", path, self.grants)
            if refusal is not None:
                return self._end("failed", refusal.code, f"{path}: {refusal.message}")
            if not self._noted(lambda: lastwrite.note_unknown(self._notes, lastwrite.FILE_SLOT, "a folder is being made")):
                return False
            made = self._retry(lambda p=path: self.ops.mkdir(p), changing=path)  # type: ignore[misc]
            if made is None:
                return False
            if made.kind is not ResultKind.OK and not (made.kind is ResultKind.FAILED and made.code == "exists"):
                return self._fail_from(made, path)
        return True

    def _noted(self, note: Callable[[], None]) -> bool:
        """Write the note of the next write. False ends the job: nothing is sent that no note describes."""
        try:
            note()
        except OSError:
            return self._end("failed", "state_dir_unusable", "the note of the last write could not be kept on this Mac, so nothing more was sent")
        return True

    def _files(self) -> bool:
        with self._lock:
            self.phase = "files"
        for item in self.plan.files:
            if not self._file(item):
                return False
        return True

    def _file(self, item: TreeFile) -> bool:
        if item.rel in self._there:
            return True
        dest = f"{self.sd_folder}/{item.rel}"
        self._set(current=item.rel, cur_bytes=0)
        attempts = 0
        stood = False  # a file was seen here on any try: a failed try may have deleted it, the note must still say so
        while True:
            if self._halt():
                return self._stopped()
            found = self._retry(lambda: self.ops.stat(dest))
            if found is None:
                return False
            stood = stood or found.kind is ResultKind.OK
            if found.kind is ResultKind.OK:
                if found.value.is_dir:  # type: ignore[union-attr]
                    return self._end("failed", "is_dir", f"{dest} is a folder on the card")
                if self.replace == "skip":  # it appeared after the look
                    self._keep(item, "left", other_size=found.value.size != item.size)  # type: ignore[union-attr]
                    return True
                if self.replace == "no" and found.value.size != item.size:  # type: ignore[union-attr]
                    return self._end("failed", "exists", f"{dest} appeared on the card with another size; it was not touched")
                if found.value.size == item.size:  # type: ignore[union-attr]
                    digest = self._retry(lambda: self.ops.hash(dest))
                    if digest is None:
                        return False
                    if digest.kind is not ResultKind.OK:
                        return self._fail_from(digest, dest)
                    if digest.value == (item.sha256, item.size):  # type: ignore[comparison-overlap]
                        with self._lock:
                            self.files_done += 1
                            self.skipped += 1
                            self.bytes_done += item.size
                            self.lines[item.rel]["status"] = "skipped"
                        return True
                    if self.replace == "no":
                        return self._end("failed", "exists", f"{dest} appeared on the card with other content; it was not touched")
            elif not (found.kind is ResultKind.FAILED and found.code == "not_found"):
                return self._fail_from(found, dest)
            if (refusal := self.wall("write", dest, self.grants)) is not None:
                return self._end("failed", refusal.code, f"{dest}: {refusal.message}")
            if (changed := self._source_changed(item)) is not None:
                return self._end("failed", "source_changed", changed)
            if self._halt():  # a latch or cancel that landed during the stat or hash: no FS_WRITE_BEGIN goes out
                return self._stopped()
            self._last_pos = None
            before = lastwrite.BEFORE_YES if stood else lastwrite.before_word(found)
            if not self._noted(lambda: lastwrite.note_put(self._notes, dest, item.sha256, item.size, before)):
                return False
            with self._lock:
                self.in_flight = dest
            written = self.ops.write(dest, item, self._halt_piece, self._progress)
            with self._lock:
                self.in_flight = ""
            if written.kind is ResultKind.OK:
                resumes = written.value.get("resumes", 0) if isinstance(written.value, dict) else 0
                with self._lock:
                    self.files_done += 1
                    self.bytes_done += item.size
                    self.cur_bytes = 0
                    self.drops += resumes
                    self.lines[item.rel]["status"] = "written"
                return True
            if written.kind is ResultKind.UNKNOWN:
                return self._unknown(written.code, f"{dest}: {written.message}")
            if self._stop.is_set() and written.kind is ResultKind.FAILED:
                return self._stopped()
            if written.kind is ResultKind.FAILED and written.code in RETRY_CODES:
                attempts += 1
                if attempts >= MAX_FILE_ATTEMPTS:  # the link is up and the console keeps giving the same answer: waiting cannot help
                    return self._end("failed", written.code, f"the write failed {attempts} times ({written.code}) for {dest}: "
                                     f"{written.message or written.code}")
                with self._lock:
                    self.drops += 1
                if not self._wait_link():
                    return False
                continue  # step 3 again for this file: stat, hash, the resume
            return self._fail_from(written, dest)

    def _proof(self) -> bool:
        with self._lock:
            self.phase, self.cur_bytes = "proof", 0
        for item in self.plan.files:
            if item.rel in self._there:
                continue
            self._set(current=item.rel)
            dest = f"{self.sd_folder}/{item.rel}"
            line = self.lines[item.rel]
            found = self._retry(lambda: self.ops.stat(dest))
            if found is None:
                return False
            digest = None
            if found.kind is ResultKind.OK and not found.value.is_dir:  # type: ignore[union-attr]
                digest = self._retry(lambda: self.ops.hash(dest))
                if digest is None:
                    return False
            if found.kind is ResultKind.FAILED and found.code != "not_found":
                return self._fail_from(found, dest)
            if digest is not None and digest.kind is not ResultKind.OK:
                return self._fail_from(digest, dest)
            sd_sha, sd_size = digest.value if digest is not None else (None, None)  # type: ignore[misc]
            line.update(sd_size=sd_size, sd_sha256=sd_sha, match=(sd_sha, sd_size) == (item.sha256, item.size))
            if not line["match"]:
                self.mismatches.append(item.rel)
        if self.mismatches:
            return self._end("failed", "mismatch", f"{len(self.mismatches)} files do not match their source: " + ", ".join(self.mismatches[:20]))
        return True

    # ---- helpers
    def _set(self, **fields: Any) -> None:
        with self._lock:
            for name, value in fields.items():
                setattr(self, name, value)

    def _progress(self, pos: int) -> None:
        with self._lock:
            if self._last_pos is not None and pos > self._last_pos:
                self.sent += pos - self._last_pos
            self._last_pos = pos
            self.cur_bytes = pos

    def _source_changed(self, item: TreeFile) -> str | None:
        try:
            info = os.stat(item.src)
        except OSError as exc:
            return f"{item.rel}: cannot read the source ({exc.strerror})"
        if info.st_size != item.size or info.st_mtime_ns != item.mtime_ns:
            return f"{item.rel}: the source changed after the scan"
        return None

    def _retry(self, call: Callable[[], Settled], changing: str = "") -> Settled | None:
        """Run ``call`` until its answer is not a lost link. None: the job has ended (cancelled, paused, unknown, failed). A
        state-changing call (``changing`` names its path) that ends UNKNOWN ends the job UNKNOWN."""
        while True:
            if self._halt():
                self._stopped()
                return None
            with self._lock:
                self.in_flight = changing
            settled = call()
            with self._lock:
                self.in_flight = ""
            if settled.kind is ResultKind.UNKNOWN:
                self._unknown(settled.code, f"{changing or 'a read'}: {settled.message}")
                return None
            if settled.kind is ResultKind.FAILED and (settled.code in LOSS_CODES or (changing and settled.code in RETRY_CODES)):
                with self._lock:
                    self.drops += 1
                if not self._wait_link():
                    return None
                continue
            return settled

    def _wait_link(self) -> bool:
        """The link dropped: ask for it every ``poll_s`` for up to ``pause_s``. True when it is back (the grants read again);
        False after the job ended as ``paused``, ``cancelled`` or ``failed``."""
        t0 = self.clock.now()
        with self._lock:
            self.paused_since = t0
        try:
            while True:
                if self._halt():
                    return self._stopped() and False
                answer = self.ops.status()
                if answer.kind is ResultKind.OK:
                    words = low_memory_notice(answer.value)  # type: ignore[arg-type]
                    if words:  # PLAN 4.4: tell the user the cause and the way out before the job goes on, pauses or cancels
                        with self._lock:
                            self.notice = words
                    fresh = self.ops.grants()
                    if fresh is not None:
                        self.grants = fresh
                    return True
                if answer.kind is ResultKind.REFUSED or (answer.kind is ResultKind.FAILED and answer.code in NO_WAIT_CODES):  # not paired, inert, a key gone or changed: waiting will not help
                    return self._end("failed", answer.code, f"the link cannot be used: {answer.message}") and False
                if self.clock.now() - t0 >= self.pause_s:
                    self._end("paused", "link_lost", f"paused, link lost: no connection for {self.pause_s / 60:g} minutes; "
                              "call n3ds_tree_put again with the same arguments to continue" + (f". {self.notice}" if self.notice else ""))
                    return False
                self.clock.sleep(self.poll_s)
        finally:
            with self._lock:
                self.paused_total += self.clock.now() - t0
                self.paused_since = None

    def _fail_from(self, settled: Settled, path: str) -> bool:
        if settled.kind is ResultKind.UNKNOWN:
            return self._unknown(settled.code, f"{path}: {settled.message}")
        return self._end("failed", settled.code, f"{path}: {settled.message or settled.code}")

    def _unknown(self, code: str, message: str) -> bool:
        reason = f"folder copy {self.job_id}: {message}"
        with self._lock:
            self.latching = True
        try:  # latch first: until the latch is on disk or with the guard the job still counts as running (the gate refuses `busy`)
            if self.on_unknown is not None:
                self.on_unknown(reason)
        finally:
            self._end("unknown", code, message)
        return False

    def _stopped(self) -> bool:
        if self._latch_reason:
            return self._end("cancelled", "latch_set", f"stopped after {self.files_done} of {len(self.plan.files)} files: the console is "
                             f"latched ({self._latch_reason}); nothing more is sent. A human clears the latch, then call n3ds_tree_put again")
        return self._end("cancelled", "cancelled", f"cancelled after {self.files_done} of {len(self.plan.files)} files; "
                         "a part file is kept and nothing was removed")

    def _end(self, state: str, code: str, message: str) -> bool:
        """Set a terminal state once and write the report. Returns True only for ``done`` (so ``return self._end(...)`` reads right)."""
        with self._lock:
            if self.state in TERMINAL:
                return state == "done" and self.state == "done"
            self.state, self.code, self.message, self.ended = state, code, message, self.clock.now()
            self.current = ""
        self._write_report()
        return state == "done"

    def _write_report(self) -> None:
        if self.report_dir is None:
            return
        body = {"job_id": self.job_id, "state": self.state, "code": self.code, "message": self.message, "sd_folder": self.sd_folder,
                "files": len(self.plan.files), "bytes": self.plan.total_bytes, "skipped": self.skipped, "drops": self.drops,
                "mismatches": self.mismatches, "lines": list(self.lines.values())}
        target = self.report_dir / "tree-report.json"
        temp = target.with_suffix(".tmp")
        try:
            temp.write_text(json.dumps(body, indent=1))
            os.replace(temp, target)
        except OSError as exc:
            with self._lock:
                self.message += f" (the report could not be written: {exc.strerror})"


# ---- the registry ----------------------------------------------------------------------------------------------------------------------
class TreeJobs:
    """The folder copies of this server. At most one runs at a time (the console has one bulk connection)."""

    def __init__(self, thread_factory: Callable[..., threading.Thread] = threading.Thread) -> None:
        self._lock = threading.Lock()
        self._jobs: dict[str, TreeJob] = {}
        self._order: list[str] = []
        self._thread_factory = thread_factory
        self._threads: dict[str, threading.Thread] = {}

    @staticmethod
    def new_id() -> str:
        return f"tree-{time.strftime('%H%M%S')}-{secrets.token_hex(2)}"

    def running(self) -> TreeJob | None:
        with self._lock:
            return next((j for j in self._jobs.values() if j.active), None)

    def get(self, job_id: str | None) -> TreeJob | None:
        with self._lock:
            if job_id:
                return self._jobs.get(job_id)
            return self._jobs[self._order[-1]] if self._order else None

    def start(self, job: TreeJob) -> threading.Thread:
        """Register ``job`` and run it in its own thread."""
        with self._lock:
            self._jobs[job.job_id] = job
            self._order.append(job.job_id)
        try:
            thread = self._thread_factory(target=job.run, name=job.job_id, daemon=True)
            thread.start()
        except BaseException:  # no thread will ever end it: a job left registered keeps the console BUSY
            with self._lock:
                del self._jobs[job.job_id]
                self._order.remove(job.job_id)
            raise
        self._threads[job.job_id] = thread
        return thread

    def shutdown(self, wait_s: float = 3.0) -> tuple[TreeJob, str] | None:
        """The server is exiting (M6c re-check N8, R2-N5): cancel the running job and wait up to ``wait_s`` real seconds for its thread.
        Returns ``(job, path)`` when the job is still active afterwards and a change was out (``in_flight``, ``path`` read once) or its
        own UNKNOWN was still being latched (``path`` is then ""), so the caller must latch; None when nothing ran, the job ended, or it
        was only between changes (a part file at most)."""
        job = self.running()
        if job is None:
            return None
        job.cancel()
        thread = self._threads.get(job.job_id)
        if thread is not None:
            thread.join(wait_s)
        with job._lock:
            path, latching = job.in_flight, job.latching
        return (job, path) if job.active and (path or latching) else None
