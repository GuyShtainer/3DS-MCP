"""`3ds-mcp rosalina update`: stage a new module build on the console over the link (PLAN 6.4, SELF_UPDATE).

Human-only (never an agent tool). The console stores the file as ``rosalina.cxi.new``, reads it back from its SD card and
checks it, and renames nothing: a person presses A on the console's MCP page to use it from the next boot, or X to discard
it. This command prints the same eight hex digits the page shows (the first four bytes of the SHA-256) so the person can
see that the page offers the file just sent. Exit code: 0 staged, 1 the console did not stage it or the outcome is unknown,
2 a local problem (nothing was sent). The key is never printed.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from threeds_mcp.link import client as link
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.rosalina import install
from threeds_mcp.server import latchfiles

_MARKER = re.compile(rb"MCP-BUILD (\d+)")


def build_number(data: bytes) -> int | None:
    """The number after the first ``MCP-BUILD`` marker in the file (the console's page shows the same), or None."""
    found = _MARKER.search(data)
    return int(found.group(1)) if found else None


def run_update(
    out: TextIO,
    err: TextIO,
    *,
    target: link.LinkTarget | None,
    build_dir: Path | None = None,
    set_name: str | None = None,
    link_factory: Callable[[link.LinkTarget], link.Link] = link.Link,
) -> int:
    """Check the build file on this Mac, send it as SELF_UPDATE and report."""
    if target is None:
        print("3ds-mcp rosalina update: no link key is stored; pair first (`3ds-mcp pair`), or use `rosalina install`.", file=err)
        return 2
    try:
        build = install.load_build(build_dir or install.DEFAULT_BUILD_DIR, False, set_name)
    except install.InstallError as exc:
        print(f"3ds-mcp rosalina update: {exc}; nothing was sent.", file=err)
        return 2
    short = build.sha256[:8]
    number = build_number(build.data)
    label = f"mcp-{number}" if number is not None else "this build"
    try:
        with link_factory(target) as lk:
            settled = FsOps(lk).self_update(build.data)
    except KeyboardInterrupt:  # the human cut the settle short; the request may have gone out, so latch (safe side)
        return _unknown(err, "interrupted", "the run was interrupted (Ctrl-C) while the answer was awaited.")
    if settled.kind is ResultKind.OK:
        print(f"staged: {label}, sha {short}. The console read the file back from its card and checked it; nothing is "
              f"renamed yet. On the console's MCP page press A to use it from the next boot, or X to discard it. The page "
              f"must show \"Update ready: ... sha {short}\".", file=out)
        return 0
    if settled.kind is ResultKind.REFUSED:
        print(f"3ds-mcp rosalina update: refused ({settled.code}); nothing was sent: {settled.message}", file=err)
        return 2
    if settled.kind is ResultKind.FAILED:
        print(f"3ds-mcp rosalina update: the console did not stage it ({settled.code}): {settled.message} The staged "
              f"file is deleted; the installed module is unchanged.", file=err)
        return 1
    return _unknown(err, settled.code, settled.message)


def _unknown(err: TextIO, code: str, message: str) -> int:
    try:  # N10: an UNKNOWN latches the server too; the guard loads this record at its start
        latchfiles.write_pending(f"rosalina update: {code}")
        latched = "the server is latched: clear it with c in the guard window after the check."
    except OSError as exc:
        latched = f"the latch record could not be written ({exc.__class__.__name__}); latch the server by hand."
    print(f"3ds-mcp rosalina update: UNKNOWN ({code}): {message} Look at the console's MCP page: it shows \"Update ready\" "
          f"only for a file that passed its read-back. {latched}", file=err)
    return 1
