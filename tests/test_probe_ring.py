"""KIT-PLAN 2.K9c (ABI 1.3): the frame hash ring and the touch log. ``n3ds_probe_ring`` against the fake app on virtual time,
the dump decoder and its drop rule, the v2 script header, and the answer file read through each route's real
``get_probe_answer`` name check."""

from __future__ import annotations

import json
import struct
import zlib
from pathlib import Path

import pytest

from tests.fakes.appprobe import FakeProbeFiles  # noqa: F401 - the fake's reads list is checked below
from tests.test_appprobe_putnew import FOLDER, OWN, RSP, env  # noqa: F401 - the vFile route's socket-level fixture
from tests.test_appprobe_service import Rig, classify
from tests.test_probe_override import _Console, run_tags, script_file
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe import ring
from threeds_mcp.appprobe.abi import ProbeDecodeError
from threeds_mcp.appprobe.tools import build_probe_tools
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

HZ = 268_111_856
PERIOD = HZ // 60


# ---- building dumps (the app's side of the wire) -----------------------------------------------------------------
def frame_entry(frame: int, delta: int = PERIOD, script: int = 0xFFFFFFFF, slots: int = 1, gpu: int = 0) -> bytes:
    return struct.pack("<IIIHH6I", frame, delta, script, slots, gpu, frame * 3 & 0xFFFFFFFF, 0, 0, 0, 0, 0)


def touch_entry(frame: int, rx: int, ry: int, mx: int = 0xFFFF, my: int = 0xFFFF) -> bytes:
    return struct.pack("<IHHHH", frame, rx, ry, mx, my)


def dump(kind: str, entries: list[bytes], *, h0: int | None = None, h1: int | None = None, cap: int = 4096, flags: int = 0,
         ticks_max: int = 0, ticks_sum: int = 0, hash_frames: int = 0, bad_crc: bool = False) -> bytes:
    magic, size = ring.KINDS[kind]
    body = b"".join(entries)
    h0 = len(entries) if h0 is None else h0
    h1 = h0 if h1 is None else h1
    crc = zlib.crc32(body) & 0xFFFFFFFF
    head = struct.pack("<4sIIIIIIIIIQIIQ", magic, 1, size, len(entries), h0, h1, cap, crc ^ (1 if bad_crc else 0), flags,
                       ticks_max, ticks_sum, hash_frames, HZ, 0)
    assert len(head) == ring.DUMP_HEADER_BYTES
    return head + body


def frames600(**kw) -> bytes:
    return dump("frames", [frame_entry(i + 1) for i in range(600)], **kw)


async def read_ring(rig: Rig, kind: str, last: int = 600) -> dict:
    return await rig.service.ring("testapp", rig.effect(), kind, last)


# ---- the decoder and its drop rule -------------------------------------------------------------------------------
def test_a_clean_dump_decodes_in_order() -> None:
    got = ring.parse_ring_dump(frames600(), "frames")
    assert got.count == 600 and got.dropped == 0 and [e.frame for e in got.entries] == list(range(1, 601))
    assert ring.dump_bytes(600, "frames") == 32 + 64 + 600 * 40 and ring.dump_bytes(7, "touches") == 32 + 64 + 84


def test_the_drop_rule_drops_a_busy_entry_and_one_rewritten_during_the_copy() -> None:
    entries = [frame_entry(i + 1) for i in range(10)]
    entries[4] = frame_entry(0xFFFFFFFF)  # being written
    got = ring.parse_ring_dump(dump("frames", entries, h0=1010, h1=1013, cap=1008), "frames")
    # idx = h0 - 10 + i = 1000 + i; the floor is h1 - cap = 5: nothing below it, so only the busy one goes
    assert got.dropped == 1 and len(got.entries) == 9
    got = ring.parse_ring_dump(dump("frames", [frame_entry(i + 1) for i in range(10)], h0=1010, h1=1013, cap=1005), "frames")
    # the floor is 1013 - 1005 = 8 ... below idx 1000 none; now push the floor above the first three entries
    assert got.dropped == 0
    got = ring.parse_ring_dump(dump("frames", [frame_entry(i + 1) for i in range(10)], h0=1010, h1=1013, cap=10), "frames")
    assert got.dropped == 3 and [e.frame for e in got.entries] == list(range(4, 11))  # idx 1000..1002 < 1013 - 10


def test_a_corrupt_dump_is_a_ring_mismatch_and_a_malformed_one_a_decode_error() -> None:
    with pytest.raises(ring.RingMismatch):
        ring.parse_ring_dump(frames600(bad_crc=True), "frames")
    good = frames600()
    for bad in (good[:63], good[:-1], b"MCDT" + good[4:], good[:4] + struct.pack("<I", 2) + good[8:]):
        with pytest.raises(ProbeDecodeError):
            ring.parse_ring_dump(bad, "frames")


def test_the_answer_file_with_a_flipped_byte_is_ring_hash_mismatch_by_the_response_crc() -> None:
    data = bytearray(rq.encode_response(rq.CMD_DUMP_FRAMES, 0, nonce=5, session=1, seq=2, payload=frames600()))
    data[200] ^= 0x40
    with pytest.raises(ProbeDecodeError) as exc:
        rq.decode_response(bytes(data), cmd=rq.CMD_DUMP_FRAMES, session=1, seq=2, nonce=5)
    assert exc.value.reason == "RING_HASH_MISMATCH"
    other = bytearray(rq.encode_response(rq.CMD_STATE, 0, nonce=5, session=1, seq=2, payload=b"abcd"))
    other[-1] ^= 1
    with pytest.raises(ProbeDecodeError) as exc:
        rq.decode_response(bytes(other), cmd=rq.CMD_STATE, session=1, seq=2, nonce=5)
    assert exc.value.reason == "PROBE_BAD_ANSWER"  # only the dumps say ring_hash_mismatch


def test_the_summary_counts_slow_frames_and_the_hash_cost() -> None:
    entries = [frame_entry(1, 0), frame_entry(2), frame_entry(3, 2 * PERIOD + 10), frame_entry(4, 5 * PERIOD), frame_entry(5)]
    got = ring.parse_ring_dump(dump("frames", entries, ticks_max=HZ // 1000 * 6, ticks_sum=HZ // 1000 * 40, hash_frames=10), "frames")
    s = ring.summarize(got)
    assert s["frames_of_two_or_more_periods"] == 2 and s["slow_frames"] == [3, 4]
    assert s["hash_us_max"] == pytest.approx(6000, rel=0.01) and s["hash_us_mean"] == pytest.approx(4000, rel=0.01)
    assert s["screen_slots"] == "off" and "timing_note" not in s
    screens = [frame_entry(i + 1, slots=0x31) for i in range(3)]
    on = ring.summarize(ring.parse_ring_dump(dump("frames", screens, flags=1), "frames"))
    assert on["screen_slots"] == "on" and on["timing_note"] == "slots on: not timing evidence"


def test_a_frame_of_two_periods_that_ends_a_millisecond_early_is_slow() -> None:
    short = 2 * PERIOD - HZ // 1000  # about 1 ms short of two 60 Hz periods, still a frame that missed one
    s = ring.summarize(ring.parse_ring_dump(dump("frames", [frame_entry(1, 0), frame_entry(2, short), frame_entry(3, PERIOD + 50)]), "frames"))
    assert s["slow_frames"] == [2] and s["frames_of_two_or_more_periods"] == 1


def test_the_timing_note_follows_each_entrys_own_slot_mask_not_the_flag_at_read_time() -> None:
    mixed = [frame_entry(1, slots=0x31), frame_entry(2, slots=0x01)]
    off_now = ring.parse_ring_dump(dump("frames", mixed, flags=0), "frames")  # the slots were turned off after frame 1
    assert ring.summarize(off_now)["timing_note"] == "slots on: not timing evidence"
    plain = ring.parse_ring_dump(dump("frames", [frame_entry(1), frame_entry(2)], flags=1), "frames")  # on now, none of these rows hashed one
    assert "timing_note" not in ring.summarize(plain)


@pytest.mark.parametrize("h0,h1", [(2, 5), (9, 8)])
def test_a_header_with_a_head_behind_the_count_or_the_end_before_the_head_is_a_bad_answer(h0: int, h1: int) -> None:
    entries = [frame_entry(i + 1) for i in range(4)]
    with pytest.raises(ProbeDecodeError) as exc:
        ring.parse_ring_dump(dump("frames", entries, h0=h0, h1=h1), "frames")
    assert exc.value.reason == "PROBE_BAD_ANSWER"


def test_touch_summary_gives_the_count_and_the_largest_mapped_distance() -> None:
    entries = [touch_entry(1, 100, 100, 100, 100), touch_entry(2, 110, 100, 113, 104), touch_entry(3, 50, 50), touch_entry(4, 0xFFFF, 0xFFFF)]
    s = ring.summarize(ring.parse_ring_dump(dump("touches", entries), "touches"))
    assert s["touches"] == 4 and s["mapped_entries"] == 2 and s["largest_mapped_distance"] == 5.0


# ---- the request side ---------------------------------------------------------------------------------------------
def test_request_args_of_cmds_10_to_12() -> None:
    for cmd in (rq.CMD_DUMP_FRAMES, rq.CMD_DUMP_TOUCHES):
        rq.encode_request(cmd, nonce=5, session=1, seq=2, arg=0)
        rq.encode_request(cmd, nonce=5, session=1, seq=2, arg=4096)
        with pytest.raises(ValueError):
            rq.encode_request(cmd, nonce=5, session=1, seq=2, arg=4097)
    rq.encode_request(rq.CMD_HASH_SCREENS, nonce=5, session=1, seq=2, arg=1)
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_HASH_SCREENS, nonce=5, session=1, seq=2, arg=2)
    assert all(rq.MIN_MINOR[c] == 3 for c in (10, 11, 12))


def test_script_header_v1_and_v2() -> None:
    frames = [(1, 2, 3, 4, 5)] * 3
    v1, v2 = rq.encode_script(frames), rq.encode_script(frames, start_tick=1 << 40, freeze=True)
    assert len(v1) == 16 + 48 and len(v2) == 32 + 48 and rq.check_script(v1) == rq.check_script(v2) == 3
    assert struct.unpack_from("<I", v2, 12)[0] == zlib.crc32(v2[32:]) & 0xFFFFFFFF
    assert struct.unpack_from("<Q", v2, 16)[0] == 1 << 40 and struct.unpack_from("<II", v2, 24) == (1, 0)
    bad_flags = v2[:24] + struct.pack("<I", 2) + v2[28:]
    bad_reserved = v2[:28] + struct.pack("<I", 1) + v2[32:]
    for bad in (bad_flags, bad_reserved, v2[:-1], v1[:4] + struct.pack("<I", 2) + v1[8:], v2[:4] + struct.pack("<I", 3) + v2[8:]):
        with pytest.raises(ValueError):
            rq.check_script(bad)
    assert len(rq.encode_script([(0, 0, 0, 0, 0)] * 36000, freeze=True)) == 32 + 16 * 36000


# ---- the service against the fake app ----------------------------------------------------------------------------
async def test_a_600_entry_dump_is_read_in_chunks_with_its_numbers(tmp_path) -> None:
    rig = Rig(minor=3)
    rig.files.cap_bytes = 4096  # the file is 24 KB: whole-cap ranged reads
    rig.app.dumps[10] = lambda arg: frames600(flags=0, ticks_max=HZ // 1000, ticks_sum=HZ // 500, hash_frames=4)
    data = await read_ring(rig, "frames", 600)
    assert data["entries_read"] == 600 and data["entries_dropped"] == 0 and data["dropped_in_dump"] == 0
    assert data["screen_slots"] == "off" and data["hash_us_max"] == pytest.approx(1000, rel=0.01)
    assert data["hash_us_mean"] == pytest.approx(500, rel=0.01) and data["frames_of_two_or_more_periods"] == 0
    assert [(c, a) for c, a, _ in rig.app.commands] == [(10, 600)]
    assert sum(1 for n in rig.files.reads if n.startswith("rsp-")) >= 6  # 24,096 bytes in 4,096-byte pieces
    assert run_tags(rig) == []  # the ring commands do not override input


async def test_the_dump_goes_to_the_run_folder_as_jsonl(tmp_path) -> None:
    rig = Rig(minor=3)
    rig.service.run.start("a")
    folder = tmp_path / "run"
    folder.mkdir()
    rig.service.run.current = lambda: type("I", (), {"folder": str(folder)})()  # type: ignore[method-assign]
    rig.app.dumps[10] = lambda arg: dump("frames", [frame_entry(i + 1, slots=0x31 if i < 3 else 1) for i in range(5)], flags=0)
    data = await read_ring(rig, "frames", 5)
    rows = [json.loads(line) for line in Path(data["file"]).read_text().splitlines()]
    assert data["file"].endswith("frames.jsonl") and [r["frame"] for r in rows] == [1, 2, 3, 4, 5]
    assert [("note" in r) for r in rows] == [True, True, True, False, False] and data["timing_note"] == "slots on: not timing evidence"


async def test_touches_give_the_count_and_the_largest_mapped_distance() -> None:
    rig = Rig(minor=3)
    rig.app.dumps[11] = lambda arg: dump("touches", [touch_entry(1, 10, 10, 13, 14), touch_entry(2, 20, 20), touch_entry(3, 0xFFFF, 0xFFFF)])
    data = await read_ring(rig, "touches", 100)
    assert data["touches"] == 3 and data["largest_mapped_distance"] == 5.0 and [c for c, _, _ in rig.app.commands] == [11]


async def test_the_drop_rule_through_the_service() -> None:
    rig = Rig(minor=3)
    entries = [frame_entry(i + 1) for i in range(8)]
    entries[2] = frame_entry(0xFFFFFFFF)
    rig.app.dumps[10] = lambda arg: dump("frames", entries, h0=108, h1=110, cap=104)  # idx 100..107; the floor 110 - 104 = 6 is below all of them: only the busy one goes
    data = await read_ring(rig, "frames", 8)
    assert data["entries_read"] == 7 and data["entries_dropped"] == 1


async def test_a_dump_whose_crc_does_not_match_is_failed_ring_hash_mismatch() -> None:
    rig = Rig(minor=3)
    rig.app.dumps[10] = lambda arg: frames600(bad_crc=True)
    kind, reason, _ = await classify(rig, read_ring(rig, "frames"))
    assert (kind, reason) == ("FAILED", Reason.RING_HASH_MISMATCH)


async def test_an_abi_1_2_app_is_refused_probe_abi_before_any_request_byte(tmp_path) -> None:
    rig = Rig(minor=2)
    await rig.service.status("testapp", rig.effect())  # the hello that settles the minor
    before = len(rig.writes())
    for call in (read_ring(rig, "frames"), read_ring(rig, "touches"), rig.service.hash_screens("testapp", rig.effect(), True),
                 rig.service.script("testapp", rig.effect(), v2_file(tmp_path))):
        kind, reason, _ = await classify(rig, call)
        assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert len(rig.writes()) == before and rig.app.commands == [] and not any(n.startswith("scr-") for n in rig.files.created)


def v2_file(tmp_path) -> str:
    path = tmp_path / "v2.scr"
    path.write_bytes(rq.encode_script([(0, 0, 0, 0, 0)] * 4, start_tick=12345, freeze=True))
    return str(path)


async def test_a_v2_script_goes_to_an_abi_1_3_app_and_a_v1_script_to_a_1_2_app(tmp_path) -> None:
    rig = Rig(minor=3)
    played = await rig.service.script("testapp", rig.effect(), v2_file(tmp_path))
    assert played["frames"] == 4 and rig.app.scripts[0][4:8] == struct.pack("<I", 2)
    old = Rig(minor=2)
    assert (await old.service.script("testapp", old.effect(), script_file(tmp_path, 3)))["frames"] == 3


async def test_hash_screens_answers_status_and_flags() -> None:
    rig = Rig(minor=3)
    on = await rig.service.hash_screens("testapp", rig.effect(), True)
    assert on == {"screen_slots": "on", "hash_flags": 1} and rig.app.screen_slots


async def test_bad_arguments_are_refused_with_zero_packets() -> None:
    rig = Rig(minor=3)
    for kind, last in (("pixels", 5), ("frames", 0), ("frames", 4097), ("frames", True), ("touches", "9")):
        k, reason, _ = await classify(rig, read_ring(rig, kind, last))  # type: ignore[arg-type]
        assert (k, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    assert rig.writes() == []


async def test_the_tool_is_registered_with_its_precheck_and_budget() -> None:
    rig = Rig(minor=3)
    specs, prechecks = build_probe_tools(_Console(rig.cal), rig.service)
    spec = next(s for s in specs if s.name == "n3ds_probe_ring")
    assert spec.needs_gdb is False and spec.requires_flag is None and Reason.RING_HASH_MISMATCH in spec.reasons
    with pytest.raises(Refused):
        prechecks["n3ds_probe_ring"]({"app": "testapp", "kind": "bad"})
    prechecks["n3ds_probe_ring"]({"app": "testapp", "kind": "touches", "last": 10})
    big = spec.budget({"kind": "frames", "last": 4096}).deadline_s
    assert big > spec.budget({"kind": "frames", "last": 1}).deadline_s  # a 160 KiB answer costs more than a small one


# ---- the answer file through each route's real get_probe_answer ---------------------------------------------------
async def read_in_chunks(files, path: str, size: int, **own) -> bytes:
    out = b""
    while len(out) < size:
        out += await files.get_probe_answer(path, offset=len(out), count=min(4096, size - len(out)), **own)
    return out


async def test_vfile_route_reads_the_rsp_dump_in_chunks_and_refuses_a_ring_name(env) -> None:  # noqa: F811
    sd, stub, _rig = env
    payload = frames600()
    stub.files[RSP] = rq.encode_response(rq.CMD_DUMP_FRAMES, 0, nonce=5, session=OWN["session"], seq=OWN["seq"], payload=payload)
    size = await sd.probe_size(RSP, **OWN)
    assert size == 32 + len(payload)
    data = await read_in_chunks(sd, RSP, size, **OWN)
    got = rq.decode_response(data, cmd=rq.CMD_DUMP_FRAMES, session=OWN["session"], seq=OWN["seq"], nonce=5)
    assert ring.parse_ring_dump(got.payload, "frames").count == 600
    ringname = f"{FOLDER}/ring-a1b2c3d4-00000001.bin"
    stub.files[ringname] = data
    for call in (lambda: sd.get_probe_answer(ringname, **OWN), lambda: sd.probe_size(ringname, **OWN)):
        with pytest.raises(Refused) as exc:
            await call()
        assert exc.value.reason is Reason.PATH_POLICY
