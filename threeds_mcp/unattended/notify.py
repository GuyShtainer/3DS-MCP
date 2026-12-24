"""One message on the owner's phone and one silent banner on the Mac per park (UNATTENDED-PLAN §4.3).

A phone message that failed may be sent again (``retry_notice``); a delivered one never is.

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
_SENT_UNMARKED: set[tuple[str, str, float]] = set()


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
    ``notify_failed`` records that the phone was not reached (with no phone command: the banner was not shown); this
    call does not try again, ``retry_notice`` does. A failed banner beside a delivered phone message is only logged.
    False when not parked or already told.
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
    key = (console_id, record.reason, record.since)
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

    if send_message(notice_text(console_id, record), notify_argv, run=run) or not saved:
        return True
    # Sending takes a while: a park that was cleared or replaced meanwhile must not be written back.
    try:
        with park_lock(directory):
            if read_park(directory) == marked:
                save_park(directory, replace(marked, notify_failed=True))
    except OSError as exc:
        _LOG.warning("failed notice of console %s not recorded: %s", console_id, exc)
    return True


def retry_notice(
    directory: Path,
    console_id: str,
    notify_argv: list[str],
    *,
    run: Callable[..., Any] = subprocess.run,
) -> bool:
    """Send the message of a park marked ``notify_failed`` once more; True when this call delivered it.

    Only the phone command runs; with no phone command only the banner does. The park is read under its lock before the
    send, and ``notify_failed`` is taken back after it only if the same park still stands, so a cleared park is never
    written back. False when there is nothing to send, the lock cannot be taken, or the send failed.
    """
    validate_console_id(console_id)
    try:
        with park_lock(directory):
            record = read_park(directory)
    except OSError as exc:
        _LOG.warning("notice of console %s not tried again: %s", console_id, exc)
        return False
    if record is None or not (record.notified and record.notify_failed):
        return False
    if not send_message(notice_text(console_id, record), notify_argv, banner=False, run=run):
        return False
    try:
        with park_lock(directory):
            if read_park(directory) == record:
                save_park(directory, replace(record, notify_failed=False))
    except OSError as exc:
        _LOG.warning("delivered notice of console %s not recorded: %s", console_id, exc)
    return True


def send_message(
    text: str,
    notify_argv: list[str],
    *,
    banner: bool = True,
    run: Callable[..., Any] = subprocess.run,
) -> bool:
    """Phone command, then the Mac banner; True when the owner was reached.

    With a phone command that is what the answer is about, and a failed banner is only logged; with none it is about the
    banner. ``banner=False`` leaves the banner out beside a phone command (a later try of the same message).
    """
    phone_ok = True
    if notify_argv:
        phone_ok = os.path.isabs(notify_argv[0]) and _command_ok([*notify_argv, text], run)
        if not banner:
            return phone_ok
    quoted = text.replace("\\", "\\\\").replace('"', '\\"')
    script = f'display notification "{quoted}" with title "3ds-mcp"'
    banner_ok = _command_ok([OSASCRIPT, "-e", script], run)
    if not banner_ok:
        _LOG.warning("the banner was not shown")
    return phone_ok if notify_argv else banner_ok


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
