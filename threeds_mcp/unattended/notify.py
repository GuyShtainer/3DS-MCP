"""One message on the owner's phone and one silent banner on the Mac per park (UNATTENDED-PLAN §4.3).

The text is fixed: console id, reason, hand step. The park's ``detail`` is never part of it.
"""

from __future__ import annotations

import logging
import os
import subprocess
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

from threeds_mcp.config import validate_console_id
from threeds_mcp.unattended.park import ParkRecord, park_lock, read_park, save_park

OSASCRIPT = "/usr/bin/osascript"
TIMEOUT_S = 20

_LOG = logging.getLogger(__name__)
# Notices sent while the "told" mark could not be saved (a full disk): without this a caller that looks every few
# minutes would send the same message all night. It lives as long as the process.
_SENT_UNMARKED: set[tuple[str, str]] = set()


def notice_text(console_id: str, record: ParkRecord) -> str:
    """The message for a park. Raises ``ConfigError`` for a bad console id."""
    validate_console_id(console_id)
    return f"3ds-mcp: console {console_id} parked ({record.reason}). {record.hand_step}"


def notify_once(
    directory: Path,
    console_id: str,
    notify_argv: list[str],
    *,
    run: Callable[..., Any] = subprocess.run,
) -> bool:
    """Tell the owner about the park of ``directory``, once per park; True when this call made the attempt.

    ``notify_argv`` is the phone command (the text is added as its last argument); empty means no phone message, and a
    command that is not an absolute path is not run and counts as a failure. The mark is saved before anything is sent.
    A failed send is recorded as ``notify_failed`` and not retried. False when not parked or already told.
    """
    validate_console_id(console_id)
    record: ParkRecord | None = None
    failure: OSError | None = None
    try:
        with park_lock(directory):  # two processes must not both find the park unmarked
            record = read_park(directory)
            if record is None or record.notified:
                return False
            save_park(directory, replace(record, notified=True))  # an unreadable park gets a good record in its place
    except OSError as exc:  # a lock that cannot be taken counts as a mark that was not saved
        failure = exc
        record = record or read_park(directory)
        if record is None or record.notified:
            return False
    marked = replace(record, notified=True)
    key = (console_id, record.reason)
    sent_before = key in _SENT_UNMARKED
    saved = failure is None
    if saved:
        _SENT_UNMARKED.discard(key)
        if sent_before:
            return False
    else:
        if sent_before:
            return False
        _LOG.warning("park mark of console %s not saved: %s", console_id, failure)
        _SENT_UNMARKED.add(key)

    if _send(notice_text(console_id, record), notify_argv, run) or not saved:
        return True
    # Sending takes a while: a park that was cleared or replaced meanwhile must not be written back.
    try:
        with park_lock(directory):
            if read_park(directory) == marked:
                save_park(directory, replace(marked, notify_failed=True))
    except OSError as exc:
        _LOG.warning("failed notice of console %s not recorded: %s", console_id, exc)
    return True


def _send(text: str, notify_argv: list[str], run: Callable[..., Any]) -> bool:
    """Phone command, then banner; False when either failed. The banner is tried whatever the phone did."""
    phone_ok = True
    if notify_argv:
        phone_ok = os.path.isabs(notify_argv[0]) and _command_ok([*notify_argv, text], run)
    quoted = text.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{quoted}" with title "3ds-mcp"'
    banner_ok = _command_ok([OSASCRIPT, "-e", script], run)
    return phone_ok and banner_ok


def _command_ok(argv: list[str], run: Callable[..., Any]) -> bool:
    try:
        done = run(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=TIMEOUT_S,
            check=False,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        _LOG.warning("notice command failed: %s", type(exc).__name__)
        return False
    return done.returncode == 0
