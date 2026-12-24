#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""How much a console's lower screen changes by itself (UNATTENDED-PLAN 3.6): the number the look before a press compares.

  worst_block.py --console ID [--seconds N]     two exact pictures of the lower screen, N seconds apart (1 to 60, default 5)

It prints the worst block between the two and the limit: up to the limit a look passes, over it a look asks again. It saves
nothing and presses nothing, so an agent may run it. Exit 0 with a number, 1 when refused or failed. No path, address or key
is printed.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from oneway_save import Failed, OpenLink, open_link, take_lower  # noqa: E402
from threeds_mcp.consoles import configured_ids  # noqa: E402
from threeds_mcp.unattended.oneway import SAME_MAX, worst_block  # noqa: E402

DEFAULT_SECONDS = 5
MAX_SECONDS = 60


def measure(console_id: str, seconds: int, connect: OpenLink, sleep: Callable[[float], None]) -> str:
    """The line to print for two pictures ``seconds`` apart; ``Failed`` when a picture cannot be taken."""
    first = take_lower(console_id, connect)
    sleep(seconds)
    worst = worst_block(first, take_lower(console_id, connect))
    verdict = "passes" if worst <= SAME_MAX else "will ask again"
    return f"{console_id}: worst block {worst:.1f}, limit {SAME_MAX:.1f}: a look {verdict}"


def _seconds(value: str) -> int:
    seconds = int(value)
    if not 1 <= seconds <= MAX_SECONDS:
        raise argparse.ArgumentTypeError(f"1 to {MAX_SECONDS}")
    return seconds


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="worst_block.py", description="How much the lower screen changes by itself.")
    parser.add_argument("--console", required=True, help="the console id, for example n1")
    parser.add_argument("--seconds", type=_seconds, default=DEFAULT_SECONDS, help="the time between the two pictures")
    return parser


def main(argv: list[str] | None = None, *, connect: OpenLink = open_link, sleep: Callable[[float], None] = time.sleep) -> int:
    """Take the two pictures and print the number. Exit 0 with a number, 1 when refused or failed (2: bad arguments)."""
    args = _parser().parse_args(argv)
    try:
        known = configured_ids()
        if args.console not in known:  # the value is not repeated: it could be a hostname
            raise Failed(f"that console id is not configured; known ids: {', '.join(known) or 'none'}")
        print(measure(args.console, args.seconds, connect, sleep))
    except Failed as exc:
        print(f"worst_block: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
