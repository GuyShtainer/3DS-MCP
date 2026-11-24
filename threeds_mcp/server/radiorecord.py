"""The "off until" record of a Wi-Fi off the Mac asked for (WIRELESS-OFF.md 26.4, review 2 B2).

``<state dir>/radio-off.json`` says: the console's Wi-Fi was turned off by MCP and should come back by ``until`` (Mac wall-clock
seconds). Every session and a restarted server read it. It holds the times, the op id, the boot count and the two STATUS bytes
read before the call, and nothing else: no address, no name of the console.

``RadioGate`` is the one place that uses it: before a console tool runs (and in ``n3ds_status``), one connect-only try (a TCP
connect and nothing sent, so AUTH is never reached and the try is safe to abandon) says whether the console is back. It fails and the
tool is refused with the time. It passes: ``n3ds_status`` stops there and keeps the record; the gate (under the machine lock) settles
the off by its op id, then ends the record (WO-3 fix pass, review B1). Within 10 s of the record nobody tries (the console still drains).
"""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.link import client as link
from threeds_mcp.server.results import Reason, ToolResult, refused

LOG = logging.getLogger(__name__)
RECORD_FILE = "radio-off.json"
BAD_SUFFIX = ".bad"
LONGEST_OFF_S = 1_209_600 + 120 + 60  # the plan's longest off, its return window, and a margin: no record lasts longer (N5)
SETTLE_S = 20.0  # the settle's longest time; the gate passes the call's time left when that is less


@dataclass(frozen=True)
class Record:
    """The record's content, exactly these keys."""

    until: float
    asked_s: int
    written: float
    op_id: str  # hex
    boot: int
    pre: tuple[int | None, int | None]  # STATUS bytes 130 and 131 before the call


def _path(directory: Path) -> Path:
    return directory / RECORD_FILE


def write_record(directory: Path, record: Record) -> None:
    """Write the record atomically (a temp file and a rename, as ``latchfiles.write_pending`` does)."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = _path(directory)
    temp = directory / (RECORD_FILE + ".tmp")
    body = {"until": record.until, "asked_s": record.asked_s, "written": record.written, "op_id": record.op_id,
            "boot": record.boot, "pre": list(record.pre)}
    temp.write_text(json.dumps(body), encoding="utf-8")
    os.replace(temp, target)


def off_in_force(directory: Path, wall: Callable[[], float] = time.time) -> bool:
    """True while an off-until record is in force (R1.8). A record that cannot be read counts as in force: it may be an off nobody
    knows the end of. Reads only; ``RadioGate`` is the one that deletes a record past its end."""
    try:
        record = read_record(directory)
    except RecordUnreadable:
        return True
    return record is not None and wall() < min(record.until, record.written + LONGEST_OFF_S)


class RecordUnreadable(Exception):
    """The record exists and cannot be trusted: it was renamed to ``radio-off.json.bad`` and the gate fails closed (N4)."""

    def __init__(self, bad: Path, why: str) -> None:
        super().__init__(why)
        self.bad = bad


def bad_path(directory: Path) -> Path:
    return directory / (RECORD_FILE + BAD_SUFFIX)


def read_record(directory: Path) -> Record | None:
    """The record, or None when there is none. A record that cannot be read, or that lasts longer than any off can (N5), is renamed to
    ``radio-off.json.bad`` and ``RecordUnreadable`` is raised: it may be an off nobody knows the end of, so it is never forgotten."""
    try:
        raw = json.loads(_path(directory).read_text(encoding="utf-8"))
        pre = raw["pre"]
        record = Record(float(raw["until"]), int(raw["asked_s"]), float(raw["written"]), str(raw["op_id"]), int(raw["boot"]),
                        (None if pre[0] is None else int(pre[0]), None if pre[1] is None else int(pre[1])))
        if not 0 <= record.until - record.written <= LONGEST_OFF_S:
            raise ValueError("the record lasts longer than any off can")
        if len(record.op_id) != 32 or not all(c in "0123456789abcdefABCDEF" for c in record.op_id):
            raise ValueError("the op id is not 32 hex digits")
        if not 0 <= record.boot <= 0xFFFFFFFF or any(b is not None and not 0 <= b <= 0xFF for b in record.pre):
            raise ValueError("the boot count or a STATUS byte is out of range")
        return record
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError, IndexError) as exc:
        LOG.warning("the radio-off record cannot be read; it is set aside as %s", bad_path(directory).name)
        bad = bad_path(directory)
        try:
            os.replace(_path(directory), bad)
        except OSError as rename_exc:
            LOG.warning("the radio-off record could not be set aside: %s", rename_exc)
        raise RecordUnreadable(bad, str(exc)) from exc


def delete_record(directory: Path) -> None:
    """Remove the record (safe when it is not there)."""
    try:
        _path(directory).unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        LOG.warning("the radio-off record could not be removed: %s", exc)


def connect_only(host: str, port: int, timeout_s: float = link.CONNECT_TIMEOUT_S) -> bool:
    """One TCP connect, then close. Nothing is sent."""
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            return True
    except OSError:
        return False


def local_time_text(epoch: float, now: float | None = None) -> str:
    """The clock time ``epoch`` falls on, as the person at the Mac reads it ("14:05"); with the weekday and date ("Thu 26 Nov 14:05")
    when it is not today (an off lasts up to 14 days)."""
    when = time.localtime(epoch)
    today = time.localtime(time.time() if now is None else now)
    if (when.tm_year, when.tm_yday) == (today.tm_year, today.tm_yday):
        return time.strftime("%H:%M", when)
    return time.strftime("%a %d %b %H:%M", when)


def off_words(until: float) -> str:
    return (f"the console's Wi-Fi was turned off by MCP until about {local_time_text(until)}; it comes back by itself, or as soon as "
            "someone at the console turns Wi-Fi on")


def unreadable_words(bad: Path) -> str:
    return (f"the off-until record is unreadable (set aside as {bad}); the console may be off the air. Delete that file after checking "
            "the console")


@dataclass(frozen=True)
class Settle:
    """How a ``wait=false`` off was settled by its op id: ``cls`` OK, FAILED or UNKNOWN, or ``no_connect`` (nothing was asked)."""

    cls: str
    code: str
    text: str
    data: dict[str, Any]
    status: Any = None  # the STATUS read, for ``radio_last``


class RadioGate:
    """The record's reader for the gate and ``n3ds_status``. ``target`` returns the ``LinkTarget`` (or None); ``on_back`` runs when a
    settled record ends (the route table detects again); ``wall`` is the Mac wall clock (a test sets it). ``settle`` asks the console how
    the off of a record ended (frames: it runs only from ``check``, which the gate calls under the machine lock). After ``check`` the gate
    reads ``settled`` (for a transcript line) and ``latch_text`` (set for an UNKNOWN settle: the gate latches with it)."""

    def __init__(self, directory: Callable[[], Path], target: Callable[[], Any], on_back: Callable[[str], None],
                 *, wall: Callable[[], float] = time.time, connect: Callable[[str, int], bool] = connect_only,
                 settle: Callable[[Record, Any, float], Settle | None] | None = None,
                 note_status: Callable[[Any], None] | None = None) -> None:
        self._directory = directory
        self._target = target
        self._on_back = on_back
        self._wall = wall
        self._connect = connect
        self._settle = settle
        self._note_status = note_status
        self.settled: Settle | None = None
        self.latch_text: str | None = None
        self.last_words: str | None = None  # the words of the last OK or FAILED settle, shown once by ``n3ds_status``

    def _live(self) -> tuple[Record, Any] | None:
        """The record while it is in force and a target exists; a record past its end is deleted. ``RecordUnreadable`` for a bad one.
        The end is ``until``, and never later than ``written + LONGEST_OFF_S`` (a clock that jumped back keeps it that long, no longer)."""
        directory = self._directory()
        if bad_path(directory).exists():
            raise RecordUnreadable(bad_path(directory), "set aside earlier")
        record = read_record(directory)
        if record is None:
            return None
        if self._wall() >= min(record.until, record.written + LONGEST_OFF_S):
            delete_record(directory)
            return None
        target = self._target()
        return None if target is None else (record, target)

    async def _back(self, target: Any) -> bool:
        return await anyio.to_thread.run_sync(self._connect, target.host, target.port)

    def _too_soon(self, record: Record) -> bool:
        """The console still drains its sessions for a while after its OK: a connect that passes then is not a return (S1)."""
        return record.written <= self._wall() < record.written + link.RADIO_FIRST_TRY_S  # a clock set back means try at once (N-1)

    def end_record(self) -> None:
        """End the record of an UNKNOWN settle: the gate calls it after the latch is down (a crash between the two keeps the record, N-2)."""
        delete_record(self._directory())

    async def check(self, budget_s: float = SETTLE_S) -> ToolResult | None:
        """For a console tool, before it runs, under the machine lock: None to go on, or the REFUSED result. A pass settles the off by its
        op id, ends the record and detects again; an UNKNOWN settle sets ``latch_text`` and refuses ``latch_set`` with its words."""
        self.settled = None
        self.latch_text = None
        try:
            live = self._live()
        except RecordUnreadable as exc:
            return refused(Reason.LINK_UNREACHABLE, f"radio_off: {unreadable_words(exc.bad)}")
        if live is None:
            return None
        record, target = live
        if self._too_soon(record) or not await self._back(target):
            return refused(Reason.LINK_UNREACHABLE, f"radio_off: {off_words(record.until)}")
        settle = None
        if self._settle is not None:
            try:
                settle = await anyio.to_thread.run_sync(self._settle, record, target, max(min(budget_s, SETTLE_S), 0.0))
            except Exception as exc:  # noqa: BLE001 - the gate has four result kinds: an error in the settle is UNKNOWN, latched (S-B)
                LOG.exception("the radio-off settle raised")
                settle = Settle("UNKNOWN", "settle_failed", f"the off's outcome could not be settled ({type(exc).__name__})", {})
        if settle is not None and settle.cls == "no_connect":  # the console answered the connect and not the settle: the off stays known
            return refused(Reason.LINK_UNREACHABLE, f"radio_off: {off_words(record.until)}")
        if settle is None or settle.cls != "UNKNOWN":  # an UNKNOWN settle's record ends in ``end_record``, after the gate latched (N-2)
            delete_record(self._directory())
        self._on_back("the console answered again before the end of its Wi-Fi off")
        if settle is None:
            return None
        self.settled = settle
        if self._note_status is not None and settle.status is not None:
            self._note_status(settle.status)
        if settle.cls == "UNKNOWN":
            self.latch_text = f"the Wi-Fi off of an earlier call could not be settled: {settle.text}"
            return refused(Reason.LATCH_SET, f"radio_off: {settle.text}")
        self.last_words = f"the earlier Wi-Fi off ended {settle.cls}: {settle.text}" if settle.text else f"the earlier Wi-Fi off ended {settle.cls}"
        return None

    async def status_section(self) -> dict[str, Any]:
        """For ``n3ds_status``: no frame is sent, only the connect-only try. ``{}`` with no record in force; the try fails (or it is within
        10 s of the record): the "unreachable" words and the time; the try passes: the record is kept and the next console tool settles it."""
        out: dict[str, Any] = {}
        if self.last_words:
            out["last_off"] = self.last_words
            self.last_words = None
        try:
            live = self._live()
        except RecordUnreadable as exc:
            return {**out, "wifi_off_by_mcp": unreadable_words(exc.bad), "unreachable": True}
        if live is None:
            return out
        record, target = live
        if self._too_soon(record) or not await self._back(target):
            return {**out, "wifi_off_by_mcp": f"Wi-Fi off by MCP until about {local_time_text(record.until)}", "unreachable": True,
                    "until": local_time_text(record.until)}
        return {**out, "wifi_off_by_mcp": "the console answers again; before about " + local_time_text(record.until) + " the next console tool settles the off (n3ds_preflight does); after that, radio_last here shows how it ended",
                "unreachable": False}


def settle_record(record: Record, target: Any, factory: Callable[[Any], Any], budget_s: float = SETTLE_S) -> Settle:
    """Ask the console how the off of ``record`` ended (a ``wait=false`` off: nobody waited for it) and class it as the tool would.
    Blocking: run it in a worker thread, under the machine lock."""
    from threeds_mcp.server import radioreport  # noqa: PLC0415

    asked = radioreport.Asked(record.asked_s, bytes.fromhex(record.op_id), record.boot, record.pre[0], record.pre[1], None)
    with factory(target) as lk:
        got = lk.radio_ask(asked.op_id, record.boot, budget_s)
    if got.kind is not link.ResultKind.OK or not isinstance(got.value, link.RadioFacts):
        if got.code == "no_connect":
            return Settle("no_connect", got.code, got.message or got.code, {})
        return Settle("UNKNOWN", "no_return", "the off's outcome could not be read: " + (got.message or got.code), {})
    verdict = radioreport.classify(asked, got.value)
    return Settle(verdict.cls, verdict.code, verdict.text, dict(verdict.data), got.value.status)


def build_radio_gate(routes: Any, directory: Callable[[], Path], *, target: Callable[[], Any] | None = None,
                     factory: Callable[[Any], Any] | None = None, wall: Callable[[], float] = time.time) -> RadioGate:
    """The gate's reader for the real server: the link target of the config folder, the route table's ``mark_lost`` on a pass."""
    from threeds_mcp.server.linkrun import default_link_factory  # noqa: PLC0415

    make = factory or default_link_factory
    where = target or link.default_link_target

    def safe_target() -> Any:
        try:
            return where()
        except Exception:  # noqa: BLE001 - an unreadable config means no record can be tried
            return None

    return RadioGate(directory, safe_target, routes.mark_lost, wall=wall, settle=lambda record, tgt, budget: settle_record(record, tgt, make, budget),
                     note_status=routes.note_status)
