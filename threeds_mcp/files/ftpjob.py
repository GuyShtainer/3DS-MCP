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
a message, a snapshot or a log: the names are in the list file beside the copy. The uploads are stubs.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import secrets
import shutil
import subprocess
import sys
import threading
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import IO, Any

from threeds_mcp.files.ftpconn import LOCAL, STOPPED, Done, Fault, FtpConn, Result
from threeds_mcp.files.ftprecord import DoneList, drop_done, read_done, write_done
from threeds_mcp.files.treejob import LATCH_POLL_S, PAUSE_S, TERMINAL, TreePlan
from threeds_mcp.link.client import SYSTEM_CLOCK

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
    on_unknown: Callable[[str], None]


class _FtpJob:
    """What ``TreeJobs`` and the status tool need from a job, and what both directions share: the connection, the latch, the
    end. ``run()`` blocks until the job ends; ``snapshot()`` and ``cancel()`` may be called from any thread."""

    in_flight = ""
    latching = False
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
        """True when the job must stop: cancelled, or the console is latched (read now)."""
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
                    if conn.alive:
                        if self._greeted and tag != self._tag:
                            conn.close()
                            return self._finish("paused", "other_card", "paused: another card answered at this address. "
                                                f"Put the console back, then {self.RESUME_WORDS}")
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


class FtpPutJob(_FtpJob):
    """``plan`` from the Mac into ``sd_folder`` on the card."""

    def __init__(self, job_id: str, console_id: str, plan: TreePlan, sd_folder: str, rules: JobRules, *, records: Path,
                 replace: str, verify: str, first_line: str, on_end: Callable[[], None] | None = None) -> None:
        raise NotImplementedError("FULL-FTP lane A")
