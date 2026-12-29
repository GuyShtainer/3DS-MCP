"""The FTP runner (FTP-PLAN 3.4, 4.4 marks, 4.7): one FTP call, beside ``linkrun.LinkRunner``.

``FtpRunner.run`` makes the look at port 5000 (``FtpConn.open``), runs the tool's ``work`` on that same connection in a worker
thread, and always closes it. It answers ``FtpOutcome``: ``result`` is the tool's answer, or ``None`` when no ftpd was found and
the call was not forced (``route="ftp"``): the tool then goes on with the road ``auto`` had, and ``outcome.finish`` adds the
FBI note to its result when the look found a silent listener for the first time.

What the runner holds to:

* one road per call: a fault of the connection is that call's answer (``fault_result``), never tried on another road;
* the look only when ``FtpLook.may_look`` allows it (a "no" is remembered 10 s, a silent listener gets one look, no look while
  an FBI push is open) and only after ``ftp_standing`` said the link's answer allows it;
* reads keep 1 s: the connection's own limit is the gate's time left minus ``READ_RESERVE_S``; fewer than 3 s left after the
  look is REFUSED ``deadline`` with nothing sent;
* a change is REFUSED ``ftp_not_proven`` when ``ftp_standing`` says so (FTP-PLAN 3.1, 4.7) or the card tag it asks for does not
  match (FULL-FTP-PLAN 4.6), after the look and before any command
  that names a path; a read in the two not-proven rows, and with two or more consoles, carries the note of 4.7;
* the gate marks of 4.4 reach the work through ``FtpMarks``; the effect mark is cleared here once the thread has a verdict.

The client never touches the gate or the route table; a lost FTP connection says nothing about the link (no ``mark_lost``).
"""

from __future__ import annotations

import dataclasses
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.files import cardtag
from threeds_mcp.files.ftpconn import Fault, FtpConn, Result
from threeds_mcp.server import lastwrite
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, ToolResult, failed, refused
from threeds_mcp.server.routing import FtpLook, FtpStanding, RouteTable, ftp_standing

READ_RESERVE_S = 1.0  # a read keeps this much of the gate's time (the connection's limit is time left minus this)
LOOK_MIN_LEFT_S = 3.0  # fewer than this left after the look: REFUSED deadline, nothing sent
FBI_NOTE = ("something on port 5000 did not greet like ftpd. If FBI's Receive URLs screen is open, it now shows an error: "
            "press A there.")
OVER_FTP = "over FTP"
NO_LOGIN_NOTICE = ("ftpd has no password by default. While it is open, anyone on the same Wi-Fi can read, change and delete everything on "
                   "the SD card. Even with a password, everything is sent unencrypted. Open it only while you need it, and close it with START.")

_UNREACHABLE_KINDS = frozenset({"unreachable", "silent", "not_ftpd"})
_NOT_REACHED_KINDS = frozenset({"config", "deadline"})  # a fault before any connection: the look says nothing
_LOOK_KINDS = frozenset({"unreachable", "silent", "not_ftpd"})  # the kinds ``FtpLook.record`` remembers as "no ftpd"


def with_route(result: ToolResult, **data: Any) -> ToolResult:
    """``result`` with ``route="ftp"`` (and ``data``) in its data: ``refused()`` takes none, so every result kind goes this way."""
    return dataclasses.replace(result, data={**result.data, "route": "ftp", **data})


def fault_result(fault: Fault, what: str, **data: Any) -> ToolResult:
    """The one mapping from a client ``Fault`` to a result (FTP-PLAN 4.4). ``unreachable``, ``silent`` and ``not_ftpd`` are REFUSED
    ``ftp_unreachable``; ``login`` is REFUSED ``ftp_login``; ``lost`` and ``deadline`` are FAILED ``ftp_lost``; every other kind is
    FAILED ``ftp_error``. The text is ours (``Fault.text``) plus ftpd's number when it sent one, never ftpd's words. A change whose
    answer was lost (``Fault.effect_unknown``) is for the caller to settle (the finding out of 4.4) before it uses this."""
    text = f"{what} {OVER_FTP}: {fault.text}"
    if fault.code is not None:
        text += f" (ftpd answered {fault.code})"
    if fault.kind in _UNREACHABLE_KINDS:
        return with_route(refused(Reason.FTP_UNREACHABLE, text), **data)
    if fault.kind == "login":
        return with_route(refused(Reason.FTP_LOGIN, text), **data)
    if fault.kind in ("lost", "deadline"):
        return with_route(failed(Reason.FTP_LOST, text), **data)
    extra = {} if fault.code is None else {"code": fault.code}
    return with_route(failed(Reason.FTP_ERROR, text), **extra, **data)


class NoteUnwritten(Exception):
    """The note of the last write could not be kept: raised before the first change of a real name."""


class FtpMarks:
    """The gate marks of 4.4, handed to the work. Plain attribute writes on the session, so the worker thread may call them."""

    def __init__(self, session: GateSession) -> None:
        self._session = session
        self.effect_set = False
        self._folder, self._noted = lastwrite.here(), False  # read here, on the call's own side

    def state_sent(self) -> None:
        """Before the first command that may change the card: from here a stop is at least FAILED."""
        self._session.mark_state_sent()

    def effect(self, text: str) -> None:
        """Just before a command that changes a real name: from here the call can only end UNKNOWN until ``settled``."""
        if not self._noted:  # once: nothing else writes while this call holds the console
            try:
                lastwrite.note_unknown(self._folder, lastwrite.FILE_SLOT, "a write over FTP")
            except OSError as error:
                raise NoteUnwritten from error
            self._noted = True
        self._session.mark_effect_pending(text, reason=Reason.FTP_UNSETTLED)
        self.effect_set = True

    def settled(self) -> None:
        """The thread has a verdict for what the last ``effect`` covered (an UNKNOWN verdict is latched by the gate itself)."""
        self._session.clear_effect_pending()
        self.effect_set = False


@dataclass(frozen=True)
class FtpOutcome:
    """What ``FtpRunner.run`` found. ``result`` None: no ftpd, not forced: the tool takes its other road. ``note`` is words the
    final result of the call must carry (the FBI text when a silent listener was just found)."""

    result: ToolResult | None
    note: str = ""

    def finish(self, other: ToolResult) -> ToolResult:
        """``other`` (the answer of the road that was taken instead) with this outcome's note added to its text and data."""
        if not self.note:
            return other
        text = f"{other.text}. {self.note}" if other.text else self.note
        return dataclasses.replace(other, text=text, data={**other.data, "notice": self.note})


class FtpRunner:
    """One console's FTP road. ``look`` is its memory of port 5000; ``routes`` gives the link's last answer (read only);
    ``holds_key`` and ``consoles`` feed ``ftp_standing``; ``login`` is what ``FtpConn.open`` takes (``"config"`` reads the
    console's settings)."""

    def __init__(self, host: str, port: int, look: FtpLook, routes: RouteTable, *, holds_key: Callable[[], bool] = lambda: False,
                 consoles: Callable[[], int] = lambda: 1, login: tuple[str, str] | None | str = "config",
                 console_id: str | None = None, clock: Callable[[], float] = time.monotonic, tag_dir: Path | None = None,
                 other_tag_dirs: Callable[[], list[Path]] = list) -> None:
        self.host, self.port, self.look, self.routes = host, port, look, routes
        self._holds_key, self._consoles = holds_key, consoles
        self._login, self._console_id, self._clock = login, console_id, clock
        self._tag_dir, self._other_tag_dirs = tag_dir, other_tag_dirs
        self._notice_made = False  # the first reply of this server run carries NO_LOGIN_NOTICE
        routes.attach_ftp(look, NO_LOGIN_NOTICE)  # ``describe`` shows it once the look found ftpd (it never connects itself)

    def _standing(self) -> FtpStanding:
        return ftp_standing(self.routes.detection, holds_key=self._holds_key(), consoles=self._consoles(),
                            link_fresh=not self.routes.ftp_change_detect_due())

    def _proof(self, conn: FtpConn, standing: FtpStanding) -> str | None:
        """Why ``conn`` may not change anything, or None."""
        if not standing.changes:
            return standing.why
        if not standing.needs_tag:
            return None
        if self._tag_dir is None:
            return "two or more consoles are configured and no card tag is kept here"
        why = cardtag.check(conn, self._tag_dir, self._other_tag_dirs())
        return None if why is None else f"two or more consoles are configured and {why}"

    def prove(self, conn: FtpConn) -> str | None:
        """The proof of 4.6 for a background job, on each of its connections. Blocking: the job thread calls it; it asks the link
        again when its "link" answer is old, and always with two or more consoles."""
        if self._consoles() >= 2 or self.routes.ftp_change_detect_due():
            self.routes.refresh()
        return self._proof(conn, self._standing())

    async def run(self, session: GateSession, what: str, work: Callable[[FtpConn, FtpMarks], ToolResult], *, forced: bool = False,
                  change: bool = False) -> FtpOutcome:
        """Look at port 5000 and run ``work(conn, marks)`` on the connection in a worker thread (closed at the end, whatever
        happens). ``forced``: the caller named ``route="ftp"``, so a missing ftpd is its answer (REFUSED ``ftp_unreachable``) and not
        a fall back. ``change``: the work changes the card; it needs ``ftp_standing(...).changes``. The result always names its road."""
        if change and (forced or self._consoles() >= 2):
            await self.routes.redetect_for_ftp_change()  # a "link" answer older than 30 s is asked again (FTPFIX m6)
        standing = self._standing()
        if not standing.look:
            return FtpOutcome(with_route(refused(Reason.FTP_UNREACHABLE, f"{what} {OVER_FTP}: {standing.why}")) if forced else None)
        if not self.look.may_look(forced):
            if forced and self.look.pushing():
                text = f"{what} {OVER_FTP}: this server has an FBI install push open to the console, and a look at port 5000 would break it"
                return FtpOutcome(with_route(refused(Reason.FTP_UNREACHABLE, text)))
            return FtpOutcome(None)
        left = session.time_left_s()  # read here: the worker thread cannot ask the gate
        if left < LOOK_MIN_LEFT_S:
            return FtpOutcome(with_route(refused(Reason.DEADLINE, f"{what} {OVER_FTP}: too little time is left for it")))
        marks = FtpMarks(session)
        total_s = left - READ_RESERVE_S

        was_silent = self.look.silent  # the FBI note is for the look that FIRST finds a silent listener

        def job() -> tuple[ToolResult | None, Fault | None]:
            opened = FtpConn.open(self.host, self.port, total_s=total_s, login=self._login, console_id=self._console_id, clock=self._clock)
            if isinstance(opened, Fault):
                if opened.kind not in _NOT_REACHED_KINDS:  # nothing was connected for these: ftpd was neither found nor missed (FTPFIX m7)
                    self.look.record(opened.kind if opened.kind in _LOOK_KINDS else "found")  # a login or a lost answer: ftpd is there
                return None, opened
            self.look.record("found")
            conn = opened.value
            try:
                if conn.remaining() + READ_RESERVE_S < LOOK_MIN_LEFT_S:
                    return with_route(refused(Reason.DEADLINE, f"{what} {OVER_FTP}: too little time is left after the look")), None
                if change and (why := self._proof(conn, standing)) is not None:
                    return with_route(refused(Reason.FTP_NOT_PROVEN, f"{what} {OVER_FTP}: {why}")), None
                try:
                    return work(conn, marks), None
                except NoteUnwritten:  # raised before the first change of a real name: nothing was renamed or deleted
                    return with_route(failed(Reason.STATE_DIR_UNUSABLE, f"{what} {OVER_FTP}: the note of the last write could not be kept on this Mac, "
                                             "so no file was renamed or deleted")), None
            finally:
                conn.close()

        result, fault = await anyio.to_thread.run_sync(job)  # an exception here leaves a set mark in place: the gate ends it UNKNOWN
        if marks.effect_set:
            marks.settled()  # the thread returned a verdict
        if fault is not None:
            if fault.kind in _LOOK_KINDS and not forced:
                return FtpOutcome(None, FBI_NOTE if fault.kind == "silent" and not was_silent else "")
            shown = fault_result(fault, what)
            if fault.kind == "silent":  # a forced look says it every time: the person may have FBI's screen open again
                shown = dataclasses.replace(shown, text=f"{shown.text}. {FBI_NOTE}", data={**shown.data, "notice": FBI_NOTE})
            return FtpOutcome(shown if fault.kind in _LOOK_KINDS or fault.kind in ("config", "deadline") else self._first_notice(shown))
        assert result is not None
        return FtpOutcome(self._first_notice(self._shown(result, standing.read_note if not change else "")))

    def open_job(self) -> Result[FtpConn]:
        """The connection of a background copy: no total limit, only silence is a fault. Blocking; no look is recorded."""
        return FtpConn.open(self.host, self.port, total_s=None, login=self._login, console_id=self._console_id, clock=self._clock)

    def reopen(self, total_s: float) -> Result[FtpConn]:
        """One more connection to the same ftpd with its own deadline of ``total_s`` seconds, for a put's finding out (FTP-PLAN 4.4).
        Blocking: the work thread calls it; it neither looks at the route table nor records anything in ``FtpLook``."""
        return FtpConn.open(self.host, self.port, total_s=total_s, login=self._login, console_id=self._console_id, clock=self._clock)

    def _first_notice(self, result: ToolResult) -> ToolResult:
        """``result`` with ``NO_LOGIN_NOTICE`` (FTP-PLAN 4.5) when it is the first reply of this server run that ftpd itself was
        reached for, a failed one too; every later reply is returned as it is."""
        if self._notice_made:
            return result
        self._notice_made = True
        text = f"{result.text}. {NO_LOGIN_NOTICE}" if result.text else NO_LOGIN_NOTICE
        return dataclasses.replace(result, text=text, data={**result.data, "ftp_notice": NO_LOGIN_NOTICE})

    @staticmethod
    def _shown(result: ToolResult, read_note: str) -> ToolResult:
        """``result`` naming its road: ``route="ftp"`` in the data, "over FTP" in the text, and the 4.7 note on a read."""
        text = result.text if OVER_FTP in result.text else (f"{result.text} ({OVER_FTP})" if result.text else OVER_FTP)
        data = {**result.data, "route": "ftp"}
        if read_note:
            text = f"{text}. {read_note}"
            data["notice"] = read_note
        return dataclasses.replace(result, text=text, data=data)
