"""The ring compare of ``n3ds_emu_vs_hw`` (KIT-PORT-AMENDMENT A4): the console's frame ring against the emulator's.

The console's ring arrives as a decoded ``RingDump`` (K9c's ``appprobe/ring.py``). The emulator's ring is read from guest memory
through the harness and written into the same dump layout, so K9c's one decoder reads both: there is no second decoder here.
Entries are lined up by the **script frame index**, never by time. Per app slot 0 to 3 the compare counts frames equal, frames
differing (the first five indices named) and frames on one side only. Tick deltas are timing, not judged on the emulator (R9).
A GPU-made slot (``gpu_mask``) and the screen slots 4 and 5 are "GPU output, not compared".
"""

from __future__ import annotations

import struct
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from threeds_mcp.appprobe.ring import (
    DUMP_HEADER_BYTES,
    FRAME_ENTRY_BYTES,
    KINDS,
    FrameEntry,
    RingDump,
    parse_ring_dump,
)

NO_SCRIPT_FRAME = 0xFFFFFFFF
APP_SLOTS = 4
NAMED_DIFFS = 5
COUNTERS_RING_HEAD, COUNTERS_RING_TOTAL, COUNTERS_RING_CAP = 0x510, 0x514, 0x520
_HEAD = struct.Struct("<4sIIIIIIIIIQIIQ")  # the layout of ring.py's dump header
GPU_NOTE = "GPU output, not compared"
TIMING_NOTE = "timing, not judged on the emulator"

ReadMemory = Callable[[int, int], bytes]


@dataclass(frozen=True)
class RingWhere:
    """Where the emulator side's ring lives in guest memory: the ELF symbol ``mcpprobe_frame_ring`` and the counters block."""

    ring: int
    counters: int


class RingReadError(Exception):
    """The emulator's ring could not be read as a ring (the text says why)."""


def read_emulator_ring(read: ReadMemory, where: RingWhere) -> RingDump:
    """Read the emulator's ring through ``read`` and decode it with K9c's ``parse_ring_dump``. ``ring_head`` comes from the counters
    block and must equal ``ring_total`` mod the capacity (else the counters and the ring disagree)."""
    head, total, cap = struct.unpack("<III", read(where.counters + COUNTERS_RING_HEAD, 4) + read(where.counters + COUNTERS_RING_TOTAL, 4)
                                     + read(where.counters + COUNTERS_RING_CAP, 4))
    if cap == 0:
        raise RingReadError("the emulator build has no frame ring")
    if head != total % cap:
        raise RingReadError(f"the emulator's ring_head {head} does not match its ring_total {total} in a ring of {cap}")
    raw = read(where.ring, cap * FRAME_ENTRY_BYTES)
    if len(raw) != cap * FRAME_ENTRY_BYTES:
        raise RingReadError("the emulator's memory read came back short")
    count = min(total, cap)
    body = b"".join(
        raw[(idx % cap) * FRAME_ENTRY_BYTES : (idx % cap + 1) * FRAME_ENTRY_BYTES] for idx in range(total - count, total)
    )
    head_bytes = _HEAD.pack(KINDS["frames"][0], 1, FRAME_ENTRY_BYTES, count, total, total, cap, zlib.crc32(body) & 0xFFFFFFFF, 0, 0, 0, 0, 0, 0)
    assert len(head_bytes) == DUMP_HEADER_BYTES  # noqa: S101 - layout guard
    return parse_ring_dump(head_bytes + body, "frames")


def _by_script(dump: RingDump) -> dict[int, FrameEntry]:
    return {e.script_frame: e for e in dump.entries if isinstance(e, FrameEntry) and e.script_frame != NO_SCRIPT_FRAME}


def compare_rings(hw: RingDump, emu: RingDump) -> dict[str, Any]:
    """Line the two rings up by script frame index and count per app slot. Never reads a tick."""
    a, b = _by_script(hw), _by_script(emu)
    slots: list[dict[str, Any]] = []
    for slot in range(APP_SLOTS):
        bit = 1 << slot
        equal, differing, one_side = 0, [], 0
        gpu = any(e.gpu_mask & bit for e in (*a.values(), *b.values()))
        if gpu:
            slots.append({"slot": slot, "compared": False, "note": GPU_NOTE})
            continue
        for index in sorted(a.keys() | b.keys()):
            ea, eb = a.get(index), b.get(index)
            if ea is None or eb is None:
                one_side += 1
                continue
            ha = ea.hashes[slot] if ea.slot_mask & bit else None
            hb = eb.hashes[slot] if eb.slot_mask & bit else None
            if ha == hb:
                equal += 1
            else:
                differing.append(index)
        slots.append({
            "slot": slot, "compared": True, "frames_equal": equal, "frames_differing": len(differing),
            "first_differing": differing[:NAMED_DIFFS], "frames_one_side_only": one_side,
        })
    return {
        "slots": slots, "screen_slots": {"slots": [4, 5], "note": GPU_NOTE}, "timing": TIMING_NOTE,
        "frames_console": len(a), "frames_emulator": len(b),
    }


def ring_differences(report: dict[str, Any]) -> list[dict[str, Any]]:
    """The slots of a compare that differ (a difference for the ``differences`` head): hashes differing or frames on one side only."""
    return [
        {"slot": s["slot"], "frames_differing": s["frames_differing"], "first_differing": s["first_differing"],
         "frames_one_side_only": s["frames_one_side_only"]}
        for s in report["slots"] if s["compared"] and (s["frames_differing"] or s["frames_one_side_only"])
    ]
