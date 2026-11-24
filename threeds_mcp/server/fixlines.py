"""One fix line per kit reason (KIT-PLAN R11).

``FIX_LINES`` maps a ``Reason`` to one line saying what to do. ``results.refused()`` and ``failed()`` append the line
when the reason has one and the text does not already end with it. A lane that adds a kit reason adds its member to
``Reason`` and its line here, in the same commit, and a row to the reason table of KIT-PLAN §2.0 (append-only).
K16 later fills the lines for every reason that predates the kit.
"""

from __future__ import annotations

from collections.abc import Mapping

from threeds_mcp.server.results import Reason

MAX_LINE_CHARS = 160

FIX_LINES: Mapping[Reason, str] = {
    # K4a
    Reason.C10_UNTRACKED: "Build it from a clean, committed tree of a manifest project (build-record.json), then send.",
    Reason.C10_SCAN_HIT: "Guy must say yes at the guard window to send it.",
    Reason.NETLOADER_ABSENT: "Open the Homebrew Menu's network loader (press Y) and use route=\"3dslink\".",
    Reason.PROBE_WRITE_RACE: "another request took this id; send the request again.",
    # K2
    Reason.CRASH_UNDECODABLE: "the crash file is not one this decoder knows; it is kept raw in the run folder when a run is open.",
    Reason.ELF_MISMATCH: "no ELF with this build id; build the app again and accept its manifest.",
    Reason.ELF_TOO_BIG: "that ELF is over the 64 MiB symbolizer cap; strip it or symbolize it on the PC worker.",
    # K8
    Reason.RUN_INCOMPARABLE: "Run both again with this server (it writes results.json when a run ends), then diff.",
}


def with_fix_line(reason: Reason, text: str) -> str:
    """Return ``text`` with the reason's fix line appended (unchanged when there is none or it already ends so)."""
    line = FIX_LINES.get(reason)
    if not line or text.endswith(line):
        return text
    return f"{text} {line}" if text else line
