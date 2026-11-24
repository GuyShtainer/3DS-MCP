#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""KIT-PLAN R0: no kit step adds a byte to the fork's release build, and none uses a debug set of the fork.

Usage, from the repo root: ``git show main:tools/r0_check.py | python3 -I - <lane-branch>`` (the main loop runs main's
copy, never the lane's). Exit 1, printing what it found, when any of these holds; otherwise 0:

* ``git diff --name-only main...<lane> -- <FORK_PATHS>`` is not empty;
* the lane's diff names this script or its test (a lane may not edit its own check);
* an added line of the lane's diff outside ``docs`` holds both ``build.sh`` and ``--debug``.

Every git call runs from the repository's top level, so the pathspecs mean the same wherever the script is started.
The debug test is a heuristic: it sees only one added line, so ``FLAGS=--debug=x`` on one line and ``build.sh $FLAGS``
on the next passes.
"""

from __future__ import annotations

import subprocess
import sys

# Every path the fork's build ships or runs.
FORK_PATHS = (
    "rosalina-mcp/",
    "threeds_mcp/rosalina/",
    "threeds_mcp/__init__.py",
    "tests/link/vectors/",
    "tools/gen_lossless_vectors.py",
    "tools/lossless_pregate.py",  # imported by gen_lossless_vectors.py, which build.sh runs before every PC build
)
SELF_PATHS = ("tools/r0_check.py", "tests/test_r0_check.py")
BASE = "main"


def _top() -> str:
    done = subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True, text=True, check=False)
    if done.returncode != 0:
        print(f"r0_check: not inside a git repository: {done.stderr.strip()}")
        sys.exit(2)
    return done.stdout.strip()


def _git(*args: str) -> str:
    done = subprocess.run(["git", *args], capture_output=True, text=True, check=False, cwd=_top())
    if done.returncode != 0:
        print(f"r0_check: git {' '.join(args)} failed: {done.stderr.strip()}")
        sys.exit(2)
    return done.stdout


def check(lane: str) -> list[str]:
    """Return one line per finding (empty: the lane passes)."""
    span = f"{BASE}...{lane}"
    found = [f"fork path touched: {name}" for name in _git("diff", "--name-only", span, "--", *FORK_PATHS).split()]
    names = set(_git("diff", "--name-only", span, "--").split())
    found += [f"the lane edits its own check: {name}" for name in SELF_PATHS if name in names]
    for line in _git("diff", "--no-ext-diff", "--no-textconv", "-U0", span, "--", ".", ":!docs").splitlines():
        if line.startswith("+") and not line.startswith("+++") and "build.sh" in line and "--debug" in line:
            found.append(f"debug set of the fork added: {line[1:].strip()}")
    return found


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: r0_check.py <lane-branch>")
        return 2
    found = check(argv[1])
    for line in found:
        print(f"R0 FAIL: {line}")
    if not found:
        print("R0 ok: no fork byte, no debug set")
    return 1 if found else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
