#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""A test pause, so a sitting can see that the keeper's message reaches the phone (UNATTENDED-PLAN 4.3).

  park_message_try.py --console ID

It writes a ``latched_wait`` pause for a console that has none and is not latched; a running keeper then sends its message.
The pause ends when a person has opened and closed ``3ds-mcp guard``: this script cannot remove it, and never writes over a
pause that stands. The limit: while the test pause stands, a real latch of that console is kept and shown, but sends no
second message. Exit 0 when written, 1 when refused or failed. No path, address or key is printed.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threeds_mcp.config import console_state_dir  # noqa: E402
from threeds_mcp.consoles import configured_ids  # noqa: E402
from threeds_mcp.guard import LATCH_FILE, PENDING_FILE  # noqa: E402
from threeds_mcp.unattended.park import ParkRecord, park_lock, read_park, save_park  # noqa: E402

DETAIL = "test pause"


class Refused(Exception):
    """Nothing was written; the message says why and holds no path."""


def write_test_pause(folder: Path) -> None:
    """Write the test pause into the console's ``folder``; ``Refused`` when it is paused or latched, ``OSError`` when the
    folder cannot be locked or written."""
    with park_lock(folder):  # the look and the write are one step: nobody parks in between
        current = read_park(folder)
        if current is not None:
            raise Refused(f"it is paused already ({current.reason})")
        if any(os.path.lexists(folder / name) for name in (LATCH_FILE, PENDING_FILE)):
            raise Refused("it is latched")
        save_park(folder, ParkRecord("latched_wait", time.time(), detail=DETAIL))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="park_message_try.py", description="Write a test pause to try the keeper's message.")
    parser.add_argument("--console", required=True, help="the console id, for example n1")
    return parser


def main(argv: list[str] | None = None) -> int:
    """Write the test pause. Exit 0 when written, 1 when refused or failed (2: bad arguments)."""
    args = _parser().parse_args(argv)
    try:
        known = configured_ids()
        if args.console not in known:  # the value is not repeated: it could be a hostname
            raise Refused(f"that console id is not configured; known ids: {', '.join(known) or 'none'}")
        write_test_pause(console_state_dir(args.console))
    except Refused as exc:
        print(f"park_message_try: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(f"park_message_try: the pause was not written: {exc.strerror}", file=sys.stderr)
        return 1
    print(f"test pause on {args.console} written; a running keeper sends the message. It ends when a person has opened "
          "and closed 3ds-mcp guard. This script cannot remove it.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
