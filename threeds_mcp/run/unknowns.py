"""The persisted count of unresolved UNKNOWN calls (``<state dir>/unknown-pending.json``).

An UNKNOWN call means the console may have done something the server cannot prove. While the count is above zero
no run may end PASS, in this run, in a later run, or after a restart. A human clears it:
``python -m threeds_mcp unknowns --clear`` asks ``y/N`` on the terminal and refuses unless stdin AND stdout are
both a TTY (the model's Bash tool has none). The guard app's "I looked. Unlock" click is the other person's way
(``clear_shown``: only what its card showed).

Limits, said plainly: this stops the model from clearing the count by accident or by the obvious route. A process
of the same user can still delete the file, edit it, or run the command under a pseudo-terminal; the same limit
as the sub-agent fence.

The one other way out is ``UnknownLedger.recover`` (UNATTENDED-PLAN 3.7): named entries only, their evidence written first.
Every clear leaves a ``ledger_clear`` line in the latch history.

The file is created 0600, opened ``O_NOFOLLOW``, checked with ``fstat`` (a regular file, owned by this user, no
group/other bits), written atomically (temp file, fsync, rename, fsync of the directory). An unreadable, foreign or
corrupt file counts as non-zero: fail closed.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import errno
import fcntl
import json
import os
import secrets
import stat
import sys
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from threeds_mcp.server.latchlog import append_event

UNKNOWN_FILE = "unknown-pending.json"
SCHEMA = 1
MAX_ENTRIES = 50
MAX_BYTES = 1024 * 1024
SHOWN_LOCK_WAIT_S = 1.0  # a clear from the guard app: its Stop button waits behind it
LOCK_STEP_S = 0.02
CLEAR_COMMAND = "python -m threeds_mcp unknowns --clear"


class LedgerError(Exception):
    """The ledger could not be updated (the caller turns it into a ``RecordError``)."""


@dataclass(frozen=True)
class Pending:
    """The ledger state. ``corrupt`` means the file could not be trusted: treat the count as non-zero."""

    count: int = 0
    corrupt: bool = False
    problem: str = ""
    entries: list[dict[str, Any]] = field(default_factory=list)

    @property
    def blocks(self) -> bool:
        """True when PASS must be refused."""
        return self.corrupt or self.count > 0

    def describe(self) -> str:
        """A fixed sentence for a refusal: how many, and how to clear them."""
        what = f"{self.problem}" if self.corrupt else f"{self.count} unresolved UNKNOWN call(s)"
        return f"PASS refused: {what}; check the console, then a human clears it with `{CLEAR_COMMAND}`"


class UnknownLedger:
    """Reads and updates the pending-UNKNOWN count under ``state_dir``."""

    def __init__(self, state_dir: Path) -> None:
        self._dir = Path(state_dir)
        self._path = self._dir / UNKNOWN_FILE

    @property
    def path(self) -> Path:
        """Where the file lives."""
        return self._path

    # ---- reading --------------------------------------------------------------------
    def state(self) -> Pending:
        """Read the file. A missing file is zero; anything else wrong is ``corrupt`` (non-zero)."""
        try:
            fd = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW)
        except FileNotFoundError:
            return Pending()
        except OSError as exc:
            return Pending(corrupt=True, problem=f"{UNKNOWN_FILE} unreadable ({exc.strerror or exc})")
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) & 0o077:
                return Pending(corrupt=True, problem=f"{UNKNOWN_FILE} is not a private regular file of this user")
            raw = os.read(fd, MAX_BYTES + 1)
        except OSError as exc:
            return Pending(corrupt=True, problem=f"{UNKNOWN_FILE} unreadable ({exc.strerror or exc})")
        finally:
            os.close(fd)
        try:
            if len(raw) > MAX_BYTES:
                raise ValueError("too large")
            data = json.loads(raw.decode("utf-8"))
            count = data["count"]
            entries = data.get("entries", [])
            if data["schema"] != SCHEMA or isinstance(count, bool) or not isinstance(count, int) or count < 0:
                raise ValueError("bad shape")
            if not isinstance(entries, list):
                raise ValueError("entries is not a list")
        except (ValueError, KeyError, TypeError, AttributeError, UnicodeDecodeError):
            return Pending(corrupt=True, problem=f"{UNKNOWN_FILE} is corrupt")
        return Pending(count, False, "", [e for e in entries if isinstance(e, dict)][-MAX_ENTRIES:])

    # ---- writing --------------------------------------------------------------------
    def add(self, tool: str, run: str, when: float) -> None:
        """Count one more unresolved UNKNOWN (raises ``LedgerError`` when it cannot be made durable)."""
        with self._exclusive():
            before = self.state()
            entry: dict[str, Any] = {
                "t": dt.datetime.fromtimestamp(when, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), "tool": tool[:80], "run": run[:80],
                "id": secrets.token_hex(8),
            }
            if before.corrupt:
                entry["replaced_corrupt_file"] = before.problem
            count = (0 if before.corrupt else before.count) + 1
            self._write({"schema": SCHEMA, "count": count, "entries": [*before.entries, entry][-MAX_ENTRIES:]})

    def clear(self) -> int:
        """Forget every pending UNKNOWN (the human's command); return how many there were (1 for a corrupt file)."""
        with self._exclusive():
            before = self.state()
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._path)
            self._fsync_dir()
            return 1 if before.corrupt else before.count

    def clear_shown(self, shown: Pending) -> bool:
        """A person's clear of exactly what they were shown (the guard app's unlock card).

        Under this file's lock: when the file no longer reads as ``shown`` (count, entries or damaged state) nothing is
        removed and the answer is False. Otherwise the ``ledger_clear`` history line is written first, as the terminal
        command does (a history that cannot be written does not stop a person), and the file is removed. True when it is
        gone. Raises ``LedgerError`` when it cannot be removed, or when another process keeps the file's lock for
        ``SHOWN_LOCK_WAIT_S``.
        """
        with self._exclusive(wait_s=SHOWN_LOCK_WAIT_S):
            if self.state() != shown:
                return False
            try:
                append_event(self._dir, {"event": "ledger_clear", "by": "person", "count": shown.count, "entries": shown.entries})
            except OSError as exc:
                print(f"the unknowns history could not be written ({type(exc).__name__}); clearing anyway", file=sys.stderr)
            with contextlib.suppress(FileNotFoundError):
                os.unlink(self._path)
            self._fsync_dir()
            return True

    def recover(self, ids: Collection[str], evidence: Mapping[str, object]) -> int:
        """Remove the entries with these ids, after their evidence reached the latch history; return how many went.

        Raises ``LedgerError``, with nothing removed, when the file is corrupt, ``evidence`` is empty or cannot be written. What
        stays a person's: an entry without an id, the count above the listed entries, and the entry that replaced a corrupt file
        (it stands for an unknown number of UNKNOWNs). The caller must have checked each named call with the policy in
        ``recover`` mode.
        """
        with self._exclusive():
            before = self.state()
            if before.corrupt:
                raise LedgerError(before.problem)
            if not evidence:
                raise LedgerError("there is no evidence")
            gone = [e for e in before.entries if isinstance(e.get("id"), str) and e["id"] in ids and "replaced_corrupt_file" not in e]
            if not gone:
                return 0
            try:
                append_event(self._dir, {"event": "ledger_clear", "by": "maint_recover", "ids": [e["id"] for e in gone],
                                         "entries": gone, "evidence": dict(evidence)})
            except (OSError, TypeError, ValueError, RecursionError) as exc:
                raise LedgerError(f"the evidence could not be written ({type(exc).__name__})") from exc
            keep = [e for e in before.entries if e not in gone]
            self._write({"schema": SCHEMA, "count": max(before.count - len(gone), len(keep)), "entries": keep})
            return len(gone)

    @contextlib.contextmanager
    def _exclusive(self, wait_s: float | None = None):
        """Hold the folder's lock. With ``wait_s``, give up (``LedgerError``) when it is not free by then."""
        try:
            self._dir.mkdir(parents=True, exist_ok=True, mode=0o700)
            dir_fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
        except OSError as exc:
            raise LedgerError(f"cannot open {self._dir}: {exc}") from exc
        try:
            _flock_by(dir_fd, wait_s)
            yield
        except OSError as exc:
            raise LedgerError(f"cannot update {UNKNOWN_FILE}: {exc}") from exc
        finally:
            os.close(dir_fd)

    def _write(self, doc: dict[str, Any]) -> None:
        tmp = self._path.with_name(UNKNOWN_FILE + ".tmp")
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            data = json.dumps(doc, sort_keys=True).encode("utf-8")
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, self._path)
        self._fsync_dir()

    def _fsync_dir(self) -> None:
        fd = os.open(self._dir, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _flock_by(fd: int, wait_s: float | None) -> None:
    """``flock`` exclusively; with ``wait_s`` raise ``OSError`` (``ETIMEDOUT``) when it is not free by then."""
    if wait_s is None:
        fcntl.flock(fd, fcntl.LOCK_EX)
        return
    deadline = time.monotonic() + wait_s
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return
        except BlockingIOError:
            if time.monotonic() >= deadline:
                raise OSError(errno.ETIMEDOUT, f"{UNKNOWN_FILE} is locked by another process") from None
            time.sleep(LOCK_STEP_S)


def run_unknowns(
    state_dir: Path,
    *,
    clear: bool,
    out: TextIO,
    stdin_tty: bool,
    stdout_tty: bool,
    ask: Callable[[str], str],
) -> int:
    """The ``unknowns`` subcommand: list the pending UNKNOWNs; with ``clear`` ask ``y/N`` on a terminal.

    Returns the exit code: 0 done, 2 refused (no terminal, or the answer was not ``y``), 1 the file could not be updated.
    """
    ledger = UnknownLedger(state_dir)
    pending = ledger.state()
    if pending.corrupt:
        print(f"unresolved UNKNOWN calls: UNKNOWN STATE - {pending.problem} (counts as non-zero)", file=out)
    else:
        print(f"unresolved UNKNOWN calls: {pending.count}", file=out)
    for entry in pending.entries:
        print(f"  {entry.get('t', '?')}  {entry.get('tool', '?')}  run={entry.get('run', '')}", file=out)
    if not clear:
        if pending.blocks:
            print(f"after checking the console, clear with: {CLEAR_COMMAND}", file=out)
        return 0
    if not (stdin_tty and stdout_tty):
        print("refusing to clear: this needs a person at a terminal (stdin and stdout must both be a TTY)", file=out)
        return 2
    if not pending.blocks:
        print("nothing to clear", file=out)
        return 0
    answer = ask("Have you checked the console and want to clear these? y/N ").strip().lower()
    if answer != "y":
        print("not cleared", file=out)
        return 2
    try:
        append_event(state_dir, {"event": "ledger_clear", "by": "person", "count": pending.count, "entries": pending.entries})
    except OSError as exc:
        print(f"could not write the latch history ({exc.strerror or exc}); clearing anyway", file=out)
    try:
        cleared = ledger.clear()
    except LedgerError as exc:
        print(f"could not clear: {exc}", file=out)
        return 1
    print(f"cleared {cleared}", file=out)
    return 0
