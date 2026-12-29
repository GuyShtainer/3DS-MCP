"""The put over FTP (FTP-PLAN 4.2, 4.4; FTP-F3 part a): plain functions over :class:`FtpConn`, no gate and no async.

ftpd has no atomic write: ``STOR`` empties its target when it opens it, its ``226`` proves nothing, and ``RNTO`` onto a file deletes
that file without a word. So a put never writes the target (X) itself:

1. look at X and at the old-copy name (Old); 2. ``STOR`` the bytes to a temporary name (Temp) beside X; 3. read Temp back and compare
its length and SHA-256 with the Mac's; 4. rename X to Old (when X existed) and look that X is gone; 5. rename Temp to X; 6. look that
X is a file of the right size; 7. delete Old.

The new bytes come from a :class:`Source`: bytes in memory for :func:`ftp_put`; the upload job (``ftpjob``) gives a file on
the Mac and overrides what a job does differently. Before each ``STOR`` and each rename the step goes to ``PutEnv.record``
(FULL-FTP-PLAN 3.4): when it cannot be written, the step is not begun. A result other than UNKNOWN clears the record; after an
UNKNOWN the caller clears it once its latch is written. The old file is at X or at Old at every moment until step 6 has seen the new one.

Every changing command that fails or is cut ends in :func:`find_out`: a hard close, ONE new connection, a look at every name, a wait,
a second look. Only two equal looks that are a row of the caller's table are believed; anything else is UNKNOWN (reason
``ftp_unsettled``, the three names in the text). The put never opens a third connection. A put ends OK only when every step answered
well; a put that was found out to be complete is FAILED ("the new file is in place"), because the call did not see it happen.
"""

from __future__ import annotations

import dataclasses
import hashlib
import secrets
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from threeds_mcp.files.ftpconn import Absent, Done, Entry, Fault, FtpConn, Result
from threeds_mcp.files.policy import ftp_in_main
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused, unknown

FTP_PUT_CAP_BYTES = 4 * 1024 * 1024  # a put over FTP moves at most this much
TEMP_MARK = ".mcp-ftp-"  # Temp is X + TEMP_MARK + 6 random hex characters
OLD_SUFFIX = ".mcp-ftp-old"  # Old is X + OLD_SUFFIX
NO_RECORD = "the record of the step could not be written on the Mac, so it was not begun"
SWAP_MIN_LEFT_S = 12.0  # step 3b: fewer seconds left than this: the swap is not begun
LOOK_GAP_S = 1.0  # finding out: at least this long between the two looks

Seen = Entry | None  # one look at a name: None = absent
Looks = dict[str, Seen]
Row = tuple[str, Callable[[Looks], bool]]  # a row of a table of known states: its name and its test


@dataclass(frozen=True)
class PutEnv:
    """What a put needs from outside, so that it needs no gate: ``reopen(total_s)`` opens the one new connection of a finding out;
    ``fence(op, path, path2)`` is the change fence (a refusal or None); ``state_sent`` and ``effect(text)`` are the gate marks
    (before the first command that may change the card; just before a command that changes a real name); ``show(text, *paths)``
    masks title ids; ``left()`` is the seconds the call has left (None: the connection's own); ``pause(s)`` waits; ``token()`` gives
    Temp its six hex characters; ``record(op, path, temp)`` keeps the open step (``stor`` or ``rename``) on disk and raises
    ``OSError`` when it cannot, ``record("", "", "")`` removes it (``ftprecord.put_recorder``)."""

    reopen: Callable[[float], Result[FtpConn]]
    fence: Callable[[str, str, str | None], ToolResult | None]
    state_sent: Callable[[], None]
    effect: Callable[[str], None]
    show: Callable[..., str] = lambda text, *paths: text
    left: Callable[[], float] | None = None
    pause: Callable[[float], None] = time.sleep
    token: Callable[[], str] = lambda: secrets.token_hex(3)
    record: Callable[[str, str, str], None] | None = None


class Source(Protocol):
    """The new content of one put: its length, its SHA-256 and the two ways it meets the card."""

    size: int
    digest: str

    def store(self, conn: FtpConn, path: str) -> Result[Any]:
        """``STOR`` the content to ``path``."""

    def read_back(self, conn: FtpConn, path: str) -> Result[tuple[int, str]]:
        """What the card holds at ``path``: its length and SHA-256."""


class BytesSource:
    """Content that is in memory: the small put."""

    def __init__(self, data: bytes) -> None:
        self.data, self.size = data, len(data)
        self.digest = hashlib.sha256(data).hexdigest()

    def store(self, conn: FtpConn, path: str) -> Result[Any]:
        return conn.store(path, self.data)

    def read_back(self, conn: FtpConn, path: str) -> Result[tuple[int, str]]:
        read = conn.read_all(path, limit=self.size)
        if isinstance(read, Fault):
            return read
        return Done((len(read.value), hashlib.sha256(read.value).hexdigest()))


@dataclass(frozen=True)
class Found:
    """What :func:`find_out` believes: ``row`` is the table row both looks matched, ``looks`` what was seen, ``conn`` the one new
    connection (alive: the caller may use it and must close it)."""

    row: str
    looks: Looks
    conn: FtpConn


def _look(conn: FtpConn, name: str) -> Seen | Fault:
    found = conn.stat(name)
    if isinstance(found, Absent):
        return None
    return found.value if isinstance(found, Done) else found


def _look_all(conn: FtpConn, names: Sequence[str]) -> Looks | None:
    looks: Looks = {}
    for name in names:
        seen = _look(conn, name)
        if isinstance(seen, Fault):
            return None
        looks[name] = seen
    return looks


def find_out(conn: FtpConn, env: PutEnv, names: Sequence[str], rows: Sequence[Row]) -> Found | None:
    """FTP-PLAN 4.4. Hard-close ``conn`` (control and data socket), open ONE new connection with the time that is left, look at every
    one of ``names``, wait ``LOOK_GAP_S``, look again. Returns the first row of ``rows`` that holds for the looks when the two looks
    are equal; None for anything else (a look that fails, no connection, no time, looks that differ, no row): the caller says UNKNOWN.
    ``rows`` is the table of known states, each ``(name, test(looks))``; a name's look is None (absent) or an ``Entry``."""
    conn.hard_close()
    left = env.left() if env.left is not None else conn.remaining()
    if left < LOOK_GAP_S + 1.0:
        return None
    opened = env.reopen(left)
    if not isinstance(opened, Done):
        return None
    fresh = opened.value
    first = _look_all(fresh, names)
    if first is not None:
        env.pause(LOOK_GAP_S)
        second = _look_all(fresh, names)
        if second == first:
            for row, test in rows:
                if test(first):
                    return Found(row, first, fresh)
    fresh.close()
    return None


def _is_file(seen: Seen) -> bool:
    return seen is not None and not seen.is_dir


def _size(seen: Seen) -> int | None:
    return None if seen is None or seen.is_dir else seen.size


def _reason(fault: Fault) -> Reason:
    return Reason.FTP_LOST if fault.kind in ("lost", "deadline") else Reason.FTP_ERROR


class _Put:
    """One put: the names, the steps and the finding out. ``run`` is the only entry."""

    cap: int | None = FTP_PUT_CAP_BYTES  # None: no limit (a job)

    def __init__(self, conn: FtpConn, env: PutEnv, path: str, source: Source) -> None:
        self.conn, self.env, self.source = conn, env, source
        self.x = path
        self.temp = f"{path}{TEMP_MARK}{env.token()}"
        self.old = f"{path}{OLD_SUFFIX}"
        self.existed = False
        self.old_size: int | None = None

    # --- words -------------------------------------------------------------------------------------------------------
    def say(self, text: str) -> str:
        return self.env.show(text, self.x, self.temp, self.old)

    def _data(self, **extra: Any) -> dict[str, Any]:
        return {"path": self.env.show(self.x, self.x), "route": "ftp", **extra}

    def refuse(self, reason: Reason, text: str) -> ToolResult:
        return dataclasses.replace(refused(reason, self.say(text)), data=self._data())

    def fail(self, reason: Reason, text: str, **extra: Any) -> ToolResult:
        return failed(reason, self.say(text), **self._data(**extra))

    def unsettled(self, text: str) -> ToolResult:
        return unknown(Reason.FTP_UNSETTLED, self.say(text), **self._data())

    def lost_names(self, why: str) -> ToolResult:
        """UNKNOWN with all three names: the finding out could not prove a known state."""
        return self.unsettled(f"{why}; the state of {self.x} cannot be proven. The new bytes may be at {self.temp}, the old file at {self.old} "
                              f"or at {self.x}; look at the card and settle it by hand")

    # --- the record --------------------------------------------------------------------------------------------------
    def note(self, op: str) -> bool:
        """The open step goes to disk before it is begun; False: it could not, so it must not be begun."""
        if self.env.record is None:
            return True
        try:
            self.env.record(op, self.x, self.temp)
        except OSError:
            return False
        return True

    # --- the fence ---------------------------------------------------------------------------------------------------
    def fenced(self) -> ToolResult | None:
        """Every name through the fence before anything is sent: write X and Temp, rename X to Old and Temp to X, delete Old. Outside
        ``/3ds`` and ``/3ds-mcp`` only the two writes: there a put only adds, and ``step1_look`` asks about a file that is there."""
        checks = [("write", self.x, None), ("write", self.temp, None)]
        if ftp_in_main(self.x):
            checks += [("rename", self.x, self.old), ("rename", self.temp, self.x), ("delete", self.old, None)]
        for check in checks:
            if (refusal := self._ask(*check)) is not None:
                return refusal
        return None

    def _ask(self, op: str, one: str, other: str | None) -> ToolResult | None:
        refusal = self.env.fence(op, one, other)
        return None if refusal is None else dataclasses.replace(refusal, data={**refusal.data, **self._data()})

    # --- steps -------------------------------------------------------------------------------------------------------
    def step1_look(self) -> ToolResult | None:
        x = _look(self.conn, self.x)
        if isinstance(x, Fault):
            return self.fail(_reason(x), f"{self.x} was not touched; {x.text}")
        old = _look(self.conn, self.old)
        if isinstance(old, Fault):
            return self.fail(_reason(old), f"{self.x} was not touched; {old.text}")
        if x is not None and x.is_dir:
            return self.refuse(Reason.BAD_ARGUMENT, f"{self.x} is a folder; a put replaces a file only")
        if old is not None and x is not None:
            return self.refuse(Reason.BAD_ARGUMENT, f"an earlier put left its old copy at {self.old}; delete it with `n3ds_rm` if you do not need it")
        if old is not None:
            return self.refuse(Reason.BAD_ARGUMENT, f"an earlier put stopped half way; the old file is at {self.old}; rename it back with `n3ds_rename`")
        self.existed = x is not None
        self.old_size = None if x is None else x.size
        if self.existed and not ftp_in_main(self.x):
            return self._ask("replace", self.x, None)
        return None

    def step2_store(self) -> ToolResult | None:
        if not self.note("stor"):
            return self.fail(Reason.FTP_ERROR, f"{self.x} was not touched; {NO_RECORD}")
        self.env.state_sent()
        stored = self.source.store(self.conn, self.temp)
        if isinstance(stored, Fault):  # the connection is dead and ftpd's old session may still write the tail: nothing is deleted
            return self.fail(_reason(stored), f"{self.x} was not touched; an unfinished copy may be at {self.temp} ({stored.text})")
        return None

    def step3_read_back(self) -> ToolResult | None:
        size = self.source.size
        read = self.source.read_back(self.conn, self.temp)
        if isinstance(read, Fault):
            if self.conn.alive:  # too_big: the connection lives and Temp is longer than what was sent
                return self._drop_temp(f"ftpd holds {read.size} bytes at the copy, not {size}")
            return self.fail(_reason(read), f"{self.x} was not touched; the copy at {self.temp} could not be read back ({read.text})")
        length, digest = read.value
        if length != size:
            return self._drop_temp(f"ftpd holds {length} bytes at the copy, not {size}")
        if digest != self.source.digest:
            return self._drop_temp("the copy read back differs from the bytes sent")
        return None

    def _drop_temp(self, why: str, conn: FtpConn | None = None) -> ToolResult:
        """FAILED with X untouched: delete Temp on a live connection, else say where it is."""
        use = conn or self.conn
        if use.alive and isinstance(use.delete(self.temp), Done):
            return self.fail(Reason.FTP_ERROR, f"{self.x} was not touched; {why}; the copy was removed")
        return self.fail(Reason.FTP_ERROR, f"{self.x} was not touched; {why}; the copy is at {self.temp}")

    def step3b_time(self) -> ToolResult | None:
        left = self.env.left() if self.env.left is not None else self.conn.remaining()
        if left >= SWAP_MIN_LEFT_S:
            return None
        gone = self.conn.alive and isinstance(self.conn.delete(self.temp), Done)
        tail = "the copy was removed" if gone else f"the copy is at {self.temp}"
        return self.fail(Reason.DEADLINE, f"{self.x} was not touched; too little time is left to swap it safely ({tail})")

    def step3c_recheck(self) -> ToolResult | None:
        """FTPFIX m5: step 1's look may be 20 s old. Right before step 4 look at X (the same file, the same size) and at Old (absent); if
        either changed, nothing is moved and the copy is dropped. A rewrite with the same size, or a change in the instant after this
        look, cannot be seen over FTP."""
        x = _look(self.conn, self.x)
        if isinstance(x, Fault):
            return self.settle(f"looking at {self.x}", x)
        old = _look(self.conn, self.old)
        if isinstance(old, Fault):
            return self.settle(f"looking at {self.old}", old)
        if old is not None:
            return self._drop_temp(f"another program made {self.old} meanwhile, so nothing was moved")
        if not _is_file(x) or _size(x) != self.old_size:
            return self._drop_temp(f"another program changed {self.x} meanwhile, so nothing was moved")
        return None

    def step4_move_old(self) -> ToolResult | None:
        if not self.note("rename"):
            return self._drop_temp(NO_RECORD)
        self.env.effect(self.say(f"{self.x} may have been renamed to {self.old} over FTP"))
        moved = self.conn.rename_raw(self.x, self.old)
        return self.settle(f"renaming {self.x} to {self.old}", moved)

    def step4b_gone(self) -> ToolResult | None:
        seen = _look(self.conn, self.x)
        if isinstance(seen, Fault):
            return self.settle(f"looking at {self.x}", seen)
        if seen is None:
            return None
        if self.existed:
            return self.fail(Reason.FTP_ERROR, f"another program made {self.x} meanwhile; the old file is at {self.old}, the new bytes at {self.temp}")
        return self._drop_temp(f"another program made {self.x} meanwhile")

    def step5_move_new(self) -> ToolResult | None:
        if not self.note("rename"):
            return self.way_back(self.conn) if self.existed else self._drop_temp(NO_RECORD)
        self.env.effect(self.say(f"{self.temp} may have been renamed to {self.x} over FTP"))
        moved = self.conn.rename_raw(self.temp, self.x)
        return self.settle(f"renaming {self.temp} to {self.x}", moved)

    def step6_check(self) -> ToolResult | None:
        seen = _look(self.conn, self.x)
        if isinstance(seen, Fault):
            return self.settle(f"looking at {self.x}", seen)
        if _is_file(seen) and _size(seen) == self.source.size:
            return None
        return self.settle(f"{self.x} is not the new file after the rename", None)

    def step7_delete_old(self) -> ToolResult | None:
        old = _look(self.conn, self.old)  # FTPFIX m5: only the copy this put made is deleted (same size as the file it replaced)
        if isinstance(old, Fault):
            return self.settle(f"looking at {self.old}", old)
        if old is None:
            return None
        if not _is_file(old) or _size(old) != self.old_size:
            return self.fail(Reason.FTP_ERROR, f"the new file is in place at {self.x}; {self.old} is not the old file any more, so it was not deleted")
        self.env.effect(self.say(f"{self.old} may have been deleted over FTP"))
        deleted = self.conn.delete(self.old)
        return self.settle(f"deleting {self.old}", deleted)

    # --- finding out -------------------------------------------------------------------------------------------------
    def state(self, looks: Looks) -> str | None:
        """The row of the table of known states that two equal looks match, or None. Where the old and the new size are equal, Temp
        and Old decide the row, never the size alone."""
        here, temp, old = looks[self.x], looks[self.temp], looks[self.old]
        new_here = _is_file(here) and _size(here) == self.source.size
        if self.existed:
            if _is_file(here) and _size(here) == self.old_size and _is_file(temp) and old is None:
                return "untouched"
            if here is None and _is_file(temp) and _is_file(old):
                return "swapped_away"
            if new_here and temp is None and _is_file(old):
                return "new_old_kept"
            if new_here and temp is None and old is None:
                return "new_old_gone"
            if _is_file(here) and _is_file(temp) and _is_file(old):
                return "stranger"
            return None
        if here is None and _is_file(temp) and old is None:
            return "nothing"
        if new_here and temp is None and old is None:
            return "new_in_place"
        if _is_file(here) and _is_file(temp) and old is None:
            return "stranger"
        return None

    def rows(self) -> list[Row]:
        names = ("untouched", "swapped_away", "new_old_kept", "new_old_gone", "stranger") if self.existed else ("nothing", "new_in_place", "stranger")
        return [(name, lambda looks, name=name: self.state(looks) == name) for name in names]

    def settle(self, what: str, outcome: Result[Any] | None) -> ToolResult | None:
        """The end of a changing step or a look: None when it answered well (a ``Done``), else the finding out ends the put."""
        if isinstance(outcome, Done):
            return None
        found = self.find()
        if found is None:
            return self.lost_names(f"{what} did not finish and the finding out could not prove a known state")
        try:
            return self.answer(found)
        finally:
            found.conn.close()

    def find(self) -> Found | None:
        return find_out(self.conn, self.env, (self.x, self.temp, self.old), self.rows())

    def _remove_temp(self, conn: FtpConn) -> str:
        if conn.alive and isinstance(conn.delete(self.temp), Done):
            return "the copy at " + self.temp + " was removed"
        return f"the copy is at {self.temp}"

    def answer(self, found: Found) -> ToolResult:
        row, conn = found.row, found.conn
        if row == "untouched":
            return self.fail(Reason.FTP_ERROR, f"{self.x} is untouched; {self._remove_temp(conn)}")
        if row == "swapped_away":
            return self.way_back(conn)
        if row == "new_old_kept":
            return self.fail(Reason.FTP_ERROR, f"the new file is in place at {self.x}; the old copy is still at {self.old}")
        if row == "new_old_gone":
            return self.fail(Reason.FTP_ERROR, f"the new file is in place at {self.x} and the old copy is gone; only the answer was lost")
        if row == "new_in_place":
            return self.fail(Reason.FTP_ERROR, f"the new file is in place at {self.x}; only the answer was lost")
        if row == "nothing":
            return self.fail(Reason.FTP_ERROR, f"nothing is at {self.x}; {self._remove_temp(conn)}")
        if self.existed:  # stranger: touch nothing
            return self.fail(Reason.FTP_ERROR, f"another file appeared at {self.x}; nothing was replaced; the old file is at {self.old}, "
                                               f"the new bytes at {self.temp}")
        return self.fail(Reason.FTP_ERROR, f"another file appeared at {self.x}; {self._remove_temp(conn)}")

    def way_back(self, conn: FtpConn) -> ToolResult:
        """X is missing, Old and Temp are there: put the old file back, once, right after a look that shows X missing."""
        back = f"the old file is at {self.old}; rename it to {self.x}"
        now = _look(conn, self.x)
        if now is not None:  # a Fault, or a file that came meanwhile: ftpd's rename would delete it, so nothing is sent
            return self.unsettled(f"{self.x} could not be shown missing just before the way back; {back}")
        self.note("rename")  # written when it can be; putting the old file back does not wait for it
        moved = conn.rename_raw(self.old, self.x)
        if not isinstance(moved, Done):
            return self.unsettled(f"the way back did not finish; {back}")
        seen = _look(conn, self.x)
        if isinstance(seen, Fault) or not _is_file(seen) or _size(seen) != self.old_size:
            return self.unsettled(f"the way back could not be proven; {back}")
        return self.fail(Reason.FTP_ERROR, f"the old file is back at {self.x}; {self._remove_temp(conn)}")

    # --- the whole put -----------------------------------------------------------------------------------------------
    def run(self) -> ToolResult:
        result = self.steps()
        if self.env.record is not None and result.cls is not ResultClass.UNKNOWN:
            self.env.record("", "", "")  # settled; after an UNKNOWN it stays until the latch is written
        return result

    def steps(self) -> ToolResult:
        size = self.source.size
        if self.cap is not None and size > self.cap:
            return self.refuse(Reason.BAD_ARGUMENT, f"{size} bytes is over the limit of {self.cap} for a put over FTP")
        if (refusal := self.fenced()) is not None:
            return refusal
        # step 1
        if (end := self.step1_look()) is not None:
            return end
        # step 2
        if (end := self.step2_store()) is not None:
            return end
        # step 3
        if (end := self.step3_read_back()) is not None:
            return end
        # step 3b
        if (end := self.step3b_time()) is not None:
            return end
        # step 3c
        if self.existed and (end := self.step3c_recheck()) is not None:
            return end
        # step 4
        if self.existed and (end := self.step4_move_old()) is not None:
            return end
        # step 4b (a new file too: step 1's look may be 20 s old)
        if (end := self.step4b_gone()) is not None:
            return end
        # step 5
        if (end := self.step5_move_new()) is not None:
            return end
        # step 6
        if (end := self.step6_check()) is not None:
            return end
        # step 7
        if self.existed and (end := self.step7_delete_old()) is not None:
            return end
        return ok(self.say(f"{self.x}: {size} bytes written and read back (SHA-256 {self.source.digest})"),
                  **self._data(size=size, sha256=self.source.digest, replaced=self.existed))


def ftp_put(conn: FtpConn, env: PutEnv, path: str, data: bytes) -> ToolResult:
    """Put ``data`` at ``path`` (already normalised, already through the caller's checks of size) over ``conn``, in the steps of the
    module text. Never raises for an FTP fault. OK carries ``path``, ``size``, ``sha256``, ``replaced`` and ``route="ftp"``; REFUSED
    means nothing was sent; FAILED names the state (X untouched, the old file back, the new file in place, ...); UNKNOWN
    (``ftp_unsettled``) names X, Temp and Old. The caller closes ``conn``."""
    return _Put(conn, env, path, BytesSource(data)).run()
