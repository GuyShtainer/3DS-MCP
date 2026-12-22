"""The update ledger of one console (AUTO-UPDATE-PLAN 6.3 "Ledger and state", AU4b).

One JSON file, ``module-ledger.json``, in the console's own state folder, mode 0600. It holds what a hands-free module
update must remember between runs and nothing else: no address, title, path or link key. Frozen keys (the SHA-256 of a
build's frozen source set) get in only through ``3ds-mcp rosalina update --record-running``, which asks a person at a
Terminal; see ``updatecmds``. The ledger is a plain file of the same user, so it stops accidents, not an agent that sets
out to write it. The real lock is the auto-update switch on the console, off by default and turned on only by a real press.

The build row holds its own number, SHA-256 and frozen key, because manifests are overwritten by the next build.

A missing file is an empty ledger. A file that cannot be read, is damaged, is a symlink or has an unknown version raises
``LedgerError``: never an empty ledger, because an empty ledger would forget an open update or a stop flag.
Writes: temp file, fsync, ``os.replace``, fsync of the folder, under an ``flock`` on ``module-ledger.lock``.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import math
import os
import re
import stat
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field, replace
from pathlib import Path

LEDGER_FILE = "module-ledger.json"
LOCK_FILE = "module-ledger.lock"
VERSION = 1
DAY_S = 24 * 3600.0
LOCK_WAIT_S = 10.0
LOCK_STEP_S = 0.05
ROLLBACK_CAUSES = ("timer", "boots", "page", "unknown")
UNREAD = "unread"  # ``OpenRow.result_file`` when the file's digit could not be read
STOP_TWO_ROLLBACKS = "two rollbacks within 24 hours"

_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX8 = re.compile(r"[0-9a-f]{8}")
_SET = re.compile(r"[a-z0-9][a-z0-9-]*")


class LedgerError(Exception):
    """The update record cannot be read or written. Its text names the file by name only."""


def unreadable_text() -> str:
    """The one sentence a person gets for a ledger that cannot be read."""
    return (f"the update record on this Mac cannot be read; no update runs until a person has looked at it ({LEDGER_FILE})")


@dataclass(frozen=True)
class BuildRow:
    """A build as the ledger remembers it: its number, SHA-256, frozen key (64 hex digits), set name and the time it was put on."""

    build: int
    sha256: str
    frozen_key: str
    set: str
    at: float

    def as_json(self) -> dict[str, object]:
        return {"build": self.build, "sha256": self.sha256, "frozen_key": self.frozen_key, "set": self.set, "at": self.at}


@dataclass(frozen=True)
class OpenRow:
    """An update that was started and not settled. ``boot_count`` is STATUS just before the apply; ``result_file`` the digit in
    the console's update-result file before the apply (None: the file was missing; ``UNREAD``: it could not be read);
    ``before_trial_result`` is the result byte (STATUS 137) of that same STATUS, or None when it was not read."""

    old_sha4: str
    new: BuildRow
    old: BuildRow
    at: float
    step: str
    sitting: bool
    boot_count: int
    result_file: int | str | None
    before_trial_result: int | None = None  # STATUS byte 137 just before the apply; an old ledger without the field reads as None

    def as_json(self) -> dict[str, object]:
        return {"old_sha4": self.old_sha4, "new": self.new.as_json(), "old": self.old.as_json(), "at": self.at, "step": self.step,
                "sitting": self.sitting, "boot_count": self.boot_count, "result_file": self.result_file,
                "before_trial_result": self.before_trial_result}


@dataclass(frozen=True)
class Apply:
    """One apply, counted against the daily cap (an update that rolled back counts too)."""

    build: int
    at: float
    sitting: bool


@dataclass(frozen=True)
class Rollback:
    """One rollback and why (``timer``, ``boots``, ``page`` or ``unknown``)."""

    build: int
    at: float
    cause: str
    sitting: bool


@dataclass(frozen=True)
class Stop:
    """The stop flag: no update runs until a person clears it."""

    reason: str
    at: float


@dataclass(frozen=True)
class Ledger:
    """The whole record. ``builds`` are rows a person put on; ``running`` is the build this Mac last saw run."""

    builds: tuple[BuildRow, ...] = ()
    running: BuildRow | None = None
    open: OpenRow | None = None
    applies: tuple[Apply, ...] = ()
    rollbacks: tuple[Rollback, ...] = ()
    stop: Stop | None = None

    def as_json(self) -> dict[str, object]:
        return {"v": VERSION, "builds": [b.as_json() for b in self.builds], "running": self.running.as_json() if self.running else None,
                "open": self.open.as_json() if self.open else None,
                "applies": [{"build": a.build, "at": a.at, "sitting": a.sitting} for a in self.applies],
                "rollbacks": [{"build": r.build, "at": r.at, "cause": r.cause, "sitting": r.sitting} for r in self.rollbacks],
                "stop": {"reason": self.stop.reason, "at": self.stop.at} if self.stop else None}


# ---- reading (strict: anything that does not fit is a LedgerError) ----

def _bad(why: str) -> LedgerError:
    return LedgerError(f"{unreadable_text()}: {why}")


def _int(value: object, what: str, *, low: int = 0) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < low:
        raise _bad(f"{what} is not a whole number")
    return value


def _num(value: object, what: str) -> float:
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise _bad(f"{what} is not a time")
    return float(value)


def _flag(value: object, what: str) -> bool:
    if not isinstance(value, bool):
        raise _bad(f"{what} is not true or false")
    return value


def _text(value: object, what: str, pattern: re.Pattern[str] | None = None) -> str:
    if not isinstance(value, str) or (pattern is not None and not pattern.fullmatch(value)) or not value:
        raise _bad(f"{what} is not valid")
    return value


def _obj(value: object, keys: tuple[str, ...], what: str) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise _bad(f"{what} has the wrong fields")
    return value


def _build_row(value: object, what: str) -> BuildRow:
    row = _obj(value, ("build", "sha256", "frozen_key", "set", "at"), what)
    return BuildRow(_int(row["build"], what), _text(row["sha256"], what, _HEX64), _text(row["frozen_key"], what, _HEX64),
                    _text(row["set"], what, _SET), _num(row["at"], what))


def _open_row(value: object) -> OpenRow:
    if isinstance(value, dict) and "before_trial_result" not in value:  # a ledger written before AU4FIX
        value = {**value, "before_trial_result": None}
    row = _obj(value, ("old_sha4", "new", "old", "at", "step", "sitting", "boot_count", "result_file", "before_trial_result"), "open")
    result = row["result_file"]
    before = row["before_trial_result"]
    if not (before is None or (isinstance(before, int) and not isinstance(before, bool) and 0 <= before <= 255)):
        raise _bad("before_trial_result is not valid")
    if not (result is None or result == UNREAD or (isinstance(result, int) and not isinstance(result, bool) and 0 <= result <= 9)):
        raise _bad("result_file is not valid")
    return OpenRow(_text(row["old_sha4"], "old_sha4", _HEX8), _build_row(row["new"], "open.new"), _build_row(row["old"], "open.old"),
                   _num(row["at"], "open.at"), _text(row["step"], "open.step"), _flag(row["sitting"], "open.sitting"),
                   _int(row["boot_count"], "boot_count"), result, before)


def parse(data: object) -> Ledger:
    """The ledger a decoded JSON value stands for; ``LedgerError`` when it is anything else."""
    if isinstance(data, dict) and data.get("v") != VERSION:
        raise _bad("an unknown version")
    top = _obj(data, ("v", "builds", "running", "open", "applies", "rollbacks", "stop"), "the record")
    lists = {name: top[name] for name in ("builds", "applies", "rollbacks")}
    if not all(isinstance(v, list) for v in lists.values()):
        raise _bad("a list is not a list")
    applies = []
    for row in lists["applies"]:
        row = _obj(row, ("build", "at", "sitting"), "applies")
        applies.append(Apply(_int(row["build"], "applies"), _num(row["at"], "applies"), _flag(row["sitting"], "applies")))
    rollbacks = []
    for row in lists["rollbacks"]:
        row = _obj(row, ("build", "at", "cause", "sitting"), "rollbacks")
        if row["cause"] not in ROLLBACK_CAUSES:
            raise _bad("a rollback cause is not valid")
        rollbacks.append(Rollback(_int(row["build"], "rollbacks"), _num(row["at"], "rollbacks"), str(row["cause"]), _flag(row["sitting"], "rollbacks")))
    stop = None
    if top["stop"] is not None:
        row = _obj(top["stop"], ("reason", "at"), "stop")
        stop = Stop(_text(row["reason"], "stop.reason"), _num(row["at"], "stop.at"))
    return Ledger(tuple(_build_row(r, "builds") for r in lists["builds"]),
                  None if top["running"] is None else _build_row(top["running"], "running"),
                  None if top["open"] is None else _open_row(top["open"]), tuple(applies), tuple(rollbacks), stop)


def _read_file(path: Path) -> Ledger:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except FileNotFoundError:
        return Ledger()
    except OSError as exc:  # a symlink (ELOOP), no permission, ...
        raise _bad(errno.errorcode.get(exc.errno or 0, "error")) from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise _bad("not a file")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            raw = handle.read()
    except OSError as exc:
        raise _bad(errno.errorcode.get(exc.errno or 0, "error")) from exc
    finally:
        os.close(fd)
    try:
        return parse(json.loads(raw.decode("utf-8")))
    except (ValueError, RecursionError) as exc:  # cut or damaged JSON, bad UTF-8
        raise _bad("damaged") from exc


# ---- writing ----

def _write_file(directory: Path, ledger: Ledger) -> None:
    """Temp file, fsync, rename over the ledger, fsync of the folder. A raise leaves the old file and no temp file."""
    target = directory / LEDGER_FILE
    temp = directory / f"{LEDGER_FILE}.{os.getpid()}.tmp"
    payload = json.dumps(ledger.as_json(), sort_keys=True, indent=1).encode("utf-8")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


@contextlib.contextmanager
def _lock(directory: Path, wait_s: float) -> Iterator[None]:
    directory.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    except OSError as exc:
        raise _bad(errno.errorcode.get(exc.errno or 0, "error")) from exc
    try:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise LedgerError(f"the update record is in use by another run ({LOCK_FILE}); try again") from None
                time.sleep(LOCK_STEP_S)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _last_day(rows: tuple[Apply, ...] | tuple[Rollback, ...], now: float) -> int:
    """Rows in the last 24 hours by the wall clock. A clock moved forward makes the counts forget (a clock moved back keeps them): these
    counts stop slips, they are not a lock."""
    return sum(1 for r in rows if now - r.at < DAY_S)


def _with_rollback(ledger: Ledger, build: int, cause: str, now: float, sitting: bool) -> Ledger:
    """``ledger`` with one more rollback row; the second one within 24 hours sets the stop flag, except in a sitting."""
    rows = (*ledger.rollbacks, Rollback(build, now, cause, sitting))
    stop = ledger.stop
    if stop is None and not sitting and _last_day(rows, now) >= 2:
        stop = Stop(STOP_TWO_ROLLBACKS, now)
    return replace(ledger, rollbacks=rows, stop=stop)


@dataclass(frozen=True)
class LedgerStore:
    """The ledger of one console: ``directory`` is ``config.console_state_dir(id)``. Every change reads, changes and writes under the
    lock, and is on disk (fsync) before it returns."""

    directory: Path
    wait_s: float = field(default=LOCK_WAIT_S, compare=False)

    def read(self) -> Ledger:
        """The ledger (empty when there is no file); ``LedgerError`` when the file is unreadable."""
        return _read_file(self.directory / LEDGER_FILE)

    def _change(self, change: Callable[[Ledger], Ledger]) -> Ledger:
        with _lock(self.directory, self.wait_s):
            ledger = change(self.read())
            parse(json.loads(json.dumps(ledger.as_json())))  # what is written must read back; a bad value raises and the old file stays
            _write_file(self.directory, ledger)
            return ledger

    def add_running(self, row: BuildRow, now: float | None = None) -> Ledger:
        """``--record-running``: put the build's row on (one row per SHA-256) and make it the build this Mac saw running.

        It also closes an open update, in the same write: the person has typed the digits and STATUS showed state NONE with this build,
        so nothing is in doubt. When the row is the open update's own new build, ``open`` just clears (it worked). Any other build
        clears it and adds one ``unknown`` rollback row for the open update's new build, with the two-in-24-hours stop rule of
        ``record_rollback``. ``now`` defaults to the row's own time."""
        def change(ledger: Ledger) -> Ledger:
            rows = tuple(b for b in ledger.builds if b.sha256 != row.sha256) + (row,)
            changed = replace(ledger, builds=rows, running=row)
            opened = ledger.open
            if opened is None:
                return changed
            if opened.new.sha256 == row.sha256:
                return replace(changed, open=None)
            return _with_rollback(replace(changed, open=None), opened.new.build, "unknown", row.at if now is None else now, opened.sitting)
        return self._change(change)

    def open_update(self, *, new: BuildRow, old: BuildRow, old_sha4: str, now: float, step: str, sitting: bool, boot_count: int,
                    result_file: int | str | None, before_trial_result: int | None = None) -> Ledger:
        """Open an update and count the apply against the daily cap. AU4c2 calls it before the apply frame is sent, so a killed Mac
        leaves a trace. ``before_trial_result`` is STATUS byte 137 of the STATUS read just before the apply (m3)."""
        def change(ledger: Ledger) -> Ledger:
            opened = OpenRow(old_sha4, new, old, now, step, sitting, boot_count, result_file, before_trial_result)
            return replace(ledger, open=opened, applies=(*ledger.applies, Apply(new.build, now, sitting)))
        return self._change(change)

    def clear_open(self) -> Ledger:
        """Close the open update with no row (the apply never happened)."""
        return self._change(lambda ledger: replace(ledger, open=None))

    def record_rollback(self, cause: str, now: float, sitting: bool) -> Ledger:
        """A rollback: add the row (of the open update's new build) and clear ``open``. The second one within 24 hours also sets the
        stop flag, except in a sitting (it rolls back on purpose several times)."""
        if cause not in ROLLBACK_CAUSES:
            raise ValueError(f"cause must be one of {ROLLBACK_CAUSES}")

        def change(ledger: Ledger) -> Ledger:
            return _with_rollback(replace(ledger, open=None), ledger.open.new.build if ledger.open else 0, cause, now, sitting)
        return self._change(change)

    def record_stuck(self, reason: str, now: float) -> Ledger:
        """The console could not go back (STUCK): the stop flag is set, in a sitting too. ``open`` stays until it is settled."""
        return self._change(lambda ledger: replace(ledger, stop=Stop(reason, now)))

    def record_success(self, new: BuildRow, now: float) -> Ledger:
        """The update was committed: clear ``open`` and make ``new`` the running build (``now`` is when the row says it began to run)."""
        return self._change(lambda ledger: replace(ledger, open=None, running=replace(new, at=now)))

    def clear_stop(self) -> Ledger:
        """``--clear-stop``: clear the flag."""
        return self._change(lambda ledger: replace(ledger, stop=None))
