"""The SELFTEST 6 timing record decoder (threeds_mcp/link/timing.py) against the core's own bytes.

REAL_* were produced by the real C: the host fakeconsole built from rosalina-mcp/host (MCP_SELFTEST, so the real st_serialize),
started with `--fmt 2`, read through a control connection with SELFTEST 6 (the DATA body; the client's selftest_small cannot
read it yet, see test_end_without_a_count). REAL_FRESH is the first read after boot (no shot yet); REAL_AFTER_SHOTS is the read after
SELFTEST 7 with mask 5 and two SHOTs of both screens. The fake runs a fake clock and has no burst wiring, so its ring is empty and
its held_at_take is 0; HAND_BUILT (from the layout in shot_timing.h) covers a ring, a torn entry and a non-zero held_at_take."""

import struct

import pytest

from threeds_mcp.link import timing

REAL_FRESH = bytes.fromhex("01ff00000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000000")
REAL_AFTER_SHOTS = bytes.fromhex("010005024f170400000000000000000000000000000000004f170400000000000e000000000001000000000000000000000000000046050000000000000000000000000000000000")


def hand_built(*, held: int = 0, entries: list[tuple[int, int, int, int, int, int, int]] | None = None) -> bytes:
    """A record laid out field by field from shot_timing.h (not by the decoder): mode 1 split, mask 9, screens 3."""
    head = bytes([1, 1, 9, 3]) + struct.pack("<I", 5000) + struct.pack("<6I", 1, 2, 3, 4, 5, 6) + struct.pack("<6I", 7, 65536, 8, 9, 10, 288000)
    head += struct.pack("<ii", 0, -1) + struct.pack("<I", held)
    ents = entries or []
    return head + struct.pack("<HH", len(ents), 0) + b"".join(struct.pack("<7I", *e) for e in ents)


def test_real_fresh_record_is_no_shot_yet():
    rec = timing.decode(REAL_FRESH)
    assert (rec.version, rec.mode, rec.mode_name, rec.total_ticks, rec.held_at_take, rec.ring) == (1, 255, "none", 0, 0, ())


def test_real_record_after_two_shots():
    rec = timing.decode(REAL_AFTER_SHOTS)
    assert (rec.version, rec.mode_name, rec.lever_mask, rec.screens) == (1, "whole", 5, 2)
    assert rec.total_ticks == 268111 and rec.phase_ticks["hash"] == 268111 and sum(rec.phase_ticks.values()) == rec.total_ticks
    assert (rec.send_calls, rec.largest_call_bytes, rec.idle_passes, rec.bytes_sent) == (14, 65536, 0, 345600)
    assert (rec.nodelay_code, rec.sndbuf_code, rec.held_at_take, rec.ring) == (0, 0, 0, ())


def test_every_field_at_its_offset():
    rec = timing.decode(hand_built(held=1_501_440))
    assert (rec.mode_name, rec.lever_mask, rec.screens, rec.total_ticks) == ("split", 9, 3, 5000)
    assert list(rec.phase_ticks.items()) == [("arena", 1), ("copy", 2), ("convert", 3), ("encode", 4), ("hash", 5), ("send", 6)]
    assert (rec.send_calls, rec.largest_call_bytes, rec.idle_passes, rec.slept_ms, rec.longest_send_ticks, rec.bytes_sent) == (7, 65536, 8, 9, 10, 288000)
    assert (rec.nodelay_code, rec.sndbuf_code, rec.held_at_take) == (0, -1, 1_501_440)  # the option codes are signed


def test_ring_entries_oldest_first_with_the_torn_bit():
    ents = [(1, 100, 10, 20, 30, 40, 50), (2 | timing.TORN, 200, 11, 21, 31, 41, 51)]
    rec = timing.decode(hand_built(entries=ents))
    assert [(e.seq, e.torn, e.bytes) for e in rec.ring] == [(1, False, 100), (2, True, 200)]
    assert (rec.ring[1].capture, rec.ring[1].convert, rec.ring[1].encode, rec.ring[1].hash, rec.ring[1].send) == (11, 21, 31, 41, 51)


def test_a_full_ring_of_64_decodes():
    rec = timing.decode(hand_built(entries=[(i, i, 0, 0, 0, 0, 0) for i in range(64)]))
    assert len(rec.ring) == 64 and rec.ring[63].seq == 63


@pytest.mark.parametrize("cut", [0, 10, 67, 71])
def test_short_bodies_are_refused(cut):
    with pytest.raises(timing.TimingError):
        timing.decode(hand_built()[:cut])


def test_a_ring_that_is_cut_short_or_too_big_is_refused():
    full = hand_built(entries=[(1, 1, 1, 1, 1, 1, 1)])
    with pytest.raises(timing.TimingError):
        timing.decode(full[:-1])
    with pytest.raises(timing.TimingError):
        timing.decode(full[:68] + struct.pack("<HH", 65, 0))


def test_a_wrong_version_is_refused():
    with pytest.raises(timing.TimingError):
        timing.decode(bytes([2]) + hand_built()[1:])


def test_end_without_a_count(fake):
    """Not a decoder test: the core ends the SELFTEST 6 download with an END that has NO payload, while the client wants 8 or 40
    bytes, so selftest_small(read_data=True) raises on the real C. Marked here so it is fixed on one side (see the hand-back)."""
    from threeds_mcp.link import client as link
    from threeds_mcp.link import frames

    console = fake("--fmt", "2")
    with link.LinkClient("127.0.0.1", console.port, bytes(range(32)), io_timeout=10.0) as c, pytest.raises(link.LinkProtocolError):
        c.selftest_small(frames.SELFTEST_TIMING, 0, read_data=True)
