"""The title install as a background job (SPEED-PLAN S5), for the chat's own direct call of ``n3ds_title_install``.

Everything up to the bulk lock stays in the call. The send is the same function the waiting install runs; this module only
gives it a thread of its own, held by the same ``TreeJobs`` as a folder copy, so every other console call is refused as busy.

Just before the first byte the job reads the latch and the owner's switch again, and writes the **install open** record.
The record goes only after a proven end, or once the latch of an UNKNOWN is on disk. A server that finds one from a dead
server latches at start (``Gate.recover_install_record``).
"""

from __future__ import annotations

import json
import logging
import os
import secrets
import threading
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.config import using_console
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, refused
from threeds_mcp.unattended.toolswitch import Refusal

LOG = logging.getLogger(__name__)
KIND = "title install"
JOB_PREFIX = "install-"
RECORD = "install-open.json"

Before = Callable[[], "Refusal | None"]
_LIVE: set[str] = set()  # jobs of this process that run now: their open record is theirs, never an ended server's


def write_record(directory: Path, job_id: str) -> None:
    """Put the open record on disk before the first byte; raises ``OSError``."""
    from threeds_mcp.files.ftprecord import write_report  # noqa: PLC0415 - deferred: the files package imports the gate's users

    write_report(directory / RECORD, {"pid": os.getpid(), "job_id": job_id})


def clear_record(directory: Path) -> None:
    (directory / RECORD).unlink(missing_ok=True)


def stale_record(directory: Path, holder_pid: int | None) -> bool:
    """True when a record is there and its server is gone: not the holder of the machine lock, dead, or our own pid with no
    job of this process running it. A record that cannot be read counts as stale: a damaged file must latch."""
    path = directory / RECORD
    if not path.exists():
        return False
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
        pid, job_id = int(body["pid"]), str(body.get("job_id"))
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return True
    if pid == os.getpid():
        return job_id not in _LIVE
    if pid <= 0 or pid != holder_pid:
        return True
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        pass
    return False


class JobSession:
    """What the link runner asks of a call's session, for a send that has no gate call around it."""

    def __init__(self, budget_s: float) -> None:
        self._end = time.monotonic() + budget_s
        self.effect_pending: str | None = None

    def time_left_s(self) -> float:
        return max(self._end - time.monotonic(), 0.0)

    def mark_effect_pending(self, text: str) -> None:
        self.effect_pending = text

    def clear_effect_pending(self) -> None:
        self.effect_pending = None


class InstallJob:
    """One install. ``send(session, before)`` is the install from the bulk lock on; it asks ``before()`` just before the first
    byte and sends nothing when that returns a refusal. ``cancel`` works until that moment, never after."""

    kind = KIND
    latching = False

    def __init__(self, console_id: str, what: str, send: Callable[[JobSession, Before], Awaitable[ToolResult]], *,
                 budget_s: float, records: Path, latched: Callable[[], str | None],
                 on_unknown: Callable[[str], bool | None], switched_off: Before, on_end: Callable[[ToolResult], None]) -> None:
        self.job_id = f"{JOB_PREFIX}{time.strftime('%H%M%S')}-{secrets.token_hex(2)}"
        self.console_id, self.what, self.send = console_id, what, send
        self.budget_s, self.records = budget_s, records
        self.latched, self.on_unknown, self.switched_off, self.on_end = latched, on_unknown, switched_off, on_end
        self.state, self.code, self.message = "pending", "", ""
        self.data: dict[str, Any] = {}
        self.in_flight = ""  # what is being sent: a server that exits now latches (Wiring.shutdown_jobs)
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._recorded = False

    @property
    def active(self) -> bool:
        return self.state in ("pending", "running")

    def cancel(self) -> bool:
        """True when nothing will be sent; False once the send has begun."""
        with self._lock:
            if self._recorded:
                return False
            self._cancel.set()
            return True

    def before_first_byte(self) -> Refusal | None:
        if (latch := self.latched()) is not None:
            return Refusal(Reason.LATCH_SET, f"a latch is set ({latch}); the install was not sent")
        if (off := self.switched_off()) is not None:
            return Refusal(off.reason, f"{off.text} The install was not sent.")
        with self._lock:  # only the cancel and the record: cancel() runs on the server's loop and must not wait for the reads
            if self._cancel.is_set():
                return Refusal(Reason.CANCELLED, "the job was cancelled; the install was not sent")
            if (self.records / RECORD).exists():  # another install's trace: it is kept, and the next call latches on it
                return Refusal(Reason.LINK_UNSETTLED, "an earlier title install left its record open; the install was not sent")
            _LIVE.add(self.job_id)  # before the record: a look on the server's loop must never see it without its owner
            try:
                write_record(self.records, self.job_id)
            except OSError:
                return Refusal(Reason.STATE_DIR_UNUSABLE, "the open-install record could not be written; the install was not sent")
            self._recorded = True
            self.in_flight = self.what
        return None

    def run(self) -> None:
        self.state = "running"
        session = JobSession(self.budget_s)
        state, result = "unknown", None
        try:
            try:
                with using_console(self.console_id):
                    result = anyio.run(self.send, session, self.before_first_byte)
            except Exception as exc:  # noqa: BLE001 - the thread must end with a state and, after the mark, a latch
                LOG.error("the install job broke off: %s", type(exc).__name__)
                text = f"{self.what}: the job broke off ({type(exc).__name__})"
                if session.effect_pending is None:
                    result = (refused(exc.reason, str(exc)) if hasattr(exc, "reason") else failed(Reason.LINK_ERROR, text))
                else:
                    result = ToolResult(ResultClass.UNKNOWN, Reason.LINK_UNSETTLED, f"{text} with an effect pending")
            state = self._end(result)
        finally:
            self.in_flight = ""
            _LIVE.discard(self.job_id)  # a record still here now is one the next look latches on
            if result is not None:
                self.code, self.message, self.data = result.reason.value if result.reason else "", result.text, dict(result.data)
                try:
                    self.on_end(result)
                except Exception as exc:  # noqa: BLE001
                    LOG.error("the install job's end hook failed: %s", type(exc).__name__)
            self.state = state

    def _end(self, result: ToolResult) -> str:
        """Latch an UNKNOWN, then take the record away when the end is proven or the latch is on disk. Returns the state."""
        if result.cls is ResultClass.UNKNOWN:
            self.latching = True
            try:
                on_disk = self.on_unknown(f"n3ds_title_install: {result.text}")
            finally:
                self.latching = False
            if on_disk is True:
                self.drop_record()
            return "unknown"
        self.drop_record()
        if result.cls is ResultClass.OK:
            return "done"
        return "cancelled" if result.reason is Reason.CANCELLED else "failed"

    def drop_record(self) -> None:
        """The record goes: the end is proven, or the latch for it is on disk."""
        if not self._recorded:
            return
        try:
            clear_record(self.records)
        except OSError as exc:  # it latches the next start: the safe side
            LOG.error("the open-install record could not be removed: %s", type(exc).__name__)

    def snapshot(self) -> dict[str, Any]:
        return {"job_id": self.job_id, "kind": self.kind, "state": self.state, "code": self.code, "message": self.message,
                "result": self.data}
