#!/usr/bin/env python3
"""Times of tool calls from run logs: tool names and seconds, nothing else.

  tools/speed_times.py RUN_FOLDER_OR_LOG ...

One row per call: the tool, the seconds since the call before it started, and the seconds it took. The second number is
read from the line's write time, which the log keeps to whole seconds: it is good to about a second. No argument,
path, address, reply text or file name is ever printed.
"""

from __future__ import annotations

import datetime as dt
import json
import pathlib
import re
import sys

TOOL_NAME = re.compile(r"[a-z][a-z0-9_]{0,63}")
LOG_NAME = "*.jsonl"


def rows(log: pathlib.Path) -> list[tuple[str, float, float]]:
    """``(tool, start, end)`` of each readable call line of ``log``; a line that is not one is skipped."""
    found: list[tuple[str, float, float]] = []
    with log.open(encoding="utf-8", errors="replace") as lines:
        for line in lines:
            try:
                entry = json.loads(line)
                name, start = entry["tool"], float(entry["anchor_wall"])
                end = dt.datetime.fromisoformat(entry["_t"]).timestamp()
            except (ValueError, KeyError, TypeError):
                continue
            safe = name if isinstance(name, str) and TOOL_NAME.fullmatch(name) else "?"
            found.append((safe, start, end))
    return found


def main(argv: list[str]) -> int:
    if not argv:
        print("give one or more run folders or log files", file=sys.stderr)
        return 2
    logs: list[tuple[int, pathlib.Path]] = []
    for number, given in enumerate(argv, 1):
        path = pathlib.Path(given)
        if path.is_dir():
            logs += [(number, log) for log in sorted(path.rglob(LOG_NAME))]
        else:
            logs.append((number, path))
    print("tool since_previous_s took_s")
    failed = False
    for number, log in logs:
        try:
            found = rows(log)
        except OSError:
            print(f"argument {number}: cannot be read", file=sys.stderr)  # the error's own words would name the path
            failed = True
            continue
        before: float | None = None
        for name, start, end in found:
            gap = "-" if before is None else f"{start - before:.2f}"
            print(f"{name} {gap} {max(end - start, 0.0):.1f}")
            before = start
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
