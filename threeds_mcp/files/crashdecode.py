"""What ``n3ds_crash_get decode=true`` and ``n3ds_errf_check`` say about a parsed crash (KIT-PLAN K2).

Text and data only; nothing here talks to the console. Addresses are shown as 8 hex digits, never a raw dump: no reply
holds a run of more than 16 bytes of hex (the title id is 8 bytes). Stack words are only CANDIDATE frames: a word that is
a code address may be a stale value, so the list is labelled as candidates and capped.
"""

from __future__ import annotations

import struct
from typing import Any

from threeds_mcp.files.crashfile import CrashReport
from threeds_mcp.gdb.symbolize import Frame, Symbolizer

MAX_CANDIDATES = 8
STACK_WORDS = 256  # the first 1 KiB of stack from sp is enough for a few frames


def candidate_frames(report: CrashReport, sym: Symbolizer) -> list[Frame]:
    """PC and LR first, then up to ``MAX_CANDIDATES`` stack words (in order, no repeats) that fall inside a known function."""
    out: list[Frame] = []
    seen: set[int] = set()
    for name in ("pc", "lr"):
        addr = report.registers[name]
        frame = sym.lookup(addr)
        if frame.function is not None and addr not in seen:
            seen.add(addr)
            out.append(frame)
    words = struct.unpack_from(f"<{min(len(report.stack) // 4, STACK_WORDS)}I", report.stack)
    for word in words:
        if len(out) >= MAX_CANDIDATES:
            break
        if word in seen:
            continue
        frame = sym.lookup(word)
        if frame.function is not None:
            seen.add(word)
            out.append(frame)
    return out


def _frame_dict(frame: Frame) -> dict[str, Any]:
    return {"addr": f"0x{frame.addr:08x}", "function": frame.function, "offset": frame.offset, "file": frame.file, "line": frame.line}


def report_data(report: CrashReport, frames: list[Frame], symbols_note: str | None) -> dict[str, Any]:
    """The JSON body of a decoded crash (also what is saved in the run folder)."""
    return {
        "processor": f"ARM{report.processor}", "core": report.core, "exception": report.exception, "process": report.process,
        "title_id": report.title_id, "thumb": report.thumb, "fault_status": report.fault_status,
        "far": None if report.far is None else f"0x{report.far:08x}", "write_access": report.write_access, "incomplete_dump": report.incomplete_dump,
        "registers": {name: f"0x{value:08x}" for name, value in report.registers.items()},
        "candidate_frames": [_frame_dict(f) for f in frames], "symbols": symbols_note or "resolved",
    }


def summary(report: CrashReport, frames: list[Frame], symbols_note: str | None) -> str:
    """One short paragraph: what faulted, where, and the first frames (or why there are none)."""
    pc = report.registers["pc"]
    head = f"ARM{report.processor} {report.exception}"
    if report.process:
        head += f" in {report.process}"
    head += f" at pc 0x{pc:08x}"
    if report.far is not None:
        head += f", address 0x{report.far:08x}" + (" (write)" if report.write_access else " (read)")
    if report.fault_status:
        head += f", {report.fault_status}"
    if report.incomplete_dump:
        head += " (incorrect dump: Luma failed to dump code and/or stack)"
    if symbols_note:
        return f"{head}; no symbols: {symbols_note}"
    if not frames:
        return f"{head}; no code address of the app was found"
    return head + "; candidate frames (the stack words may be stale): " + "; ".join(f.describe() for f in frames)
