"""K13 Part B: the ring compare of ``n3ds_emu_vs_hw`` (KIT-PORT-AMENDMENT A4), with fake rings (no emulator, no console)."""

from __future__ import annotations

import struct
import zlib

import pytest

from tests.test_emu_vs_hw import FakeHarness, tool
from threeds_mcp.appprobe.ring import FRAME_ENTRY_BYTES, RingDump, parse_ring_dump
from threeds_mcp.recipes.ring_compare import RingReadError, RingWhere, compare_rings, read_emulator_ring
from threeds_mcp.server.results import ResultClass

pytestmark = pytest.mark.anyio
CAP, RING_AT, COUNTERS_AT = 256, 0x1000, 0x80000


def entry(frame: int, script: int, hashes=(0, 0, 0, 0, 0, 0), *, slot_mask=0x3F, gpu_mask=0) -> bytes:
    return struct.pack("<IIIHH6I", frame, 0, script, slot_mask, gpu_mask, *hashes)


def hw_dump(entries: list[bytes]) -> RingDump:
    body = b"".join(entries)
    head = struct.pack("<4sIIIIIIIIIQIIQ", b"MCDF", 1, 40, len(entries), len(entries), len(entries), CAP,
                       zlib.crc32(body) & 0xFFFFFFFF, 0, 0, 0, 0, 59, 0)
    return parse_ring_dump(head + body, "frames")


def frames(n: int, *, offset: int = 0, plant_from: int | None = None, gpu: int = 0) -> list[bytes]:
    out = []
    for i in range(n):
        slot0 = (i * 7 + 1) ^ (0xA5A5 if plant_from is not None and i >= plant_from else 0)
        out.append(entry(i + 1 + offset, i, (slot0, 5, 6, 7, 0, 0), gpu_mask=gpu))
    return out


class RingHarness(FakeHarness):
    """A fake whose guest memory holds a frame ring and its counters block."""

    def __init__(self, entries: list[bytes], **kw) -> None:
        super().__init__(**kw)
        ring = bytearray(CAP * FRAME_ENTRY_BYTES)
        for idx, raw in enumerate(entries):
            ring[(idx % CAP) * 40 : (idx % CAP + 1) * 40] = raw
        counters = bytearray(0x800)
        total = len(entries)
        struct.pack_into("<II", counters, 0x510, total % CAP, total)
        struct.pack_into("<I", counters, 0x520, CAP)
        self.mem = {RING_AT: bytes(ring), COUNTERS_AT: bytes(counters)}
        self.reads = 0

    def read_memory(self, address, length):
        self.reads += 1
        for base, data in self.mem.items():
            if base <= address < base + len(data):
                return data[address - base : address - base + length]
        raise ValueError("unmapped")


WHERE = RingWhere(RING_AT, COUNTERS_AT)


def ring_tool(tmp_path, emu_entries, hw_entries, **kw):
    harness = RingHarness(emu_entries)
    fn = tool(tmp_path, harness, ring_where=lambda: WHERE, hardware_ring=lambda run: hw_dump(hw_entries), **kw)
    return fn, harness


async def test_the_plant_is_found_at_the_right_script_frame(tmp_path):
    fn, harness = ring_tool(tmp_path, frames(40, plant_from=25), frames(40))
    res = await fn(None, "mini", emu_only={"plant": "1"})
    assert res.cls is ResultClass.OK, res.text
    slot0, slot1 = res.data["ring_compare"]["slots"][0], res.data["ring_compare"]["slots"][1]
    assert slot0["frames_differing"] == 15 and slot0["first_differing"] == [25, 26, 27, 28, 29] and slot0["frames_equal"] == 25
    assert slot1["frames_differing"] == 0 and slot1["frames_equal"] == 40
    assert res.data["differences"]["ring"] == [{"slot": 0, "frames_differing": 15, "first_differing": [25, 26, 27, 28, 29], "frames_one_side_only": 0}]
    assert res.data["ring_compare"]["state"] == "compared" and "not judged" in res.data["ring_compare"]["timing"]
    assert harness.closed and harness.reads  # read before the instance closed


async def test_a_ring_shifted_one_frame_reads_as_aligned(tmp_path):
    # the emulator's scan counter runs one ahead; the script index lines the frames up, not the count
    fn, _ = ring_tool(tmp_path, frames(30, offset=1), frames(30))
    res = await fn(None, "mini")
    assert res.cls is ResultClass.OK, res.text
    assert all(s["frames_differing"] == 0 and s["frames_one_side_only"] == 0 for s in res.data["ring_compare"]["slots"])
    assert "ring" in res.data["differences"] and res.data["differences"]["ring"] == []


async def test_frames_on_one_side_only_and_gpu_slots_and_screens(tmp_path):
    fn, _ = ring_tool(tmp_path, frames(30, gpu=2), frames(34, gpu=2))
    res = await fn(None, "mini")
    rows = res.data["ring_compare"]["slots"]
    assert rows[1] == {"slot": 1, "compared": False, "note": "GPU output, not compared"}
    assert rows[0]["frames_one_side_only"] == 4 and rows[0]["frames_equal"] == 30
    assert res.data["ring_compare"]["screen_slots"]["slots"] == [4, 5]
    assert res.data["differences"]["ring"][0]["slot"] == 0


async def test_no_locator_is_not_compared_not_passed(tmp_path):
    res = await tool(tmp_path, RingHarness(frames(5)))(None, "mini")
    assert res.cls is ResultClass.OK and res.data["ring_compare"]["state"] == "not compared"
    assert "ring" not in res.data["differences"]


async def test_a_disagreeing_ring_head_is_reported_not_guessed(tmp_path):
    harness = RingHarness(frames(5))
    struct.pack_into("<I", bytearray(harness.mem[COUNTERS_AT]), 0x510, 3)
    bad = bytearray(harness.mem[COUNTERS_AT])
    struct.pack_into("<I", bad, 0x510, 3)
    harness.mem[COUNTERS_AT] = bytes(bad)
    fn = tool(tmp_path, harness, ring_where=lambda: WHERE, hardware_ring=lambda run: hw_dump(frames(5)))
    res = await fn(None, "mini")
    assert res.data["ring_compare"]["state"] == "not compared" and "ring_head" in res.data["ring_compare"]["why"]
    with pytest.raises(RingReadError):
        read_emulator_ring(harness.read_memory, WHERE)


def test_the_wrapped_ring_reads_oldest_first():
    entries = frames(CAP + 10)
    h = RingHarness(entries)
    dump = read_emulator_ring(h.read_memory, WHERE)
    assert dump.count == CAP and dump.entries[0].script_frame == 10 and dump.entries[-1].script_frame == CAP + 9
    assert compare_rings(dump, dump)["frames_emulator"] == CAP
