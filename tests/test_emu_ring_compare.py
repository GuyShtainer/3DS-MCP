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


def slot0_hash(held: int, planted: bool = False) -> int:
    """What the test app hashes into slot 0: crc32 of its 4 input bytes, the plant XORed with 0xA5A5A5A5 (``mcp_kit_slot0``)."""
    return zlib.crc32(struct.pack("<I", held ^ (0xA5A5A5A5 if planted else 0)))


def frames(n: int, *, offset: int = 0, plant_from: int | None = None, gpu: int = 0, bad_held_at: int | None = None) -> list[bytes]:
    out = []
    for i in range(n):
        slot0 = slot0_hash(i * 7 + 1 + (1 if i == bad_held_at else 0), plant_from is not None and i >= plant_from)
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
    ring = res.data["ring_compare"]
    slot0, slot1 = ring["slots"][0], ring["slots"][1]
    assert slot0["plant_frames_seen"] == 15 and ring["plant_frames_seen"] == 15  # S5 b: the constant delta, on the 15 planted frames
    assert slot0["frames_differing"] == 0 and slot0["frames_equal"] == 25  # the plant is not a held mismatch
    assert slot1["frames_differing"] == 0 and slot1["frames_equal"] == 40
    assert res.data["differences"]["ring"] == []
    assert ring["state"] == "compared" and "not judged" in ring["timing"]
    assert harness.closed and harness.reads  # read before the instance closed


async def test_a_plant_no_ring_frame_shows_is_not_ok(tmp_path):  # S4: the chord may have missed the latch
    fn, _ = ring_tool(tmp_path, frames(40), frames(40))
    res = await fn(None, "mini", emu_only={"plant": "1"})
    assert res.cls is ResultClass.REFUSED and res.reason.name == "EMULATOR_UNAVAILABLE" and "plant was not seen" in res.text


async def test_any_other_slot_0_difference_under_a_plant_is_a_real_held_mismatch(tmp_path):
    fn, _ = ring_tool(tmp_path, frames(40, plant_from=0, bad_held_at=12), frames(40))
    res = await fn(None, "mini", emu_only={"plant": "1"})
    assert res.cls is ResultClass.FAILED and "held-input mismatch" in res.text
    assert res.data["ring_compare"]["slots"][0]["first_differing"] == [12]


def test_the_plant_delta_is_the_crc_constant_for_any_held_value():
    from threeds_mcp.recipes.ring_compare import PLANT_DELTA  # noqa: PLC0415

    assert all(slot0_hash(h) ^ slot0_hash(h, True) == PLANT_DELTA for h in (0, 1, 0x8000, 0xFFFFFFFF, 123456789))
    assert PLANT_DELTA == zlib.crc32(b"\xa5" * 4) ^ zlib.crc32(b"\0" * 4)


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


def test_an_unwritten_slot_is_not_written_never_equal():  # B2
    only0 = [entry(i + 1, i, (i + 3, 0, 0, 0, 0, 0), slot_mask=0x01) for i in range(10)]
    out = compare_rings(hw_dump(only0), hw_dump(only0))
    assert out["slots"][0]["frames_equal"] == 10
    for slot in (1, 2, 3):
        assert out["slots"][slot]["compared"] is False and out["slots"][slot]["note"] == "not written by the app", out["slots"][slot]


def test_a_slot_written_on_one_side_only_is_a_difference():  # B2
    a = [entry(i + 1, i, (4, 0, 0, 0, 0, 0), slot_mask=0x01) for i in range(5)]
    b = [entry(i + 1, i, (4, 9, 0, 0, 0, 0), slot_mask=0x03) for i in range(5)]
    row = compare_rings(hw_dump(a), hw_dump(b))["slots"][1]
    assert row["compared"] is True and row["frames_differing"] == 5 and row["frames_equal"] == 0


async def test_no_script_frames_in_common_is_not_compared(tmp_path):  # B2, B3
    no_script = [entry(i + 1, 0xFFFFFFFF, (i, 5, 6, 7, 0, 0)) for i in range(10)]
    fn, _ = ring_tool(tmp_path, no_script, frames(10))
    res = await fn(None, "mini")
    ring = res.data["ring_compare"]
    assert ring["state"] == "not compared" and "no script frames in common (console 10, emulator 0)" in ring["why"]
    assert "does not run the K9b script" in ring["why"]
    assert "ring" not in res.data["differences"] and "ring compare not compared" in res.text


def test_dropped_and_repeated_entries_are_reported():  # N3, N7
    body = frames(6) + [entry(99, 2, (1, 1, 1, 1, 0, 0))]  # script index 2 again
    out = compare_rings(hw_dump(body), hw_dump(frames(6)))
    assert out["repeated_script_index_console"] == 1 and out["repeated_script_index_emulator"] == 0
    assert out["dropped_console"] == 0 and out["dropped_emulator"] == 0
    busy = frames(6) + [entry(0xFFFFFFFF, 7)]  # an entry the app was writing when it was read: dropped, counted
    out = compare_rings(hw_dump(busy), hw_dump(frames(6) + [entry(0xFFFFFFFF, 7)] * 2))
    assert out["dropped_console"] == 1 and out["dropped_emulator"] == 2


def test_a_corrupt_ring_capacity_is_not_read():  # N4
    for cap in (100, 8192, 300):
        h = RingHarness(frames(5))
        bad = bytearray(h.mem[COUNTERS_AT])
        struct.pack_into("<I", bad, 0x520, cap)
        h.mem[COUNTERS_AT] = bytes(bad)
        with pytest.raises(RingReadError, match="power of two"):
            read_emulator_ring(h.read_memory, WHERE)
        assert h.reads == 3  # the three counter reads, never the ring


async def test_a_console_ring_that_does_not_decode_is_not_compared(tmp_path):  # N6
    from threeds_mcp.appprobe.ring import RingMismatch

    def bad(run):
        raise RingMismatch("the frames dump's CRC-32 does not match")

    res = await tool(tmp_path, RingHarness(frames(5)), ring_where=lambda: WHERE, hardware_ring=bad)(None, "mini")
    assert res.cls is ResultClass.OK and res.data["ring_compare"]["state"] == "not compared"
    assert "console ring was not read" in res.data["ring_compare"]["why"]
