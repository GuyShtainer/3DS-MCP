"""A bound on the restarts of the recovery job (UNATTENDED-PLAN 3.7).

A failure that is seen only after the restart would otherwise restart the console again at every retry, for ever. The count is
kept on disk, in the console's folder, and is written before the send: a job that is killed has still counted its restart.
It is not a latch and not a line of the latch history, and it clears nothing.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from threeds_mcp.link import client as link
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, latch_lock, read_entries
from threeds_mcp.unattended import freeze

RECORD_FILE = "recover-restarts.json"
REFUSAL = "restart_bound"


@dataclass(frozen=True)
class _Record:
    serials: list[str]  # of the latches that waited when the restart was counted
    boot: int  # the console's boot count before that restart
    count: int


def _waiting_serials(directory: Path) -> list[str]:
    with latch_lock(directory):
        return sorted(entry.serial for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE)
                      for entry in read_entries(directory / name) or [] if entry.serial)


def _read(path: Path) -> _Record | None:
    """The record, None when there is none. Raises ``OSError`` or ``ValueError`` when one is there and cannot be read."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except RecursionError as exc:
        raise ValueError(f"{RECORD_FILE} cannot be read") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{RECORD_FILE} is not an object")
    serials, boot, count = data.get("serials"), data.get("boot"), data.get("count")
    if not (isinstance(serials, list) and all(isinstance(item, str) for item in serials)
            and type(boot) is int and type(count) is int):
        raise ValueError(f"{RECORD_FILE} has another form")
    return _Record(serials, boot, count)


def _write(path: Path, record: _Record | None) -> None:
    """Write the record whole (mode 0600, a temp name, fsync, rename), or remove it for None. Raises ``OSError``."""
    if record is None:
        path.unlink(missing_ok=True)
        return
    temp = path.with_name(f"{RECORD_FILE}.{os.getpid()}.tmp")
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"serials": record.serials, "boot": record.boot, "count": record.count}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def _counted(old: _Record | None, serials: list[str], boot_count: int, limit: int) -> _Record | None:
    """The record that counts this restart, or None when the bound is reached. The old count is ours when it shares a waiting
    serial and nobody but this job started the console since; a person's start, or another latch, begins at 1."""
    ours = old is not None and bool(set(old.serials) & set(serials)) and boot_count <= old.boot + 1
    if ours and old.count >= limit:  # type: ignore[union-attr]  # ours: there is one
        return None
    return _Record(serials, boot_count, old.count + 1 if ours else 1)  # type: ignore[union-attr]


def last_counted(directory: Path) -> int | None:
    """The ``boot`` of the record: the console's boot count before the restart counted last. None when there is no record or it
    cannot be read. Never raises."""
    try:
        record = _read(directory / RECORD_FILE)
    except (OSError, ValueError):
        return None
    return None if record is None else record.boot


def bounded(parts: freeze.Parts, *, limit: int = 2) -> freeze.Parts:
    """Wrap ``parts.reboot`` and return ``parts``: at most ``limit`` restarts for one latch without a person's start of the
    console between. Past it, when no latch waits, and when the count cannot be read or written, the answer is REFUSED
    ``restart_bound`` and nothing is sent. A damaged record counts as "bound reached" for the latches that wait, so the next
    start by a person gives the restarts back. When the restart counted last never came, the next start is a person's. A send
    that comes back REFUSED or FAILED restarted nothing and is not counted; an UNKNOWN one stays counted."""
    send: Callable[[bool, int], link.Settled] = parts.reboot  # type: ignore[assignment]  # set by ``__post_init__``
    path = parts.directory / RECORD_FILE

    def reboot(force: bool, boot_count: int) -> link.Settled:
        try:
            serials = _waiting_serials(parts.directory)
            if not serials:
                return link._refused(REFUSAL, "no latch waits any more")  # noqa: SLF001
            try:
                old = _read(path)
            except ValueError:  # damaged: as if the bound were reached for these latches, until the next start or latch
                old = _Record(serials, boot_count, limit)
            new = _counted(old, serials, boot_count, limit)
            if new is None:
                if old is not None and old.boot >= boot_count:  # the restart counted last never came: the next start is a person's
                    _write(path, replace(old, boot=boot_count - 1))
                return link._refused(REFUSAL, "restarted for this latch already, as often as allowed")  # noqa: SLF001
            _write(path, new)
        except (OSError, ValueError):
            return link._refused(REFUSAL, f"{RECORD_FILE} cannot be read or written")  # noqa: SLF001
        settled = send(force, boot_count)
        if settled.kind in (link.ResultKind.REFUSED, link.ResultKind.FAILED):
            with contextlib.suppress(OSError):  # not put back: one restart more is counted, never one less
                _write(path, old)
        return settled

    parts.reboot = reboot
    return parts
