"""Copies over FTP as background jobs: any size, whole folders, both ways (FULL-FTP-PLAN sections 3 and 4).

The jobs fit ``TreeJobs`` as ``TreeJob`` does. Every rule comes in as a call in :class:`JobRules`; this module imports no
policy, no gate and no route.

A download (:class:`FtpGetJob`) is one walk of the card, a plan of the Mac's names, two checks (free space, the caller's
``check_target``) and then one file at a time into a part name, which is renamed once its length and the card's size agree.
It never overwrites a file on the Mac. Each finished file goes into the console's done list (``ftprecord``), so the same call
goes on with a paused or cancelled download: a file is left out only when the card's size and the Mac's copy (size and
SHA-256) still match the list and it is not a save. A drop is not a result: the job tries every ``RETRY_S`` for ``PAUSE_S`` and goes on,
by ``REST`` where that is safe (never a save, never a file up to ``RESUME_MIN``); after that it is ``paused``. A silent
listener, another program's greeting or our own app push ends it ``paused`` after one look. No name from the card goes into
a message, a snapshot or a log: the names are in the list file beside the copy.

An upload (:class:`FtpPutJob`) looks at everything on the card first, then sends one file at a time with the safe put of
``ftpput`` (temporary name, check, swap). ``rules.prove`` runs on every new connection before a change, ``rules.may_change``
before each file and folder. The same words go on by the done list. After a drop during a rename the job finds out what
happened before anything else; when it cannot, the console is latched (``rules.on_unknown``). A temporary file whose
``STOR`` was dropped is not touched for ``LITTER_WAIT_S``, because ftpd's old session may still write it.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from threeds_mcp.files.ftpconn import ABORTED_426, LOCAL, NO_SPACE, STOPPED, Absent, Done, Fault, FtpConn, Result
from threeds_mcp.files.ftpput import LOOK_GAP_S, NO_RECORD, TEMP_MARK, Found, PutEnv, _look_all, _Put
from threeds_mcp.files.ftprecord import DoneList, RecordError, drop_done, put_recorder, read_done, write_done, write_report
from threeds_mcp.files.local import Refused, open_tree_file
from threeds_mcp.files.treejob import LATCH_POLL_S, PAUSE_S, TERMINAL, TreeFile, TreePlan, names_of
from threeds_mcp.link.client import SYSTEM_CLOCK
from threeds_mcp.server import lastwrite
from threeds_mcp.server.results import Reason, ResultClass, ToolResult

LOG = logging.getLogger(__name__)
CLOCK: Any = SYSTEM_CLOCK  # a job takes it when it is made; a test puts a fake one here
AWAKE_ARGV: tuple[str, ...] = ("/usr/bin/caffeinate", "-i", "-w") if sys.platform == "darwin" else ()
RETRY_S = 5.0  # between two tries to connect after a drop
TICK_S = 0.5  # a cancel is seen this often while the job waits
RESUME_MIN = 4 * 1024 * 1024  # up to this size a file is always read from zero
FREE_MARGIN = 64 * 1024 * 1024
MAX_STALLS = 10  # drops in a row with nothing gained
MAX_TRIES = 50  # transfers of one file
HASH_CHUNK = 64 * 1024
LITTER_WAIT_S = 90.0  # a temporary file whose STOR was dropped is left alone this long
CARD_FULL = "card_full"
CARD_REFUSED = "card_refused"  # a write ftpd could not make, for another or an unknown reason
TITLE_ID = re.compile(r"(?<![0-9A-Fa-f])(?:[0-9A-Fa-f]{32}|[0-9A-Fa-f]{16})(?![0-9A-Fa-f])")
NAME_BYTES = 200  # of a name on the Mac: it leaves room for the part name's prefix
PART_PREFIX = ".mcp-part-"
INFO_PREFIX = ".mcp-info-"
LIST_NAME = "3ds-mcp-list"
DROP_KINDS = frozenset({"lost", "short", "deadline", "data_port"})  # a new connection may cure these
PAUSE_KINDS = frozenset({"silent", "not_ftpd"})  # another program has the port: one look
FAIL_KINDS = frozenset({"login", "config", "unsafe"})  # waiting cannot help


@dataclass(frozen=True)
class JobRules:
    """What the job may do, given by the tools. A text answer is a refusal (or the latch's reason); None allows."""

    open: Callable[[], Result[FtpConn]]
    prove: Callable[[FtpConn], str | None]
    tag: Callable[[FtpConn], str | None]
    may_copy: Callable[[str, str], str | None]  # folder, name
    may_change: Callable[[str, str, bool], str | None]  # op, path, exists
    is_save: Callable[[str], bool]
    pushing: Callable[[], bool]
    latched: Callable[[], str | None]
    on_unknown: Callable[[str], object]  # False: the latch is in memory only, the open record must stay


class _FtpJob:
    """What ``TreeJobs`` and the status tool need from a job, and what both directions share: the connection, the latch, the
    end. ``run()`` blocks until the job ends; ``snapshot()`` and ``cancel()`` may be called from any thread."""

    in_flight = ""
    latching = False
    _settling = False  # a swap's finding out: it waits for the console through a cancel or a latch, still bounded by ``PAUSE_S``
    RESUME_WORDS = "make the same call again"

    def __init__(self, job_id: str, console_id: str, rules: JobRules, records: Path, on_end: Callable[[], None] | None) -> None:
        self.job_id, self.console_id, self.rules, self.records, self.on_end = job_id, console_id, rules, records, on_end
        self.clock = CLOCK
        self.state, self.phase, self.code, self.message = "pending", "", "", ""
        self.files_done = self.files_total = self.skipped = self.drops = self.sent = 0
        self.bytes_done = self.bytes_total = self.cur_bytes = 0
        self.started = self.ended = self.paused_total = 0.0
        self.paused_since: float | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._latch_reason = ""
        self._latch_polled = 0.0
        self._verdict: tuple[str, str, str] | None = None
        self._conn: FtpConn | None = None
        self._tag: str | None = None
        self._greeted = False  # a connection has been made: every later one must reach a card with the same tag (or the same lack of one)
        self._dropped = False
        self._phase_before = ""

    # ---- outside views
    @property
    def active(self) -> bool:
        return self.state not in TERMINAL

    def cancel(self) -> None:
        """Ask the job to stop at the next piece or step."""
        self._stop.set()

    def snapshot(self) -> dict[str, Any]:
        """The job's state as the keys ``n3ds_job_status`` reads; it holds counts, never a name from the card."""
        with self._lock:
            now = self.clock.now()
            end = self.ended if self.ended else now
            waited = now - self.paused_since if self.paused_since is not None else 0.0
            active_s = max(end - self.started - self.paused_total - waited, 0.0) if self.started else 0.0
            rate = self.sent / active_s if active_s > 0 and self.sent else 0.0
            done = self.bytes_done + self.cur_bytes
            left = max(self.bytes_total - done, 0)
            return {"job_id": self.job_id, "state": self.state, "phase": self.phase, "code": self.code or None,
                    "message": self.message, "files_done": self.files_done, "files_total": self.files_total,
                    "skipped": self.skipped, "bytes_done": done, "bytes_total": self.bytes_total, "rate_bytes_s": round(rate),
                    "eta_s": round(left / rate) if rate > 0 and self.state == "running" else None, "current": None,
                    "drops": self.drops, "waiting_for_link_s": round(waited), "mismatches": [], "notice": None}

    # ---- the run
    def run(self) -> None:
        """The whole job. Never raises: an unexpected error ends it as failed. The terminal state is set last, once the
        connection is closed and everything of the job is put away."""
        with self._lock:
            self.state, self.started = "running", self.clock.now()
        awake = self._keep_awake()
        try:
            self._work()
        except Exception as exc:  # noqa: BLE001 - a job thread must end with a state, never silently
            what = type(exc).__name__ + (f": {exc.strerror}" if isinstance(exc, OSError) and exc.strerror else "")
            LOG.error("FTP job %s ended with an error (%s)", self.job_id, type(exc).__name__)  # no text of it: it may name a file
            self._finish("failed", "internal", f"unexpected {what}")
        finally:
            try:
                if self._conn is not None:
                    self._conn.close()
                self._put_away()
            except OSError as exc:
                LOG.error("FTP job %s: putting away failed (%s)", self.job_id, type(exc).__name__)
            finally:
                _let_sleep(awake)
                state, code, message = self._verdict or ("failed", "internal", "the job ended without a result")
                with self._lock:
                    self.state, self.code, self.message, self.ended = state, code, message, self.clock.now()
                if self.on_end is not None:
                    try:
                        self.on_end()
                    except Exception:  # noqa: BLE001 - the job is over; a failed hand-back must not hide its state
                        LOG.exception("FTP job %s: the end hook failed", self.job_id)

    def _keep_awake(self) -> subprocess.Popen[bytes] | None:
        """Hold off the Mac's idle sleep while the job runs; ``-w`` lets go by itself if this process dies."""
        if not AWAKE_ARGV:
            return None
        try:
            return subprocess.Popen([*AWAKE_ARGV, str(os.getpid())], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                    stderr=subprocess.DEVNULL)  # fmt: skip
        except OSError as exc:
            LOG.warning("FTP job %s: the Mac may sleep, caffeinate did not start (%s)", self.job_id, type(exc).__name__)
            return None

    def _work(self) -> None:
        raise NotImplementedError("FULL-FTP lane A")

    def _put_away(self) -> None:
        """What the job leaves behind is settled here, at every kind of end."""

    def _finish(self, state: str, code: str, message: str) -> bool:
        """Keep the first verdict. Returns False, so ``return self._finish(...)`` reads "the job does not go on"."""
        if self._verdict is None:
            self._verdict = (state, code, message)
        return False

    # ---- stopping
    def _halt(self) -> bool:
        """True when the job must stop: cancelled, or the console is latched (read now). Not while a swap is being found out."""
        if self._settling:
            return False
        if self._stop.is_set():
            return True
        if reason := self.rules.latched():
            self._latch_reason = str(reason)
            self._stop.set()
            return True
        return False

    def _halt_piece(self) -> bool:
        """``_halt`` for a transfer's per-piece stop: the latch is read at most every ``LATCH_POLL_S`` seconds."""
        if self._stop.is_set():
            return True
        now = self.clock.now()
        if now - self._latch_polled < LATCH_POLL_S:
            return False
        self._latch_polled = now
        return self._halt()

    def _stopped(self) -> bool:
        done = f"after {self.files_done} of {self.files_total} files"
        if self._latch_reason:
            return self._finish("cancelled", "latch_set", f"stopped {done}: the console is latched ({self._latch_reason}). "
                                f"A human clears the latch, then {self.RESUME_WORDS}")
        return self._finish("cancelled", "cancelled", f"cancelled {done}")

    # ---- the connection
    def _drop(self) -> None:
        """Forget the connection; the next ``_connect`` waits ``RETRY_S`` first."""
        if self._conn is not None:
            self._conn.hard_close()
            self._conn = None
        self._dropped = True
        with self._lock:
            self.drops += 1

    def _connect(self) -> bool:
        """Have a live connection. False: the job has its verdict (stopped, paused or failed)."""
        if self._conn is not None and self._conn.alive:
            return True
        t0 = self.clock.now()
        try:
            while True:
                if self._dropped and not self._sleep(RETRY_S):
                    return self._stopped()
                if self._halt():
                    return self._stopped()
                if self.rules.pushing():
                    return self._finish("paused", "push_open", "paused: an app push to this console is open; nothing was sent. "
                                        f"When it has ended, {self.RESUME_WORDS}")
                opened = self.rules.open()
                if isinstance(opened, Done):
                    conn = opened.value
                    tag = self.rules.tag(conn)
                    refusal = self._greet(conn) if conn.alive and (not self._greeted or tag == self._tag) else None
                    if conn.alive:
                        if self._greeted and tag != self._tag:
                            conn.close()
                            return self._finish("paused", "other_card", "paused: another card answered at this address. "
                                                f"Put the console back, then {self.RESUME_WORDS}")
                        if refusal is not None:
                            conn.close()
                            return self._finish("failed", "ftp_not_proven", f"{refusal}; nothing more was sent")
                        self._conn, self._tag, self._dropped, self._greeted = conn, tag, False, True
                        return True
                elif opened.kind in PAUSE_KINDS:
                    return self._finish("paused", opened.kind, f"paused: {opened.text}; one look, nothing was sent. "
                                        f"Open ftpd on the console, then {self.RESUME_WORDS}")
                elif opened.kind in FAIL_KINDS:
                    return self._finish("failed", opened.kind, opened.text)
                self._dropped = True
                with self._lock:
                    if self.paused_since is None:
                        self.paused_since, self._phase_before, self.phase = t0, self.phase, "waiting"
                if self.clock.now() - t0 >= PAUSE_S:
                    return self._finish("paused", "link_lost", f"paused: no connection to ftpd for {PAUSE_S / 60:g} minutes "
                                        f"after {self.files_done} of {self.files_total} files; {self.RESUME_WORDS}")
        finally:
            with self._lock:
                if self.paused_since is not None:
                    self.paused_total += self.clock.now() - self.paused_since
                    self.paused_since, self.phase = None, self._phase_before

    def _greet(self, conn: FtpConn) -> str | None:
        """Asked on every new connection before it is used; a text refuses it."""
        return None

    def _sleep(self, seconds: float) -> bool:
        """Wait in ticks. False when the job was cancelled or latched meanwhile."""
        end = self.clock.now() + seconds
        while (left := end - self.clock.now()) > 0:
            if self._halt():
                return False
            self.clock.sleep(min(TICK_S, left))
        return True

    def _ask(self, call: Callable[[FtpConn], Any]) -> Any:
        """``call`` on a live connection until its answer is not a drop. None: the job has its verdict. A fault that a new
        connection cannot cure is returned to the caller."""
        for _ in range(MAX_STALLS):
            if self._halt():
                self._stopped()
                return None
            if not self._connect():
                return None
            answer = call(self._conn)  # type: ignore[arg-type]
            if not (isinstance(answer, Fault) and answer.kind in DROP_KINDS):
                return answer
            self._drop()
        self._finish("paused", "link_lost", f"paused: the connection to ftpd dropped {MAX_STALLS} times in a row; {self.RESUME_WORDS}")
        return None


@dataclass
class _Item:
    """One file of a download: its path on the card, its size there, and where it goes (relative to the target)."""

    card: str
    size: int
    rel: str
    kept: dict[str, Any] | None = None  # the done list's line: this file is not fetched again
    modify: str | None = None  # the card's time of the file's last write: a file of the same size with another time is another file


def _card_path(path: str) -> str:
    return "/" + path.removeprefix("sdmc:").strip("/")


def _words(path: str, target: Path) -> dict[str, str]:
    """What makes a download the same one again."""
    return {"kind": "get", "path": path, "target": str(target.resolve())}


def resume_target(records: Path, console_id: str, path: str) -> Path | None:
    """The folder an unfinished download of ``path`` was going into, or None: the caller who named none passes it again."""
    done = read_done(records, console_id)
    if done is None or done.words.get("kind") != "get" or done.words.get("path") != _card_path(path):
        return None
    target = done.words.get("target")
    return Path(target) if target else None


def _join(folder: str, name: str) -> str:
    return f"{folder.rstrip('/')}/{name}"


def _mac_name(raw: str, taken: set[str]) -> str:
    """A name the Mac can hold that no other name of the same folder has, letter case and accent form aside."""
    name = "".join("_" if c in "/:" or unicodedata.category(c) in ("Cc", "Cs") else c for c in raw)
    if name in ("", ".", ".."):
        name = "_"
    stem, ext = os.path.splitext(name)
    if len(ext.encode()) > 20:
        stem, ext = name, ""
    number, suffix = 1, ""
    while True:
        cut = stem
        while len((cut + suffix + ext).encode()) > NAME_BYTES and cut:
            cut = cut[:-1]
        candidate = cut + suffix + ext
        folded = unicodedata.normalize("NFD", candidate).casefold()
        if folded not in taken:
            taken.add(folded)
            return candidate
        number += 1
        suffix = f" ({number})"


def _sha256(path: Path, stop: Callable[[], bool] = lambda: False) -> str | None:
    """The file's digest, or None when ``stop`` said so (asked at each piece)."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while piece := handle.read(HASH_CHUNK):
            if stop():
                return None
            digest.update(piece)
    return digest.hexdigest()


def _free_name(target: Path, rel: str, taken: set[str]) -> str:
    """``rel`` with a number, in the same folder, that nothing on the Mac and no other file of this job has."""
    folder, name = os.path.split(rel)
    stem, ext = os.path.splitext(name)
    number = 2
    while True:
        candidate = os.path.join(folder, f"{stem} ({number}){ext}")
        folded = unicodedata.normalize("NFD", candidate).casefold()
        if folded not in taken and not os.path.lexists(target / candidate):
            taken.add(folded)
            return candidate
        number += 1


def _let_sleep(awake: subprocess.Popen[bytes] | None) -> None:
    if awake is None:
        return
    awake.terminate()
    try:
        awake.wait(5)
    except subprocess.TimeoutExpired:
        awake.kill()
        awake.wait()


def _rename_new(part: Path, final: Path) -> None:
    """Give ``part`` the name ``final`` unless something has that name (then ``FileExistsError``)."""
    try:
        os.link(part, final)
    except FileExistsError:
        raise
    except OSError:  # a volume without hard links: look, then rename
        if os.path.lexists(final):
            raise FileExistsError(str(final)) from None
        os.rename(part, final)
        return
    part.unlink()


class FtpGetJob(_FtpJob):
    """One file or one folder from the card to the Mac.

    ``target`` is the folder that receives: a card folder's contents go directly into it, a single card file goes to
    ``target/<its name>``. ``path`` is the card path as ftpd names it (``/a/b``; ``sdmc:/a/b`` is taken too). The job hands
    ``check_target`` every path it may write (files, part files, the list file) before it writes anything.
    ``rules.may_copy`` gets the folder (``/`` for the root) and the raw name; ``rules.is_save`` the whole card path.

    The same ``path`` and ``target`` as an unfinished download go on with it: only names that download made may be there
    already, and ``check_target`` gets only what is still to be written. A file that has to come again and whose name is
    taken by its own earlier copy gets a free name.
    """

    def __init__(self, job_id: str, console_id: str, path: str, target: Path, rules: JobRules, *, records: Path,
                 check_target: Callable[[Sequence[Path]], str | None], on_end: Callable[[], None] | None = None) -> None:
        super().__init__(job_id, console_id, rules, records, on_end)
        self.path = _card_path(path)
        self.target = Path(target)
        self.check_target = check_target
        self.private = self.unlisted = self.joined = 0
        self.list_file: Path | None = None
        self._token = secrets.token_hex(3)
        self._items: list[_Item] = []
        self._folders: list[str] = []
        self._renamed: list[dict[str, str]] = []
        self._copied: list[dict[str, Any]] = []
        self._failed: list[dict[str, str]] = []
        self._done: dict[str, dict[str, Any]] = {}  # the done list's lines, by card path
        self._ours = False  # the console's done list is this download's: it goes when the copy is whole
        self._other_words = False

    def snapshot(self) -> dict[str, Any]:
        snap = super().snapshot()
        snap.update(sd_folder=self.path, target=str(self.target), verified="length", private_left_out=self.private,
                    joined=self.joined, failed=len(self._failed), renamed=len(self._renamed),
                    list_file=str(self.list_file) if self.list_file else None)
        return snap

    # ---- the plan
    def _work(self) -> None:
        with self._lock:
            self.phase = "scan"
        if self._scan() and self._check():
            with self._lock:
                self.phase = "files"
            for folder in self._folders:
                if not self._make_folder(folder):
                    return
            for item in self._items:
                if item.kept is None and not self._copy(item):
                    return
            self._end_of_copy()

    def _start_entry(self) -> tuple[bool, int, str | None] | None:
        """``(is_dir, size, modify)`` of the path asked for, or None with the verdict set."""
        if self.path == "/":
            return (True, 0, None) if self._connect() else None
        folder, _, name = self.path.rpartition("/")
        if refusal := self.rules.may_copy(folder or "/", name):
            self._finish("failed", "refused", f"refused: {refusal}")
            return None
        found = self._ask(lambda conn: conn.stat(self.path))
        if found is None:
            return None
        if not isinstance(found, Done):
            code, text = ("not_found", "no such file or folder on the card") if not isinstance(found, Fault) else (found.kind, found.text)
            self._finish("failed", code, text)
            return None
        return found.value.is_dir, found.value.size or 0, found.value.modify

    def _scan(self) -> bool:
        """Walk the card and plan the Mac's names. Entries are taken in name order, so the plan is the same every time."""
        start = self._start_entry()
        if start is None:
            return False
        is_dir, size, modify = start
        if not is_dir:
            name = self.path.rpartition("/")[2]
            mac = _mac_name(name, {LIST_NAME + ".json"})
            if mac != name:
                self._renamed.append({"card": self.path, "mac": mac})
            self._add(_Item(self.path, size, mac, modify=modify))
            return True
        queue: list[tuple[str, str]] = [(self.path, "")]
        while queue:
            folder, rel = queue.pop(0)
            listed = self._ask(lambda conn, folder=folder: conn.list(folder, limit=None))
            if listed is None:
                return False
            if isinstance(listed, Fault):
                if folder == self.path:
                    return self._finish("failed", listed.kind, f"the folder cannot be listed: {listed.text}")
                self._failed.append({"card": folder, "why": "the folder could not be listed"})
                continue
            self.unlisted += listed.value.unread
            taken = set() if rel else {LIST_NAME + ".json"}
            for entry in sorted(listed.value.entries, key=lambda e: e.name):
                if entry.name in (".", "..") or "/" in entry.name:
                    self.unlisted += 1
                    continue
                if self.rules.may_copy(folder, entry.name) is not None:
                    self.private += 1
                    continue
                card = _join(folder, entry.name)
                mac = _mac_name(entry.name, taken)
                if mac != entry.name:
                    self._renamed.append({"card": card, "mac": rel + mac})
                if entry.is_dir:
                    self._folders.append(rel + mac)
                    queue.append((card, rel + mac + "/"))
                    continue
                size = entry.size
                if size is None:
                    answer = self._ask(lambda conn, card=card: conn.size(card))
                    if answer is None:
                        return False
                    if isinstance(answer, Fault):
                        self._failed.append({"card": card, "why": "its size could not be read"})
                        continue
                    size = answer.value
                self._add(_Item(card, size, rel + mac, modify=entry.modify))
        return True

    def _add(self, item: _Item) -> None:
        self._items.append(item)
        with self._lock:
            self.files_total += 1
            self.bytes_total += item.size

    # ---- the checks before the first byte
    def _resumable(self, item: _Item) -> bool:
        return item.size > RESUME_MIN and not self.rules.is_save(item.card)

    def _part(self, item: _Item) -> Path:
        final = self.target / item.rel
        return final.with_name(f"{PART_PREFIX}{self._token}-{final.name}")

    def _info(self, item: _Item) -> Path:
        final = self.target / item.rel
        return final.with_name(f"{INFO_PREFIX}{self._token}-{final.name}")

    def _check(self) -> bool:
        free_at = self.target
        while not free_at.exists() and free_at != free_at.parent:
            free_at = free_at.parent
        if not free_at.is_dir():
            return self._finish("failed", "target_is_file", "the target on the Mac is a file, not a folder; nothing was copied")
        if not self._go_on():
            return False
        fetch = [item for item in self._items if item.kept is None]
        free = shutil.disk_usage(free_at).free
        need = sum(item.size for item in fetch) + FREE_MARGIN
        if free < need:
            return self._finish("failed", "disk_low", f"not enough room on the Mac: {free // (1 << 20)} MB free, "
                                f"{need // (1 << 20)} MB needed; nothing was copied")
        finals = [self.target / item.rel for item in fetch]
        number, name = 1, self.target / f"{LIST_NAME}.json"
        while os.path.lexists(name):
            number += 1
            name = self.target / f"{LIST_NAME}-{number}.json"
        extra = [self._part(item) for item in fetch]
        extra += [self._info(item) for item in fetch if self._resumable(item)]
        if refusal := self.check_target([*finals, *extra, name]):
            return self._finish("failed", "target_refused", refusal)
        if there := sum(os.path.lexists(final) for final in finals):
            return self._finish("failed", "exists", f"{there} files of those names are on the Mac already; nothing is "
                                "overwritten, so nothing was copied. Name another folder")
        self.list_file = name
        return True

    def _go_on(self) -> bool:
        """Mark what an unfinished download of the same words already has, and give a free name to what has to come
        again beside its earlier copy. False: stopped while the Mac's copies were read."""
        done = read_done(self.records, self.console_id)
        if done is None:
            return True
        if done.words != _words(self.path, self.target):
            self._other_words = True
            return True
        self._ours, self._done = True, {card: line for card, line in done.files.items() if isinstance(line, dict)}
        made = {str(name) for line in self._done.values() for name in [line.get("mac"), *line.get("older", [])]}
        taken = {unicodedata.normalize("NFD", item.rel).casefold() for item in self._items}
        for item in self._items:
            line = self._done.get(item.card)
            if line is not None and self._still_there(item, line):
                item.kept, item.rel = line, str(line["mac"])
                with self._lock:
                    self.files_done += 1
                    self.skipped += 1
                    self.bytes_done += item.size
            elif self._halt():
                return self._stopped()
            elif item.rel in made and os.path.lexists(self.target / item.rel):
                item.rel = _free_name(self.target, item.rel, taken)
                self._renamed.append({"card": item.card, "mac": item.rel})
        return True

    def _still_there(self, item: _Item, line: dict[str, Any]) -> bool:
        """True when the listed copy may stand for the card's file. A save never does: it can change and keep its size."""
        if self.rules.is_save(item.card) or line.get("size") != item.size or line.get("tag") != self._tag \
                or line.get("modify") != item.modify:
            return False
        copy = self.target / str(line.get("mac", ""))
        try:
            if copy.is_symlink() or not copy.is_file() or copy.stat().st_size != item.size:
                return False
            return _sha256(copy, self._halt_piece) == line.get("sha256")
        except OSError:
            return False

    def _record(self, item: _Item, digest: str, parts: int) -> None:
        """Put the file into the done list before it gets its name, so a kill between the two cannot leave a file of ours
        that the list does not know."""
        before = self._done.get(item.card, {})
        older = [*before.get("older", []), *([before["mac"]] if before.get("mac") not in (None, item.rel) else [])]
        self._done[item.card] = {"mac": item.rel, "size": item.size, "modify": item.modify, "sha256": digest, "parts": parts,
                                 "tag": self._tag, "older": older}
        write_done(self.records, self.console_id, DoneList(_words(self.path, self.target), self._done))
        self._ours = True

    def _make_folder(self, rel: str) -> bool:
        """Make ``target/rel`` (and ``target``). A link in the way is not followed: it could lead out of what was checked."""
        path = self.target
        try:
            path.mkdir(parents=True, exist_ok=True)
            for part in Path(rel).parts:
                path = path / part
                path.mkdir(exist_ok=True)
                if path.is_symlink():
                    return self._finish("failed", "link_in_target", "a folder of the target is a link; nothing is written through it")
        except OSError as exc:
            return self._finish("failed", "mac_write", f"the Mac could not make a folder ({exc.strerror})")
        return True

    # ---- one file
    def _copy(self, item: _Item) -> bool:
        """Copy one file. True: go on with the next (this one is copied, or is counted as failed). False: the job ends."""
        if self._halt():
            return self._stopped()
        if not self._make_folder(os.path.dirname(item.rel)):
            return False
        part, info = self._part(item), self._info(item)
        with self._lock:
            self.cur_bytes = 0
        try:
            with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as out:
                parts = self._transfer(item, out, info)
                if parts is None:
                    return False
                if parts:
                    out.flush()
                    os.fsync(out.fileno())
            if not parts:
                return True
            digest = _sha256(part, self._halt_piece)
            if digest is None:
                return self._stopped()
            self._record(item, digest, parts)
            _rename_new(part, self.target / item.rel)
        except FileExistsError:
            self._failed.append({"card": item.card, "why": "a file of that name appeared on the Mac"})
            return True
        except OSError as exc:
            return self._finish("failed", "mac_write", f"the Mac could not write a file ({exc.strerror}); "
                                f"{self.files_done} of {self.files_total} files were copied")
        finally:
            part.unlink(missing_ok=True)
            info.unlink(missing_ok=True)
            with self._lock:
                self.cur_bytes = 0
        line = {"card": item.card, "mac": item.rel, "size": item.size, "sha256": digest, "parts": parts}
        if parts > 1:
            line["note"] = f"joined from {parts} parts"
            self.joined += 1
        self._copied.append(line)
        with self._lock:
            self.files_done += 1
            self.bytes_done += item.size
        return True

    def _what_is_it(self, item: _Item) -> dict[str, Any]:
        return {"console": self.console_id, "path": item.card, "size": item.size, "modify": item.modify, "tag": self._tag}

    def _transfer(self, item: _Item, out: IO[bytes], info: Path) -> int | None:
        """Read ``item`` into ``out``. Returns the number of transfers it is joined from; 0: this file failed (noted);
        None: the job has its verdict. After every transfer the card is asked the size again."""

        def lost(why: str) -> int:
            self._failed.append({"card": item.card, "why": why})
            return 0

        def sink(piece: bytes) -> None:
            out.write(piece)
            with self._lock:
                self.cur_bytes += len(piece)
                self.sent += len(piece)

        parts = tries = stalls = 0
        from_zero = False  # ftpd refused a REST for this file: no second try
        while True:
            if self._halt():
                self._stopped()
                return None
            if not self._connect():
                return None
            if stalls >= MAX_STALLS or tries >= MAX_TRIES:
                return lost("it could not be read whole")
            have = out.tell()
            if tries:  # what does the card say now?
                found = self._conn.stat(item.card)  # type: ignore[union-attr]
                if isinstance(found, Fault):
                    stalls += 1
                    self._drop()
                    continue
                if not isinstance(found, Done) or found.value.is_dir:
                    return lost("it is gone from the card")
                if (found.value.size, found.value.modify) != (item.size, item.modify):  # another content: what was read is worth nothing
                    with self._lock:
                        self.bytes_total += (found.value.size or 0) - item.size
                        self.cur_bytes = 0
                    item.size, item.modify = found.value.size or 0, found.value.modify
                    out.seek(0)
                    out.truncate()
                    stalls += 1
                    tries += 1
                    parts = 0
                    have = 0
                elif have == item.size:
                    return parts
            start = 0
            if 0 < have < item.size and not from_zero and self._resumable(item):
                if json.loads(info.read_text(encoding="utf-8")) == self._what_is_it(item):
                    start = have
            out.seek(start)
            out.truncate()
            with self._lock:
                self.cur_bytes = start
            if start == 0:
                parts = 0
                if self._resumable(item):
                    info.write_text(json.dumps(self._what_is_it(item)), encoding="utf-8")
            got = self._conn.fetch(item.card, sink, start=start, stop=self._halt_piece)  # type: ignore[union-attr]
            tries += 1
            out.flush()
            if out.tell() > start or item.size == 0:
                parts += 1
            stalls = 0 if out.tell() > have else stalls + 1
            if not isinstance(got, Fault):
                continue
            if got.kind == STOPPED:
                self._stopped()
                return None
            if got.kind == LOCAL:
                self._finish("failed", "mac_write", f"the Mac could not write a file (is the disk full?); "
                             f"{self.files_done} of {self.files_total} files were copied")
                return None
            if got.kind in FAIL_KINDS:
                return lost(got.text)
            if got.kind == "error" and start:  # a refusal after REST, of it or of the RETR: from zero, once
                from_zero = True
                stalls = 0
            elif got.kind == "error":
                return lost("ftpd refused to send it")
            self._drop()

    # ---- the end
    def _left_out(self) -> str:
        """What was left out, in words: it starts the first line of the result."""
        said = []
        if self.private:
            said.append(f"{self.private} private files left out")
        if self.unlisted:
            said.append(f"{self.unlisted} unreadable names left out")
        if self._failed:
            said.append(f"{len(self._failed)} could not be copied (names in the list file)")
        return "; ".join(said)

    def _end_of_copy(self) -> None:
        said = self._left_out()
        text = f"{said}. " if said else ""
        if self._other_words:
            text += "a new copy: the words differ from the unfinished one. "
        text += f"{self.files_done - self.skipped} of {self.files_total} files copied to the Mac, verified: length"
        if self.skipped:
            text += f"; {self.skipped} already there from before"
        if self.joined:
            several = max(line["parts"] for line in self._copied)
            text += f"; {self.joined} joined from {several} parts" if self.joined == 1 else \
                    f"; {self.joined} files joined from up to {several} parts"
        if self._renamed:
            text += f"; {len(self._renamed)} got another name on the Mac"
        self._finish("failed" if self._failed else "done", "incomplete" if self._failed else "", text)

    def _put_away(self) -> None:
        """Write the list file beside the copy, at every end once the target was accepted. A whole copy needs no done
        list any more."""
        if self._ours and self._verdict and self._verdict[0] == "done":
            drop_done(self.records, self.console_id)
        if self.list_file is None:
            return
        if self._verdict and self._verdict[0] != "done" and (said := self._left_out()) and not self._verdict[2].startswith(said):
            self._verdict = (self._verdict[0], self._verdict[1], f"{said}. {self._verdict[2]}")
        before = [{"card": item.card, "mac": item.rel, "size": item.size, "sha256": item.kept["sha256"],
                   "note": "from before"} for item in self._items if item.kept is not None]
        body = {"console": self.console_id, "card_path": self.path, "verified": "length", "files": before + self._copied,
                "renamed": self._renamed, "failed": self._failed, "private_left_out": self.private,
                "unreadable_left_out": self.unlisted}
        try:
            self.target.mkdir(parents=True, exist_ok=True)
            with os.fdopen(os.open(self.list_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
                json.dump(body, handle, indent=1)
        except OSError as exc:
            LOG.error("FTP job %s: the list file could not be written (%s)", self.job_id, type(exc).__name__)
            self.list_file = None
            if self._verdict:
                self._verdict = (self._verdict[0], self._verdict[1], f"{self._verdict[2]} (the list file could not be written)")


@dataclass
class _Send:
    """One file of an upload: what the scan measured, where it goes, and what became of it."""

    item: TreeFile
    card: str
    line: dict[str, Any]


class _FileSource:
    """A file of the Mac as the safe put's new content. ``job`` counts the bytes and can stop between two pieces."""

    def __init__(self, job: FtpPutJob, fd: int, send: _Send) -> None:
        self.job, self.fd, self.card = job, fd, send.card
        self.size, self.digest = send.item.size, send.item.sha256
        self.put: _JobPut | None = None
        self.stored = False  # ftpd may hold some or all of the copy
        self.card_size: int | None = None  # set when the card holds less than was sent

    def store(self, conn: FtpConn, path: str) -> Result[Any]:
        job, offset = self.job, 0

        def give(count: int) -> bytes:
            nonlocal offset
            piece = os.pread(self.fd, min(count, self.size - offset), offset)
            offset += len(piece)
            with job._lock:
                job.cur_bytes = offset
                job.sent += len(piece)
            return piece

        self.stored = True
        return conn.store_from(path, give, stop=job._halt_piece)

    def read_back(self, conn: FtpConn, path: str) -> Result[tuple[int, str]]:
        """The card's copy, read whole. A drop is waited out; a big file that is no save goes on by ``REST``. With
        ``verify="size"`` a new file is only asked its size."""
        job, put = self.job, self.put
        assert put is not None
        if job.verify == "size" and not put.existed:
            found = conn.stat(path)
            if isinstance(found, Fault):
                return found
            size = found.value.size or 0 if isinstance(found, Done) else 0
            self._short(size)
            return Done((size, self.digest))
        resumable = self.size > RESUME_MIN and not job.rules.is_save(self.card)
        digest, have, stalls, from_zero = hashlib.sha256(), 0, 0, False

        def sink(piece: bytes) -> None:
            nonlocal have
            digest.update(piece)
            have += len(piece)

        while True:
            before = have
            got = put.conn.fetch(path, sink, start=have, stop=job._halt_piece)
            if isinstance(got, Done):
                found = put.conn.stat(path)
                if not isinstance(found, Fault):
                    size = found.value.size or 0 if isinstance(found, Done) else 0
                    if have == size or size != self.size:
                        self._short(size)
                        return Done((size if size != self.size else have, digest.hexdigest()))
                    got = Fault("short", "ftpd sent less than the card holds")
                else:
                    got = found
            if got.kind == "error" and before and not from_zero:
                from_zero = True  # REST refused: once from the start
            elif got.kind not in DROP_KINDS:
                return got
            stalls = 0 if have > before else stalls + 1
            if stalls >= MAX_STALLS:
                return got
            if got.kind in DROP_KINDS:
                job._drop()
            if from_zero or not resumable:
                digest, have = hashlib.sha256(), 0
            if not job._connect():
                return got
            put.conn = job._conn  # type: ignore[assignment]

    def _short(self, size: int) -> None:
        if size < self.size:
            self.card_size = size


class _JobPut(_Put):
    """The safe put as a job does it: no size limit and no call time; the job's rules instead of the fence; the finding out
    waits for the console; no change is begun after a cancel or a latch, but a swap that has moved the old file is finished."""

    cap = None

    def __init__(self, job: FtpPutJob, send: _Send, source: _FileSource) -> None:
        env = PutEnv(reopen=lambda total_s: Fault("config", "the job reopens by itself"), fence=lambda *a: None,
                     state_sent=lambda: None, effect=lambda text: None, show=lambda text, *names: text,
                     pause=job.clock.sleep, record=job.record)
        assert job._conn is not None
        super().__init__(job._conn, env, send.card, source)
        source.put = self
        self.job = job
        self.row = ""  # what the finding out saw
        self.left_out = ""  # why nothing was sent, when the words or the rules say so
        self.swapping = False  # a rename of the swap has been asked for

    def fenced(self) -> ToolResult | None:
        return None

    def step1_look(self) -> ToolResult | None:
        if (ended := super().step1_look()) is not None:
            return ended
        if self.existed and self.job.replace != "yes":
            self.left_out = "there"
            return self.refuse(Reason.BAD_ARGUMENT, f"{self.x} appeared on the card; it was not touched")
        asks = [("write", self.x, self.existed)]
        if self.existed:
            asks += [("rename", self.x, True), ("delete", self.old, True)]
        for op, path, exists in asks:
            if refusal := self.job.rules.may_change(op, path, exists):
                self.left_out = refusal
                return self.refuse(Reason.BAD_ARGUMENT, refusal)
        return None

    def step2_store(self) -> ToolResult | None:
        if self.job._halt():
            return self.fail(Reason.FTP_ERROR, f"{self.x} was not touched; the job was stopped")
        if not self.job._keep_temp(self.temp):
            return self.fail(Reason.FTP_ERROR, f"{self.x} was not touched; {NO_RECORD}")
        return super().step2_store()

    def step3b_time(self) -> ToolResult | None:
        return None

    def step4_move_old(self) -> ToolResult | None:
        if self.job._halt():
            return self._drop_temp("the job was stopped")
        self.swapping = True
        return super().step4_move_old()

    def step5_move_new(self) -> ToolResult | None:
        self.swapping = True
        return super().step5_move_new()

    def _remove_temp(self, conn: FtpConn) -> str:
        if self.job.rules.latched():  # latched: the old file goes back, nothing is deleted
            return f"the copy is at {self.temp}"
        return super()._remove_temp(conn)

    def _drop_temp(self, why: str, conn: FtpConn | None = None) -> ToolResult:
        if self.job._latch_reason:  # latched: nothing more is changed
            return self.fail(Reason.FTP_ERROR, f"{self.x} was not touched; {why}; the copy is at {self.temp}")
        return super()._drop_temp(why, conn)

    def find(self) -> Found | None:
        self.job._settling = self.swapping
        try:
            return self._find_out()
        finally:
            self.job._settling = False

    def _find_out(self) -> Found | None:
        """As ``ftpput.find_out``, but the console is waited for (``_connect``: up to ``PAUSE_S``, proven again)."""
        job = self.job
        fault = self.conn.last_fault
        self.conn.hard_close()
        if fault is not None and fault.kind in DROP_KINDS:
            job._drop()
        job._conn = None
        names = (self.x, self.temp, self.old)
        for _ in range(MAX_STALLS):
            if not job._connect():
                return None
            conn = job._conn
            assert conn is not None
            first = _look_all(conn, names)
            if first is not None:
                job.clock.sleep(LOOK_GAP_S)
                second = _look_all(conn, names)
                if second == first:
                    return next((Found(row, first, conn) for row, test in self.rows() if test(first)), None)
                if second is not None:
                    return None
            job._drop()
        return None

    def answer(self, found: Found) -> ToolResult:
        self.row = found.row
        return super().answer(found)


class FtpPutJob(_FtpJob):
    """``plan`` from the Mac into ``sd_folder`` on the card.

    ``replace`` (a file is there already): ``"no"`` sends nothing at all, ``"skip"`` leaves those files, ``"yes"`` swaps each
    one, its old copy kept until the new one is checked. ``verify``: ``"full"`` reads every file back; ``"size"`` asks only
    the size of a new file (a replaced one is always read back). Saves are never sent. ``first_line`` starts the message.

    The same words (folder on the card, folder on the Mac, ``replace``, ``verify``) go on with a paused or cancelled upload:
    a finished file is left out while its source and the card's size still match the done list. Other words are a new job.
    """

    def __init__(self, job_id: str, console_id: str, plan: TreePlan, sd_folder: str, rules: JobRules, *, records: Path,
                 replace: str, verify: str, first_line: str, on_end: Callable[[], None] | None = None) -> None:
        if replace not in ("no", "skip", "yes") or verify not in ("full", "size"):
            raise ValueError("replace is no, skip or yes; verify is full or size")
        super().__init__(job_id, console_id, rules, records, on_end)
        self.plan, self.sd_folder, self.replace, self.verify = plan, _card_path(sd_folder), replace, verify
        self.first_line = first_line
        self.record = put_recorder(records, console_id, job_id)
        self._notes = lastwrite.here()  # read here: the job's own thread does not carry the console's id
        self.files_total, self.bytes_total = len(plan.files), plan.total_bytes
        self.report = records / f"ftp-report-{job_id}.json"
        self.saves = self.refused = self.left = self.left_other = self.replaced = 0
        self._sends = [_Send(item, _join(self.sd_folder, item.rel),
                             {"path": item.rel, "size": item.size, "sha256": item.sha256, "status": "pending"}) for item in plan.files]
        self._there: set[str] = set()  # rel: settled before anything was sent
        self._missing: list[str] = []  # folders to make, parents first
        self._blocked: list[str] = []  # folders the rules did not let the job make
        self._done: dict[str, dict[str, Any]] = {}
        self._ours = self._other_words = False
        self._temp = ""  # the temporary name of the file being sent
        self._temps: list[str] = []  # temporary names that may be on the card, this run's and an earlier one's
        self._why_refused = ""
        self._litter: list[tuple[str, float]] = []  # temporary files of a dropped STOR, with the time of the drop
        self._leftovers: list[str] = []  # names on the card that are left for a human

    def snapshot(self) -> dict[str, Any]:
        snap = super().snapshot()
        snap.update(sd_folder=self.sd_folder, verified="read back" if self.verify == "full" else "size",
                    saves_left_out=self.saves, refused=self.refused, left=self.left, failed=self._failed_count(),
                    leftovers=len(self._leftovers), list_file=str(self.report))
        return snap

    def _greet(self, conn: FtpConn) -> str | None:
        return self.rules.prove(conn)

    def _words_now(self) -> dict[str, str]:
        return {"kind": "put", "folder": self.sd_folder, "root": self.plan.root, "replace": self.replace, "verify": self.verify}

    def _failed_count(self) -> int:
        return sum(send.line["status"] == "failed" for send in self._sends)

    # ---- the run
    def _work(self) -> None:
        try:
            self._upload()
        except Exception as exc:  # noqa: BLE001 - with a change out, any error is an unproven change
            if not self.in_flight:
                raise
            self._unknown(self.in_flight, f"unexpected {type(exc).__name__}")

    def _upload(self) -> None:
        with self._lock:
            self.phase = "check"
        if not (self._survey() and self._make_folders()):
            return
        with self._lock:
            self.phase = "files"
        for send in self._sends:
            if send.item.rel not in self._there and not self._send(send):
                break
        self._clear_litter()
        self._end_of_put()

    def _settle(self, send: _Send, status: str, why: str = "") -> None:
        """``send`` is not sent."""
        with self._lock:
            self._there.add(send.item.rel)
            send.line["status"] = status
            if why:
                send.line["why"] = why
            if status in ("kept", "left"):
                self.files_done += 1
                self.skipped += 1
                self.bytes_done += send.item.size

    def _refuse(self, send: _Send, why: str) -> None:
        self.refused += 1
        self._why_refused = self._why_refused or why
        self._settle(send, "refused", why)

    def _leave(self, send: _Send, size: int) -> None:
        self.left += 1
        self.left_other += size != send.item.size
        self._settle(send, "left")

    def _survey(self) -> bool:
        """Everything that can be known before the first change: the done list, the folders, every file."""
        if not self._connect():
            return False
        done = read_done(self.records, self.console_id)
        if done is not None:
            self._temps = [name for name in done.temps if isinstance(name, str) and TEMP_MARK in name]
            self._litter += [(name, self.clock.now()) for name in self._temps]  # a server that ended mid-file left no other trace
            if done.words == self._words_now():
                self._ours, self._done = True, {rel: line for rel, line in done.files.items() if isinstance(line, dict)}
            else:
                self._other_words = True
        parts = [part for part in self.sd_folder.split("/") if part]
        above = ["/" + "/".join(parts[: i + 1]) for i in range(len(parts))]
        for folder in (*above, *(_join(self.sd_folder, rel) for rel in self.plan.folders)):
            found = self._ask(lambda conn, folder=folder: conn.stat(folder))
            if found is None:
                return False
            if isinstance(found, Absent):
                self._missing.append(folder)
            elif isinstance(found, Fault):
                return self._finish("failed", found.kind, f"the folders on the card could not be looked at: {found.text}")
            elif not found.value.is_dir:
                return self._finish("failed", "is_file", "a file is on the card where a folder is needed; nothing was sent")
        conflicts: list[str] = []
        for send in self._sends:
            if self.rules.is_save(send.card):
                self.saves += 1
                self._settle(send, "save")
                continue
            found = self._ask(lambda conn, send=send: conn.stat(send.card))
            if found is None:
                return False
            if isinstance(found, Absent):
                continue
            if isinstance(found, Fault):
                return self._finish("failed", found.kind, f"a file on the card could not be looked at: {found.text}")
            if found.value.is_dir:
                return self._finish("failed", "is_dir", "a folder is on the card where a file is to go; nothing was sent")
            line = self._done.get(send.item.rel)
            kept = line is not None and (line.get("sha256"), line.get("size"), line.get("tag")) == (
                send.item.sha256, send.item.size, self._tag) and found.value.size == send.item.size
            if kept and not (found.value.modify and line.get("modify") == found.value.modify):
                # changed since we saw it, or no time to compare: the size alone never says these are our bytes
                digest = self._card_digest(send.card)
                if digest is None:
                    return False
                if kept := digest == send.item.sha256:
                    line["modify"] = found.value.modify
            if kept:
                self._settle(send, "kept")
            elif self.replace == "skip":
                self._leave(send, found.value.size or 0)
            elif self.replace == "no":
                conflicts.append(send.item.rel)
        if conflicts:
            return self._finish("failed", "exists", f"the card has files of those names, nothing was sent "
                                f'({TITLE_ID.sub("<id>", names_of(conflicts))}); say replace="yes" or replace="skip"')
        return True

    def _card_digest(self, path: str) -> str | None:
        """The SHA-256 of the card's file, read whole. None: the job has its verdict."""

        def read(conn: FtpConn) -> Any:
            digest = hashlib.sha256()
            got = conn.fetch(path, digest.update, stop=self._halt_piece)
            return Done(digest.hexdigest()) if isinstance(got, Done) else got

        answer = self._ask(read)
        if answer is None:
            return None
        if self._halt():
            self._stopped()
            return None
        if isinstance(answer, Fault):
            self._finish("failed", answer.kind, f"a file on the card could not be read back: {answer.text}")
            return None
        return answer.value

    def _make_folders(self) -> bool:
        for folder in self._missing:
            if self._halt():
                return self._stopped()
            if any(folder.startswith(blocked + "/") for blocked in self._blocked):
                continue
            if refusal := self.rules.may_change("mkdir", folder, False):
                if not folder.startswith(_join(self.sd_folder, "")):  # the target itself: nothing can go in
                    return self._finish("failed", "refused", f"refused: {TITLE_ID.sub('<id>', refusal)}; nothing was sent")
                self._blocked.append(folder)
                self._why_refused = self._why_refused or refusal
                continue

            if not self._noted():
                return False

            def make(conn: FtpConn, folder: str = folder) -> Any:
                found = conn.stat(folder)
                return conn.mkdir(folder) if isinstance(found, Absent) else found

            made = self._ask(make)
            if made is None:
                return False
            if isinstance(made, Fault):
                return self._finish("failed", made.kind, f"a folder could not be made on the card: {made.text}")
        for send in self._sends:
            if send.item.rel not in self._there and any(send.card.startswith(blocked + "/") for blocked in self._blocked):
                self._refuse(send, self._why_refused)
        return True

    # ---- one file
    def _noted(self) -> bool:
        """The note of the last write, before a change of a real name: no check can look for a folder copy over FTP, so an
        older note must not clear its latch. False: it cannot be kept, and the job has its verdict."""
        try:
            lastwrite.note_unknown(self._notes, lastwrite.FILE_SLOT, "a folder copy over FTP")
        except OSError:
            return self._finish("failed", "state_dir_unusable", "the note of the last write could not be kept on this Mac, so nothing more was sent")
        return True

    def _send(self, send: _Send) -> bool:
        """Send one file, again after a drop. True: go on with the next. False: the job ends."""
        stalls = 0
        with self._lock:
            self.cur_bytes = 0
        while True:
            if self._halt():
                return self._stopped()
            if self.rules.pushing():
                return self._finish("paused", "push_open", f"paused: an app push to this console is open. When it has ended, {self.RESUME_WORDS}")
            if not self._connect():
                return False
            try:
                fd, info = open_tree_file(self.plan.root, send.item.src)
            except Refused as exc:
                return self._finish("failed", "source_refused", f"a source file cannot be read: {exc}")
            try:
                item = send.item
                if (info.st_size, info.st_mtime_ns) != (item.size, item.mtime_ns) or (
                        (item.dev, item.ino) != (0, 0) and (info.st_dev, info.st_ino) != (item.dev, item.ino)):
                    return self._finish("failed", "source_changed", "a source file changed after the scan")
                if not self._noted():
                    return False
                source = _FileSource(self, fd, send)
                put = _JobPut(self, send, source)
                self.in_flight, self._temp = send.card, put.temp
                result = put.run()
            finally:
                os.close(fd)
                with self._lock:
                    self.cur_bytes = 0
            if result.cls is ResultClass.UNKNOWN:
                return self._unknown(send.card, result.text)
            self.in_flight = ""
            fault = put.conn.last_fault
            dropped = fault is not None and fault.kind in DROP_KINDS
            if result.cls is ResultClass.OK or put.row in ("new_in_place", "new_old_gone", "new_old_kept"):
                return self._sent(send, put)
            if put.left_out == "there":
                if self.replace == "skip":
                    self._leave(send, put.old_size or 0)
                else:
                    self._fail(send, result.text)
                return True
            if put.left_out:
                self._refuse(send, put.left_out)
                return True
            if fault is not None and fault.code == 426 and fault.kind == "error" and fault.words != ABORTED_426:
                return self._card_refused(send, put.temp, fault.words)
            if source.card_size is not None:
                return self._full(send, None if result.text.endswith("the copy was removed") else put.temp)
            if self._verdict is not None:  # the job was stopped or paused inside the put
                if source.stored:
                    self._leftovers.append(put.temp)
                return False
            if self._halt():
                if source.stored:
                    self._leftovers.append(put.temp)
                return self._stopped()
            if not dropped:
                self._fail(send, result.text)
                return True
            if source.stored and not put.row:
                self._litter.append((put.temp, self.clock.now()))
            stalls += 1
            if not put.row:
                self._drop()
            if stalls >= MAX_STALLS:
                return self._finish("paused", "link_lost", f"paused: the connection to ftpd dropped {MAX_STALLS} times in a row; {self.RESUME_WORDS}")

    def _fail(self, send: _Send, why: str) -> None:
        with self._lock:
            send.line.update(status="failed", why=why)

    def _sent(self, send: _Send, put: _JobPut) -> bool:
        """The new file is on the card and checked."""
        size_only = self.verify == "size" and not put.existed
        with self._lock:
            send.line["status"] = "replaced" if put.existed else "written"
            send.line["checked"] = "size" if size_only else "read back"
            if put.row == "new_old_kept":
                send.line["old_copy"] = put.old
                self._leftovers.append(put.old)
            self.replaced += put.existed
            self.files_done += 1
            self.bytes_done += send.item.size
        seen = self._conn.stat(send.card) if self._conn is not None and self._conn.alive else None
        self._done[send.item.rel] = {"sha256": send.item.sha256, "size": send.item.size, "tag": self._tag,
                                     "modify": seen.value.modify if isinstance(seen, Done) else None}
        if put.temp in self._temps:
            self._temps.remove(put.temp)
        self._write_list()
        return True

    def _write_list(self) -> None:
        write_done(self.records, self.console_id, DoneList(self._words_now(), self._done, list(self._temps)))
        self._ours = True

    def _keep_temp(self, temp: str) -> bool:
        """``temp`` is in the done list before the file is made; False when it cannot be written."""
        self._temps.append(temp)
        try:
            self._write_list()
        except RecordError:
            return False
        return True

    def _remove_copy(self, send: _Send, temp: str | None) -> None:
        self._fail(send, "the card could not take the file")
        if temp is not None:
            gone = not self._halt() and self._connect() and isinstance(self._conn.delete(temp), Done)  # type: ignore[union-attr]
            if not gone:
                self._leftovers.append(temp)

    def _full(self, send: _Send, temp: str | None) -> bool:
        """The card holds less than was sent: the copy goes, on a live connection, and the job ends."""
        self._remove_copy(send, temp)
        return self._finish("failed", CARD_FULL, f"the card did not take a whole file: it is full, or the transfer was broken off. "
                            f"{self.files_done} of {self.files_total} files are there; the file on the card was not touched")

    def _card_refused(self, send: _Send, temp: str, words: str) -> bool:
        """ftpd could not write to the card. Only strerror's no-space words say it is full."""
        full = words == NO_SPACE
        self._remove_copy(send, temp)
        why = "the card is full" if full else "perhaps the card is full"
        return self._finish("failed", CARD_FULL if full else CARD_REFUSED,
                            f"the card refused the write (ftpd: {words or 'no words'}); {why}. "
                            f"{self.files_done} of {self.files_total} files are there; the file on the card was not touched")

    # ---- after the files
    def _clear_litter(self) -> None:
        """Delete the temporary files of dropped transfers, each only ``LITTER_WAIT_S`` after its drop and after two equal
        looks. A job that is stopped or has lost the console only names them."""
        for temp, dropped_at in self._litter:
            if self._verdict is not None or not self._sleep(dropped_at + LITTER_WAIT_S - self.clock.now()) or not self._connect():
                self._leftovers.append(temp)
                continue
            conn = self._conn
            assert conn is not None
            first = conn.stat(temp)
            if isinstance(first, Absent):
                continue
            self.clock.sleep(LOOK_GAP_S)
            second = conn.stat(temp) if isinstance(first, Done) else first
            if not (isinstance(second, Done) and second == first and not second.value.is_dir
                    and self.rules.may_change("delete", temp, True) is None and isinstance(conn.delete(temp), Done)):
                self._leftovers.append(temp)

    def _unknown(self, card: str, why: str) -> bool:
        """A change that cannot be proven: the latch first, then the open record goes, then the job's last word."""
        self.latching = True
        try:
            if self.rules.on_unknown(f"FTP upload {self.job_id}: {TITLE_ID.sub('<id>', why)}") is not False:
                self.record("", "", "")
            else:  # not on disk: the next start must latch from the record, whatever step it was left at
                with suppress(OSError):  # the disk that refused the latch may refuse this too; the older record then stays
                    self.record("unknown", card, self._temp)
        finally:
            self.in_flight = ""
            self._verdict = ("unknown", "ftp_unsettled", "a change on the card could not be proven, so the console is latched. "
                             f"{self.files_done} of {self.files_total} files are there; the report file and the latch name the file")
        return False

    def _head(self) -> str:
        """The first line: the caller's words and everything that was left out."""
        words = [self.first_line.rstrip(".")] if self.first_line else []
        words.append("free space not checked")
        if self._other_words:
            words.append("a new copy: the words differ from the unfinished one")
        if self.saves:
            words.append(f"{self.saves} saves were not sent")
        if self.refused:
            words.append(f"{self.refused} files were not sent, the rules refuse them ({TITLE_ID.sub('<id>', self._why_refused)})")
        if self.left:
            words.append(f"{self.left} files already on the card were left as they are ({self.left_other} of another size)")
        if self.verify == "size":
            words.append("size only, content not checked")
        return "; ".join(words)

    def _end_of_put(self) -> None:
        sent = [send for send in self._sends if send.line["status"] in ("written", "replaced")]
        read = sum(send.line["checked"] == "read back" for send in sent)
        kept = sum(send.line["status"] == "kept" for send in self._sends)
        text = f"{len(sent)} of {self.files_total} files sent, {self.replaced} of them replaced; {read} checked by reading back"
        if len(sent) - read:
            text += f", {len(sent) - read} by size only"
        if kept:
            text += f", {kept} already there from before"
        if self._leftovers:
            text += f"; {len(self._leftovers)} temporary or old files are left on the card (named in the report file)"
        failed_count = self._failed_count()
        if failed_count:
            self._finish("failed", "files_failed", f"{failed_count} files failed (named in the report file). {text}")
        elif self.refused:  # never a plain success: nothing at all when no file was sent or already there
            self._finish("done" if sent or kept or self.left else "failed", "files_refused", text)
        else:
            self._finish("done", "", text)

    def _put_away(self) -> None:
        state, code, message = self._verdict or ("failed", "internal", "the job ended without a result")
        if head := self._head():
            message = f"{head}.\n{message}"
        self._verdict = (state, code, message)
        if state == "done" and self._ours:
            drop_done(self.records, self.console_id)
        write_report(self.report, {"job_id": self.job_id, "state": state, "code": code, "message": message, "sd_folder": self.sd_folder,
                                   "lines": [send.line for send in self._sends], "leftovers": self._leftovers})
