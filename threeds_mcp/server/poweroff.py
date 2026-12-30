"""A console switched off on purpose: its record, the gate's check of it, and the question "is it off?" (POWER-OFF-PLAN 3, 5, 6).

Off, asleep and out of Wi-Fi look the same from the Mac, so only a person says a console is off. ``power-off.json`` in the console's
state folder keeps what was sent; it has no time limit. The tool, the gate's check and a person's clear of its latch remove it. The
link and the guard are imported where they are used (the keeper imports this module to read the record).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

from threeds_mcp.server.latchfiles import POWER_FILE
from threeds_mcp.server.results import Reason, ToolResult, refused, unknown
from threeds_mcp.unattended import positions as pos

SENDING, SENT, SEEN = "sending", "sent", "seen"  # may be off; sent, off not proven; a person saw it off
_STATES = (SENDING, SENT, SEEN)
_MAX_BYTES = 4096
SAME_BOOT_S = 60.0  # the same boot count this long after the send: it never went off
SENDING_MAX_S = 600.0  # no call lasts this long: an older ``sending`` record was abandoned, whoever has its pid now
ASK_OFF_S = 120.0  # how long the second question waits
ASK_POLL_S = 1.0  # how often the keeper's card is looked at
PROBE_BUDGET_S = 15.0

Probe = Callable[[float], Awaitable[object]]  # one signed STATUS: the Status, or None when the console did not give one


class PowerUnreadable(Exception):
    """``power-off.json`` exists and cannot be understood."""


@dataclass(frozen=True)
class PowerRecord:
    op_id: str
    boot_count: int
    wall: float
    pid: int
    state: str
    version: int = 1


def write_record(directory: Path, record: PowerRecord) -> None:
    """Temp file, fsync, rename. Raises ``OSError`` when it is not on disk."""
    directory.mkdir(parents=True, exist_ok=True)
    temp = directory / f".{POWER_FILE}.{os.getpid()}.{time.monotonic_ns()}"
    try:
        with os.fdopen(os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as handle:
            json.dump(asdict(record), handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, directory / POWER_FILE)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def read_record(directory: Path) -> PowerRecord | None:
    """The record, or None when there is none. Raises ``PowerUnreadable`` for a link, a damaged file or a wrong field."""
    path = directory / POWER_FILE
    try:
        if path.is_symlink():
            raise PowerUnreadable("a link")
        with open(path, "rb") as handle:
            raw = handle.read(_MAX_BYTES + 1)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise PowerUnreadable(type(exc).__name__) from exc
    try:
        data = json.loads(raw) if len(raw) <= _MAX_BYTES else None
        record = PowerRecord(**data)
    except (ValueError, TypeError, RecursionError) as exc:
        raise PowerUnreadable("not a record") from exc
    sound = (record.version == 1 and isinstance(record.op_id, str) and type(record.boot_count) is int and type(record.pid) is int
             and isinstance(record.wall, (int, float)) and 0 <= record.wall < 1e11 and record.state in _STATES)  # fmt: skip
    if not sound:
        raise PowerUnreadable("a wrong field")
    return record


def delete_record(directory: Path) -> None:
    (directory / POWER_FILE).unlink(missing_ok=True)


def on_purpose(directory: Path, now: float, sending_for_s: float) -> bool:
    """For the keeper: a readable record in ``sent`` or ``seen``, or in ``sending`` for less than ``sending_for_s``. A damaged one is
    not on purpose."""
    try:
        record = read_record(directory)
    except PowerUnreadable:
        return False
    return record is not None and (record.state != SENDING or 0 <= now - record.wall < sending_for_s)


def hhmm(wall: float) -> str:
    return time.strftime("%H:%M", time.localtime(wall))


def sent_line(console_id: str, wall: float) -> str:
    """The latch's words and the guard app's card line."""
    return f"power off sent to {console_id} at {hhmm(wall)}; nobody confirmed it is off"


def cannot(status: Any) -> ToolResult | None:
    """Why this STATUS refuses a power off, or None (POWER-OFF-PLAN 4). One table for before the question and before the send."""
    if status.running_title not in (None, 0):
        return refused(Reason.APP_RUNNING, "an app is open; save and close it first")
    if status.job != 0:
        return refused(Reason.BUSY, "a file or install job is running on the console")
    if status.stream:
        return refused(Reason.STREAM_RUNNING, "a stream runs; n3ds_stream_stop first")
    if status.trial_state not in (None, 0):
        return refused(Reason.BUSY, "a module update is on trial or owed a rollback; let it settle first")
    return None


def question(console_id: str) -> str:
    return (f"SECOND QUESTION: is console {console_id} off now? Off = both screens black and the blue power light out. "
            "Yes = I see it is off. No = it is still on, or I cannot tell.")


# ------------------------------------------------------------------------------------------------ the second question
async def ask_off(session: Any, console_id: str, op_id: str) -> str:
    """``yes``, ``no`` (a real no) or ``none`` (no answer, or the question could not be put). In a window the guard asks; under the
    keeper, whose guard always says no, it is a second Ask-me card."""
    if await session.is_unattended():
        return await _ask_card(session, console_id, op_id)
    try:
        answer = await session.console.guard.confirm(question(console_id), "n3ds_power_off", timeout_s=ASK_OFF_S)
    except (OSError, TimeoutError):
        return "none"
    if answer.yes is True:
        return "yes"
    return "no" if answer.reason in ("", "no") or answer.reason.startswith("key ") else "none"


async def _ask_card(session: Any, console_id: str, op_id: str) -> str:
    import anyio  # noqa: PLC0415 - the keeper imports this module for the record alone

    from threeds_mcp.unattended import seats  # noqa: PLC0415

    state = session.call_switches
    if state is None or not state.active:
        return "none"
    call = hashlib.sha256(f"power-off:{op_id}".encode()).hexdigest()[:32]
    filed = time.time()
    try:
        said = pos.file_ask(seats.chat_id(), seats.opened(), console_id, "n3ds_power_off", ("power_off",), call, question(console_id),
                            once=True, proof=True)  # fmt: skip
        if said != "asked":
            return "none"
        end = anyio.current_time() + ASK_OFF_S
        while True:
            last = anyio.current_time() >= end
            if pos.take_yes(call) is not None:
                return "yes"
            if pos.load().no.get(call, 0.0) >= filed:
                return "no"
            if last:
                return "none"
            await anyio.sleep(ASK_POLL_S)
    except (OSError, ValueError):
        return "none"
    finally:
        with contextlib.suppress(OSError):
            pos.drop_ask(call)  # a late yes means nothing


# ------------------------------------------------------------------------------------------------ the record in force
class PowerWatch:
    """The record of one console: the gate's check, the judgement at a server's start and the ``n3ds_status`` line."""

    def __init__(self, console_id: str, directory: Callable[[], Path], probe: Probe, *, wall: Callable[[], float] = time.time,
                 alive: Callable[[int], bool] = pos.pid_alive, heard_age: Callable[[], float | None] = lambda: None) -> None:  # fmt: skip
        self._heard_age = heard_age
        self.console_id, self._directory, self._probe, self._wall, self._alive = console_id, directory, probe, wall, alive

    def look(self) -> tuple[PowerRecord | None, bool]:
        """``(record, damaged)``."""
        try:
            return read_record(self._directory()), False
        except PowerUnreadable:
            return None, True

    def write(self, op_id: str, boot_count: int, state: str, wall: float) -> None:
        write_record(self._directory(), PowerRecord(op_id, boot_count, wall, os.getpid(), state))

    def mark(self, state: str) -> None:
        """Move a readable record to ``state``; a failed write leaves the older, more careful one."""
        record, _ = self.look()
        if record is not None:
            with contextlib.suppress(OSError):
                write_record(self._directory(), replace(record, state=state))

    def end(self) -> None:
        with contextlib.suppress(OSError):
            delete_record(self._directory())

    async def gate_check(self) -> ToolResult | None:
        """For a console tool (not stop, neutral): None to go on, else the result it gets. An UNKNOWN one is latched by the caller,
        which then calls ``latched``."""
        record, damaged = self.look()
        if record is None and not damaged:
            return None
        status = await self._probe(PROBE_BUDGET_S)
        if status is not None:
            if record is None or status.boot_count != record.boot_count or self._wall() - record.wall >= SAME_BOOT_S:
                self.end()  # switched on again, or it never went off
                return None
            return refused(Reason.POWERED_OFF, f"{self.console_id} was sent a power off at {hhmm(record.wall)}, under a minute ago, and "
                                               "still answers; call again in a minute")  # fmt: skip
        if record is None or (record.state == SENDING and (record.pid == os.getpid() or self._abandoned(record))):
            return self._unproven(record)
        how = "a person saw it off" if record.state == SEEN else "not proven"
        return refused(Reason.POWERED_OFF, f"{self.console_id} was switched off on purpose at {hhmm(record.wall)} ({how}) and gave no "
                                           "signed answer. A person must switch it on.")  # fmt: skip

    def _abandoned(self, record: PowerRecord) -> bool:
        """A ``sending`` record nobody will finish: its server is gone, or it is older than any call."""
        return not self._alive(record.pid) or self._wall() - record.wall >= SENDING_MAX_S

    def _unproven(self, record: PowerRecord | None) -> ToolResult:
        text = sent_line(self.console_id, self._wall() if record is None else record.wall)
        return unknown(Reason.LINK_UNSETTLED, text, latch=text, code="off_unproven")

    def latched(self) -> None:
        """The latch is down: the record says ``sent``. A damaged file is set aside and a new record stands for it."""
        record, damaged = self.look()
        if not damaged:
            self.mark(SENT)
            return
        with contextlib.suppress(OSError):
            path = self._directory() / POWER_FILE
            os.replace(path, path.with_name(POWER_FILE + ".bad"))
            self.write("", 0, SENT, self._wall())

    async def judge_at_start(self, latch: Callable[[str], Awaitable[None]]) -> None:
        """A ``sending`` record a dead server left (or a damaged one): the console answers and the record goes, or it is latched.
        A living server's record is left alone."""
        record, damaged = self.look()
        if not damaged and (record is None or record.state != SENDING or not self._abandoned(record)):
            return
        status = await self._probe(PROBE_BUDGET_S)
        if status is not None:
            if record is None or status.boot_count != record.boot_count or self._wall() - record.wall >= SAME_BOOT_S:
                self.end()
            return
        result = self._unproven(record)
        await latch(result.text)
        self.latched()

    def status_line(self) -> str | None:
        """What ``n3ds_status`` says while there is a record (it only pings: never plain "off")."""
        record, damaged = self.look()
        if damaged:
            return "a power off record cannot be read; the next console call judges it"
        if record is None:
            return None
        how = "a person saw it off" if record.state == SEEN else "not proven"
        age = self._heard_age()
        heard = "not since this server started" if age is None else hhmm(self._wall() - age)
        return f"we sent a power off at {hhmm(record.wall)}; {how}; last heard {heard}"


def build_power_watch(console_id: str, directory: Callable[[], Path], routes: Any, *, target: Callable[[], object] | None = None,
                      factory: Callable[[object], object] | None = None) -> PowerWatch:  # fmt: skip
    """The real server's watch: the probe opens this console's link and asks one signed STATUS."""

    async def probe(budget_s: float) -> object:
        import anyio.to_thread  # noqa: PLC0415

        from threeds_mcp.link import client as link  # noqa: PLC0415
        from threeds_mcp.link import frames  # noqa: PLC0415
        from threeds_mcp.server.linkrun import default_link_factory  # noqa: PLC0415

        def ask() -> object:
            tgt = (target or link.default_link_target)()
            if tgt is None:
                return None
            with (factory or default_link_factory)(tgt) as lk:
                lk.set_limit(lk.clock.now() + budget_s)
                settled = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
                if settled.kind is not link.ResultKind.OK:
                    return None
                return settled.value

        try:
            status = await anyio.to_thread.run_sync(ask)
        except Exception:  # noqa: BLE001 - an unreadable config or a broken link: the console gave no STATUS
            return None
        routes.note_status(status)
        return status

    return PowerWatch(console_id, directory, probe, heard_age=lambda: routes.heard_age_s)
