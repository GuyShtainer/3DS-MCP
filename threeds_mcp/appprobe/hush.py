"""The server's hush window record (PLAN 3.6, review 2 B1 point 2): ``hush.json`` in the state directory.

For every ``hush`` the server sends, an entry ``(app, pid, nonce, until)`` is written BEFORE the request's first byte,
with the pessimistic ``until``. If the file cannot be written the call is REFUSED (fail closed) and nothing is sent.
On a HUSH_SET answer the entry is narrowed; on NO_ANSWER / BAD_ANSWER / a failed final stat it stays pessimistic. A
failed NARROWING write keeps the pessimistic entry on disk (a longer refusal, never a missing one). Until ``until``
every probe tool for that app is REFUSED PROBE_HUSHED before any packet. An entry is dropped when another tool's
``osdata`` read no longer lists its pid for that process. ``until`` is stored as WALL time (a monotonic clock does not survive a
server restart, and the record must) and next to it as monotonic time with the boot id; within one boot the later of the
two counts, so a forward step of the Mac's clock cannot shorten a window (review m2). A file with an unreadable item
fails closed for ``fail_closed_s`` (longer than any possible hush) and is never rewritten (review m1).
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path

LOG = logging.getLogger(__name__)
FILE_NAME = "hush.json"
BOOT_ID_FILE = "/proc/sys/kernel/random/boot_id"
DEFAULT_FAIL_CLOSED_S = 1500.0  # an unreadable file: longer than the longest possible hush + overhead (the service refines it)


class HushStateError(OSError):
    """``hush.json`` cannot be written (the hush is then refused before anything is sent)."""


def read_boot_id() -> str:
    """The kernel's boot id (empty where there is none): a monotonic stamp is only valid within one boot."""
    try:
        return Path(BOOT_ID_FILE).read_text(encoding="ascii").strip()
    except OSError:
        return ""


@dataclass(frozen=True)
class HushEntry:
    """One possible hush: the app (manifest name), its pid and boot nonce (None: unknown yet) and the time it is over:
    wall time (survives a restart) and, next to it, the monotonic time of the same boot (a forward step of the wall clock
    cannot shorten it; review m2)."""

    app: str
    pid: int
    nonce: int | None
    until_wall: float
    until_mono: float | None = None
    boot_id: str | None = None


class HushWindows:
    """The persisted windows; every read goes to the file (another server run may have written it)."""

    def __init__(
        self, directory: Path, wall: Callable[[], float], mono: Callable[[], float] = time.monotonic, boot_id: str | None = None
    ) -> None:  # fmt: skip
        self.path = Path(directory) / FILE_NAME
        self._wall, self._mono = wall, mono
        self._boot_id = read_boot_id() if boot_id is None else boot_id
        self.fail_closed_s = DEFAULT_FAIL_CLOSED_S  # the window of an unreadable file (the service sets it from the timing)
        self._unreadable_until: float | None = None  # fixed when first seen in this process; never re-armed
        self.damaged = False  # the last load found an unreadable file or item: such a file is never rewritten

    # ---- time ------------------------------------------------------------------------------------
    def remaining_s(self, entry: HushEntry) -> float:
        """Seconds the window still has: the later of the wall-clock end and, within the same boot, the monotonic end."""
        left = entry.until_wall - self._wall()
        if entry.until_mono is not None and self._boot_id and entry.boot_id == self._boot_id:
            left = max(left, entry.until_mono - self._mono())
        return left

    def _entry(self, app: str, pid: int, nonce: int | None, until_wall: float) -> HushEntry:
        until_mono = self._mono() + (until_wall - self._wall()) if self._boot_id else None
        return HushEntry(app, pid, nonce, until_wall, until_mono, self._boot_id or None)

    # ---- file ------------------------------------------------------------------------------------
    def _fail_closed(self) -> dict[str, HushEntry]:
        self.damaged = True
        if self._unreadable_until is None:
            self._unreadable_until = self._wall() + self.fail_closed_s
        return {"*": HushEntry("*", 0, None, self._unreadable_until)}

    def _load(self) -> dict[str, HushEntry]:
        self.damaged = False
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            self._unreadable_until = None
            return {}
        except (OSError, ValueError) as exc:
            if self._unreadable_until is None:
                LOG.error("hush.json unreadable (%s): treating every app as hushed for %.0f s", exc, self.fail_closed_s)
            return self._fail_closed()
        if not isinstance(raw, dict):
            return self._fail_closed()
        entries: dict[str, HushEntry] = {}
        bad = False
        for app, item in raw.items():
            try:
                mono = item.get("until_mono")
                entries[str(app)] = HushEntry(
                    str(app), int(item["pid"]), item.get("nonce"), float(item["until_wall"]),
                    None if mono is None else float(mono), item.get("boot_id"),
                )  # fmt: skip
            except (KeyError, TypeError, ValueError, AttributeError):
                bad = True
        if bad:
            LOG.error("hush.json holds an unreadable entry: every app is treated as hushed and the file is not rewritten")
            entries.update(self._fail_closed())
        else:
            self._unreadable_until = None
        return entries

    def _store(self, entries: dict[str, HushEntry]) -> None:
        body = {
            e.app: {"pid": e.pid, "nonce": e.nonce, "until_wall": e.until_wall, "until_mono": e.until_mono, "boot_id": e.boot_id}
            for e in entries.values() if e.app != "*"
        }  # fmt: skip
        tmp = self.path.with_name(FILE_NAME + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with tmp.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(body, sort_keys=True))
                handle.flush()
                os.fsync(handle.fileno())
            tmp.replace(self.path)
        except OSError as exc:
            raise HushStateError(f"{self.path}: {type(exc).__name__}: {exc}") from exc

    def _refuse_if_damaged(self) -> None:
        if self.damaged:
            raise HushStateError(f"{self.path} holds an unreadable entry; it is not rewritten (delete it by hand once the apps are quiet)")

    # ---- API -------------------------------------------------------------------------------------
    def active(self, app: str) -> HushEntry | None:
        """The open window for ``app`` (or a fail-closed ``*`` one), else None."""
        entries = self._load()
        for name in (app, "*"):
            entry = entries.get(name)
            if entry is not None and self.remaining_s(entry) > 0:
                return entry
        return None

    def begin(self, app: str, pid: int, nonce: int | None, until_wall: float) -> None:
        """Write the precautionary entry (or EXTEND it, review B1); ``HushStateError`` when it cannot be made durable or
        the file holds an unreadable item. Never shortens an open entry of the same pid."""
        entries = {k: v for k, v in self._load().items() if k != "*"}
        self._refuse_if_damaged()
        old = entries.get(app)
        if old is not None and old.pid == pid and self.remaining_s(old) > until_wall - self._wall():
            entries[app] = HushEntry(app, pid, nonce, old.until_wall, old.until_mono, old.boot_id)
        else:
            entries[app] = self._entry(app, pid, nonce, until_wall)
        self._store(entries)

    def narrow(self, app: str, pid: int, nonce: int | None, until_wall: float) -> bool:
        """Shorten ``app``'s entry to ``until_wall`` (never lengthen it). False when the write failed or was refused: the
        pessimistic entry on disk stays (logged)."""
        entries = {k: v for k, v in self._load().items() if k != "*"}
        if self.damaged:
            LOG.error("not narrowing the hush window: hush.json holds an unreadable entry")
            return False
        old = entries.get(app)
        if old is None or old.pid != pid or until_wall - self._wall() >= self.remaining_s(old):
            return True
        entries[app] = self._entry(app, pid, nonce, until_wall)
        try:
            self._store(entries)
        except HushStateError as exc:
            LOG.error("could not narrow the hush window (%s); the pessimistic entry stays", exc)
            return False
        return True

    def observe_processes(self, current: Mapping[str, int | Iterable[int] | None]) -> list[str]:
        """Drop entries whose pid is gone. ``current`` maps a manifest name to its running pid(s) (None or empty: not
        running) as read by ANY tool's ``osdata`` (never by a probe tool: those are refused before their own). An entry
        whose app is in ``current`` without its pid is dropped: a restarted app is not hushed. An entry is kept whenever
        ANY listed process has its pid (review m10). Returns the dropped apps."""

        def pids(value: int | Iterable[int] | None) -> set[int]:
            if value is None:
                return set()
            return {value} if isinstance(value, int) else set(value)

        entries = self._load()
        if self.damaged:
            LOG.error("not dropping hush entries: hush.json holds an unreadable entry")
            return []
        keep = {k: v for k, v in entries.items() if k != "*" and not (k in current and v.pid not in pids(current[k]))}
        dropped = [k for k in entries if k != "*" and k not in keep]
        if dropped:
            try:
                self._store(keep)
            except HushStateError as exc:
                LOG.error("could not drop %s from hush.json (%s); the entries stay", dropped, exc)
                return []
        return dropped
