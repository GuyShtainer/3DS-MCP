"""L5, a console away on a release (MULTI-CONSOLE 2.5, B3, R2-S3): ``<state>/consoles/<id>/release-pending.json``.

Before ``NET_RELEASE`` is sent (alone or in a group) the slot writes this record with fsync and rename: the group id if any, the
minutes, the wall time sent, the due time and a state, ``sending``. If the write fails nothing is sent. An OK reply moves it to
``agreed``; an explicit REFUSED or FAILED answer deletes it at once (the link stayed up, nothing is away); a lost reply leaves it
``sending``.

``ReleaseWatch`` is the one reader. A STATUS deletes the record only when it is authenticated (this console's key) and arrives after
``sent + minutes x 60 - 5 s``, or, while the record is still ``sending``, carries ``release_ms_left`` and it is 0 (no release in
force). At server start and at the due time the watch tries one bounded authenticated STATUS; only a failure to settle makes an
UNKNOWN, latched ("did not return after the release"). A record not yet due makes console calls REFUSED ``released``. Times are wall
clock (they survive a reboot); a wall clock that reads earlier than ``sent`` counts as past due, and then only a carried
``release_ms_left`` of 0 deletes (the clock cannot say), so it fails closed.
"""

from __future__ import annotations

import contextlib
import json
import os
import threading
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.server.results import Reason, ToolResult, refused, unknown

RELEASE_FILE = "release-pending.json"
SENDING = "sending"
AGREED = "agreed"
STATES = (SENDING, AGREED)
EARLY_S = 5.0  # a STATUS counts as "after the minutes" this long before them (the console's own timer)
RECONNECT_BOUND_S = 60.0  # the reconnect bound of ``client.py`` ``net_release``: the minutes plus this
_SEQ = 0


@dataclass(frozen=True)
class ReleaseRecord:
    """The record's content, exactly these keys."""

    minutes: int
    sent: float
    due: float
    state: str
    gid: str | None = None


class ReleaseUnreadable(Exception):
    """The record exists and cannot be trusted: the console counts as away and the watch judges it at once."""


@dataclass(frozen=True)
class StatusProbe:
    """What one bounded STATUS found. ``authenticated`` is True only for an answer on this console's key; ``release_ms_left`` is the
    STATUS byte 90 when the console carries it (None when it does not); ``wall`` is the Mac wall time the answer arrived."""

    authenticated: bool
    release_ms_left: int | None
    wall: float
    error: str = ""


def path_of(directory: Path) -> Path:
    return directory / RELEASE_FILE


def make_record(minutes: int, sent: float, gid: str | None = None) -> ReleaseRecord:
    return ReleaseRecord(minutes, sent, sent + minutes * 60.0 + RECONNECT_BOUND_S, SENDING, gid)


def write_record(directory: Path, record: ReleaseRecord) -> None:
    """Write atomically (a temp name unique to the writer, fsync, rename). Raises ``OSError``: the caller then sends nothing."""
    global _SEQ  # noqa: PLW0603 - a counter so two writes of one thread never share a name
    _SEQ += 1
    directory.mkdir(parents=True, exist_ok=True)
    target = path_of(directory)
    temp = directory / f"{RELEASE_FILE}.{os.getpid()}.{threading.get_ident()}.{_SEQ}.tmp"
    body = {"minutes": record.minutes, "sent": record.sent, "due": record.due, "state": record.state, "gid": record.gid}
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(body))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, target)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def read_record(directory: Path) -> ReleaseRecord | None:
    """The record, or None when absent. ``ReleaseUnreadable`` for one that cannot be trusted (a symlink, bad JSON, a wrong key)."""
    target = path_of(directory)
    try:
        if target.is_symlink():
            raise ReleaseUnreadable("a symlink")
        data = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError) as exc:
        raise ReleaseUnreadable(type(exc).__name__) from exc
    if not isinstance(data, dict):
        raise ReleaseUnreadable("not an object")
    try:
        minutes, sent, due, state, gid = data["minutes"], data["sent"], data["due"], data["state"], data.get("gid")
        if (isinstance(minutes, bool) or not isinstance(minutes, int) or isinstance(sent, bool) or not isinstance(sent, (int, float))
                or isinstance(due, bool) or not isinstance(due, (int, float)) or state not in STATES or not (gid is None or isinstance(gid, str))):
            raise ReleaseUnreadable("wrong field")
    except KeyError as exc:
        raise ReleaseUnreadable("missing field") from exc
    return ReleaseRecord(minutes, float(sent), float(due), state, gid)


def delete_record(directory: Path) -> None:
    path_of(directory).unlink(missing_ok=True)


def status_settles(record: ReleaseRecord, probe: StatusProbe) -> bool:
    """True when ``probe`` proves the console is back (or that no release is in force): the record may be deleted."""
    if not probe.authenticated:
        return False
    if probe.wall < record.sent:  # a clock that runs backwards past ``sent``: the time says nothing, only the console's own counter
        return probe.release_ms_left == 0
    if probe.wall >= record.sent + record.minutes * 60.0 - EARLY_S:
        return True
    return record.state == SENDING and probe.release_ms_left == 0


def sent_ok(record: ReleaseRecord, now: float) -> bool:
    """True when the wall clock reads at or after the time the release was sent (a clock that ran backwards cannot say)."""
    return now >= record.sent


def past_due(record: ReleaseRecord, now: float) -> bool:
    """True from the due time on, and for a clock that reads earlier than ``sent`` (it fails closed)."""
    return now >= record.due or now < record.sent


ProbeFn = Callable[[float], Awaitable[StatusProbe]]


class ReleaseWatch:
    """One console's L5 reader and writer. ``probe(budget_s)`` makes one bounded authenticated STATUS (the link's connect budget);
    ``latch(text)`` latches the console (the gate's ``latch_from_task``, shielded). ``wall`` is the Mac wall clock (a test sets it)."""

    PROBE_BUDGET_S = 15.0

    def __init__(self, console_id: str, directory: Callable[[], Path], probe: ProbeFn | None,
                 latch: Callable[[str], Awaitable[None]] | None = None, *, wall: Callable[[], float] = time.time) -> None:
        self.console_id = console_id
        self._directory = directory
        self._probe = probe
        self._latch = latch
        self._wall = wall
        self.last_words: str | None = None

    # ---- writing -------------------------------------------------------------------------
    def before_send(self, minutes: int, gid: str | None = None) -> None:
        """Write the ``sending`` record before ``NET_RELEASE`` goes out. Raises ``OSError`` (nothing is sent then)."""
        write_record(self._directory(), make_record(minutes, self._wall(), gid))

    def after_reply(self, kind: str) -> None:
        """Settle the record by the call's end: ``ok`` moves it to ``agreed``, ``refused`` and ``failed`` delete it (the link stayed
        up), anything else (a lost reply, UNKNOWN) leaves it ``sending`` for the next STATUS to judge."""
        directory = self._directory()
        if kind in ("refused", "failed"):
            delete_record(directory)
        elif kind == "ok":
            try:
                record = read_record(directory)
            except ReleaseUnreadable:
                return
            if record is not None:
                write_record(directory, ReleaseRecord(record.minutes, record.sent, record.due, AGREED, record.gid))

    # ---- reading -------------------------------------------------------------------------
    def record(self) -> ReleaseRecord | None:
        """The record now; None when absent. An unreadable one raises ``ReleaseUnreadable``."""
        return read_record(self._directory())

    def away(self) -> bool:
        """True while a record stands (the lock is pinned, ``n3ds_status`` shows "away"). Unreadable counts as away."""
        try:
            return self.record() is not None
        except ReleaseUnreadable:
            return True

    def late(self) -> bool:
        """True when a record stands that is past due (or cannot be read): the console is overdue, whatever it answers."""
        try:
            record = self.record()
        except ReleaseUnreadable:
            return True
        return record is not None and past_due(record, self._wall())

    def away_until(self) -> float | None:
        """The wall time the console is due back, or None when no readable record stands."""
        try:
            record = self.record()
        except ReleaseUnreadable:
            return None
        return None if record is None else record.due

    # ---- judging -------------------------------------------------------------------------
    async def judge(self, latch: Callable[[str], Awaitable[None]] | None = None) -> ToolResult | None:
        """Judge the record now. None: no record, or it was deleted (the console is back). REFUSED ``released`` while the record is not
        yet due and the STATUS does not settle it. UNKNOWN, latched through ``latch``, when it is past due (or unreadable) and the bounded
        STATUS did not settle it (``latch`` overrides the constructor's, for the start-up judge); the record is deleted only after the latch is down, so a crash between the two keeps it."""
        directory = self._directory()
        try:
            record = read_record(directory)
        except ReleaseUnreadable as exc:
            return await self._unknown(latch, f"{RELEASE_FILE} unreadable ({exc}): the console may still be away")
        if record is None:
            return None
        now = self._wall()
        late = past_due(record, now)
        early = record.state == AGREED and sent_ok(record, now) and now < record.sent + record.minutes * 60.0 - EARLY_S
        if early:  # the console agreed and its minutes are not up: it is away, no frame is wasted on it
            self.last_words = f"{self.console_id} is away on a release until {_clock(record.due)}"
            return refused(Reason.RELEASED, self.last_words)
        probe = await self._try_probe() if self._probe is not None else StatusProbe(False, None, now, "no link to try")
        if status_settles(record, probe):
            delete_record(directory)
            return None
        if not late:
            self.last_words = f"{self.console_id} is away on a release until {_clock(record.due)}"
            return refused(Reason.RELEASED, self.last_words)
        return await self._unknown(latch, f"{self.console_id} did not return after the release (due {_clock(record.due)})"
                                   + (f": {probe.error}" if probe.error else ""))

    async def _try_probe(self) -> StatusProbe:
        try:
            return await self._probe(self.PROBE_BUDGET_S)  # type: ignore[misc]
        except Exception as exc:  # noqa: BLE001 - a probe that raises is a STATUS that failed
            return StatusProbe(False, None, self._wall(), type(exc).__name__)

    async def _unknown(self, latch: Callable[[str], Awaitable[None]] | None, text: str) -> ToolResult:
        """UNKNOWN. With a ``latch`` callable (start-up) the latch goes down first and the record ends after it; without one the
        caller (the gate, inside a call) latches and then calls ``end_record``."""
        latch = latch or self._latch
        if latch is not None:
            await latch(text)
            self.end_record()
        return unknown(Reason.LINK_UNSETTLED, text, latch=text)

    def end_record(self) -> None:
        """The latch is down: the record has done its job."""
        with contextlib.suppress(OSError):
            delete_record(self._directory())

    async def gate_check(self) -> ToolResult | None:
        """For a console tool (not stop, neutral): None to go on, else the result it gets."""
        if not self.away():
            return None
        return await self.judge()


def _clock(wall: float) -> str:
    return time.strftime("%H:%M:%S", time.localtime(wall))


def build_release_watch(routes: object, console_id: str, directory: Callable[[], Path], *, target: Callable[[], object] | None = None,
                        factory: Callable[[object], object] | None = None, wall: Callable[[], float] = time.time,
                        latch: Callable[[str], Awaitable[None]] | None = None) -> ReleaseWatch:
    """The real server's watch: the probe opens this console's link (its key), asks STATUS once (read only, control role) and reads the
    release counter; a pass also tells the route table the console is back."""
    import anyio.to_thread  # noqa: PLC0415

    from threeds_mcp.link import client as link  # noqa: PLC0415
    from threeds_mcp.link import frames  # noqa: PLC0415
    from threeds_mcp.server.linkrun import default_link_factory  # noqa: PLC0415

    make = factory or default_link_factory
    where = target or link.default_link_target

    async def probe(budget_s: float) -> StatusProbe:
        try:
            tgt = where()
        except Exception as exc:  # noqa: BLE001 - an unreadable config: nothing to try
            return StatusProbe(False, None, wall(), type(exc).__name__)
        if tgt is None:
            return StatusProbe(False, None, wall(), "no link key is stored")

        def run() -> StatusProbe:
            with make(tgt) as lk:  # type: ignore[attr-defined]
                settled = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
                routes.note_status(lk.last_status)  # type: ignore[attr-defined]
                if settled.kind is not link.ResultKind.OK:
                    return StatusProbe(False, None, wall(), str(settled.code or settled.kind))
                return StatusProbe(True, getattr(settled.value, "release_ms_left", None), wall())

        return await anyio.to_thread.run_sync(run)

    return ReleaseWatch(console_id, directory, probe, latch, wall=wall)
