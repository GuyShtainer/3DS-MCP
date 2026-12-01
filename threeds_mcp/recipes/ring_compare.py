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
    FrameEntry,
    RingDump,
    frame_dump_header,
    parse_ring_dump,
)

NO_SCRIPT_FRAME = 0xFFFFFFFF
APP_SLOTS = 4
NAMED_DIFFS = 5
COUNTERS_RING_HEAD, COUNTERS_RING_TOTAL, COUNTERS_RING_CAP = 0x510, 0x514, 0x520
CAP_MIN, CAP_MAX = 256, 4096  # ABI.md:390: the ring's capacity is a power of two in this range
PLANT_MASK = 0xA5A5A5A5  # testapp ``mcp_kit_slot0``: the plant XORs slot 0's scripted input with this
PLANT_DELTA = zlib.crc32(struct.pack("<I", PLANT_MASK)) ^ zlib.crc32(struct.pack("<I", 0))
"""Slot 0 holds ``crc32`` of the 4 input bytes. CRC-32 is affine, so whatever the input, ``crc(x) ^ crc(x ^ PLANT_MASK)`` is this constant:
a frame where console and emulator differ by exactly it shows the plant, and any other slot 0 difference is a real mismatch."""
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


def ring_prefetch(where: RingWhere) -> tuple[tuple[int, int], ...]:
    """The guest ranges ``read_emulator_ring`` may read, as ``(address, length)``: the counters up to the capacity word and the ring at
    its largest capacity (the real one is read first, so a batch job must fetch the largest and serve the smaller read from it)."""
    return ((where.counters, COUNTERS_RING_CAP + 4), (where.ring, CAP_MAX * FRAME_ENTRY_BYTES))


def read_emulator_ring(read: ReadMemory, where: RingWhere) -> RingDump:
    """Read the emulator's ring through ``read`` and decode it with K9c's ``parse_ring_dump``. ``ring_head`` comes from the counters
    block and must equal ``ring_total`` mod the capacity (else the counters and the ring disagree)."""
    head, total, cap = struct.unpack("<III", read(where.counters + COUNTERS_RING_HEAD, 4) + read(where.counters + COUNTERS_RING_TOTAL, 4)
                                     + read(where.counters + COUNTERS_RING_CAP, 4))
    if cap == 0:
        raise RingReadError("the emulator build has no frame ring")
    if not CAP_MIN <= cap <= CAP_MAX or cap & (cap - 1):
        raise RingReadError(f"the emulator's ring capacity {cap} is not a power of two from {CAP_MIN} to {CAP_MAX}")
    if head != total % cap:
        raise RingReadError(f"the emulator's ring_head {head} does not match its ring_total {total} in a ring of {cap}")
    raw = read(where.ring, cap * FRAME_ENTRY_BYTES)
    if len(raw) != cap * FRAME_ENTRY_BYTES:
        raise RingReadError("the emulator's memory read came back short")
    count = min(total, cap)
    body = b"".join(
        raw[(idx % cap) * FRAME_ENTRY_BYTES : (idx % cap + 1) * FRAME_ENTRY_BYTES] for idx in range(total - count, total)
    )
    head_bytes = frame_dump_header(count, total, total, cap, body)
    assert len(head_bytes) == DUMP_HEADER_BYTES  # noqa: S101 - layout guard
    return parse_ring_dump(head_bytes + body, "frames")


def _by_script(dump: RingDump) -> tuple[dict[int, FrameEntry], int]:
    """The dump's entries by script frame index (the last wins) and how many entries repeated an index (N7: two scripts in one ring)."""
    found: dict[int, FrameEntry] = {}
    repeated = 0
    for e in dump.entries:
        if isinstance(e, FrameEntry) and e.script_frame != NO_SCRIPT_FRAME:
            repeated += e.script_frame in found
            found[e.script_frame] = e
    return found, repeated


def compare_rings(hw: RingDump, emu: RingDump, *, plant: bool = False) -> dict[str, Any]:
    """Line the two rings up by script frame index and count per app slot. Never reads a tick.

    Both sides must hold script frames and share at least one index, else the state is ``not compared`` with the reason (a pass
    needs frames that were compared). Per slot: a frame where neither side wrote the slot is "not written", never equal; a slot
    nobody wrote is ``compared: False``; one side writing it and the other not is a difference. With ``plant`` slot 0 frames that differ
    by exactly ``PLANT_DELTA`` are counted as ``plant_frames_seen`` (the plant, found) and are not differences."""
    (a, rep_a), (b, rep_b) = _by_script(hw), _by_script(emu)
    base: dict[str, Any] = {
        "frames_console": len(a), "frames_emulator": len(b), "dropped_console": hw.dropped, "dropped_emulator": emu.dropped,
        "repeated_script_index_console": rep_a, "repeated_script_index_emulator": rep_b,
    }
    if not a.keys() & b.keys():
        why = f"no script frames in common (console {len(a)}, emulator {len(b)})"
        if not b:
            why += "; the emulator half does not run the K9b script"
        return {"state": "not compared", "why": why, **base}
    slots: list[dict[str, Any]] = []
    for slot in range(APP_SLOTS):
        bit = 1 << slot
        equal, differing, one_side, unwritten, planted = 0, [], 0, 0, 0
        if any(e.gpu_mask & bit for e in (*a.values(), *b.values())):
            slots.append({"slot": slot, "compared": False, "note": GPU_NOTE})
            continue
        for index in sorted(a.keys() | b.keys()):
            ea, eb = a.get(index), b.get(index)
            if ea is None or eb is None:
                one_side += 1
                continue
            wa, wb = bool(ea.slot_mask & bit), bool(eb.slot_mask & bit)
            if not wa and not wb:
                unwritten += 1
            elif wa and wb and ea.hashes[slot] == eb.hashes[slot]:
                equal += 1
            elif plant and slot == 0 and wa and wb and ea.hashes[0] ^ eb.hashes[0] == PLANT_DELTA:
                planted += 1
            else:
                differing.append(index)
        if not equal and not differing and not planted:
            slots.append({"slot": slot, "compared": False, "note": "not written by the app", "frames_not_written": unwritten})
            continue
        slots.append({
            "slot": slot, "compared": True, "frames_equal": equal, "frames_differing": len(differing),
            "first_differing": differing[:NAMED_DIFFS], "frames_one_side_only": one_side, "frames_not_written": unwritten,
            **({"plant_frames_seen": planted} if plant and slot == 0 else {}),
        })
    if plant:
        base["plant_frames_seen"] = next((s.get("plant_frames_seen", 0) for s in slots if s["slot"] == 0), 0)
    return {"state": "compared", "slots": slots, "screen_slots": {"slots": [4, 5], "note": GPU_NOTE}, "timing": TIMING_NOTE, **base}


def ring_differences(report: dict[str, Any]) -> list[dict[str, Any]]:
    """The slots of a compare that differ (a difference for the ``differences`` head): hashes differing or frames on one side only."""
    return [
        {"slot": s["slot"], "frames_differing": s["frames_differing"], "first_differing": s["first_differing"],
         "frames_one_side_only": s["frames_one_side_only"]}
        for s in report["slots"] if s["compared"] and (s["frames_differing"] or s["frames_one_side_only"])
    ]
