"""Lane H1: the probe's memory ABI decoders (PLAN 4.1-4.5, 3.5) against the frozen golden files."""

from __future__ import annotations

import random
import struct
from dataclasses import replace
from pathlib import Path

import pytest

from threeds_mcp.appprobe import abi
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe.abi import ProbeDecodeError, RingHeader

NONCE = 0x5EED1234  # the golden header's boot_nonce

GOLDEN = Path(__file__).resolve().parent.parent / "debugprobe" / "tests" / "golden"


def golden(name: str) -> bytes:
    text = (GOLDEN / name).read_text()
    return bytes.fromhex("".join(text.split()))


def answer(payload: bytes, nonce: int = NONCE, cmd: int = rq.CMD_STATE) -> rq.Response:
    return rq.Response(cmd, 0, nonce, 0xA1B2C3D4, 1, 0, payload)


def poke(data: bytes, off: int, fmt: str, *vals: int) -> bytes:
    buf = bytearray(data)
    struct.pack_into("<" + fmt, buf, off, *vals)
    return bytes(buf)


# --------------------------------------------------------------------------- header


def test_header_golden_fields_and_roundtrip():
    raw = golden("header.hex")
    h = abi.parse_header(raw)
    assert (h.abi_major, h.abi_minor, h.header_bytes) == (1, 0, 0x100)
    assert h.boot_nonce == 0x5EED1234
    assert h.ready and h.frame_capable and h.files_ok
    assert not (h.hushed or h.init_error or h.busy or h.suspended)
    assert (h.poll_ms, h.uptime_ms, h.polls, h.poll_errors) == (250, 123456, 480, 0)
    assert (h.poll_wall_ms_total, h.poll_us_max, h.fs_calls) == (9600, 2100, 1440)
    assert (h.req_session, h.req_seq, h.req_result) == (0xA1B2C3D4, 7, 0)
    assert (h.req_rejected, h.req_expired, h.req_superseded, h.names_overflow) == (1, 0, 2, 0)
    assert h.hush_until_ms == 120000
    assert (h.hush_polls_at_start, h.hush_polls_at_end) == (400, 400)
    assert (h.hush_fs_calls_at_start, h.hush_fs_calls_at_end) == (1200, 1200)
    assert (h.hush_count, h.clock_epoch, h.chunk_us_max) == (1, 0, 3100)
    assert (h.op_us_max, h.frame_copy_us_max, h.hush_started_ms) == (1800, 900, 110000)
    assert h.foreign_files == 0
    assert h.build_id == "0123456789ab+probe" and h.proc8 == "0MCPTEST"
    assert (h.counters_off, h.counters_bytes) == (0x100, 0x800)
    assert (h.pub_off, h.pub_bytes) == (0x900, 0x920)
    assert (h.log_off, h.log_bytes) == (0x1220, 16 + 16384)
    assert h.frame_off == 0x1220 + 16 + 16384 and h.frame_bytes == 32 + 288000
    assert h.pub_ms == 1000 and h.answers_skipped == 0  # the golden header predates the field: its bytes are zero
    assert h.total_bytes == h.frame_off + h.frame_bytes
    assert abi.encode_header(h) == raw
    assert abi.parse_header(raw, expected_total=h.total_bytes) == h


def test_header_field_table_matches_dataclass():
    names = {n for n, _ in abi._HEADER_U32}
    fields = set(abi.Header.__dataclass_fields__)
    assert names | {"abi_major", "abi_minor", "build_id", "proc8"} == fields


def test_header_unknown_major_is_refused():
    raw = poke(golden("header.hex"), 4, "HH", 2, 0)
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_header(raw)
    assert e.value.reason == "PROBE_ABI" and e.value.result_class == "REFUSED"


@pytest.mark.parametrize("mutate", [
    lambda r: b"MCPX" + r[4:],
    lambda r: r[:0x80],
    lambda r: poke(r, 0x08, "I", 0x80),  # header_bytes below 0x100
    lambda r: poke(r, 0x0C, "I", 0x1000),  # total too small for the sections
    lambda r: poke(r, 0xCC, "I", 0x10),  # counters section too small
    lambda r: poke(r, 0xD4, "I", 0x10),
    lambda r: poke(r, 0xDC, "I", 0),
    lambda r: poke(r, 0xC8, "I", 0x10),  # counters overlap the header
    lambda r: poke(r, 0xE4, "I", 0x7FFFFFFF),  # frame beyond the mailbox
])
def test_header_inconsistencies_are_refused(mutate):
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_header(mutate(golden("header.hex")))
    assert e.value.reason == "PROBE_ABI" and e.value.result_class == "REFUSED"


def test_header_total_cross_check():
    raw = golden("header.hex")
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_header(raw, expected_total=1234)
    assert e.value.reason == "PROBE_ABI"


def test_header_frames_compiled_out():
    raw = poke(golden("header.hex"), 0xE0, "II", 0, 0)
    h = abi.parse_header(raw)
    assert (h.frame_off, h.frame_bytes) == (0, 0)


def test_header_newer_minor_reads_known_fields_only():
    raw = bytearray(golden("header.hex"))
    struct.pack_into("<H", raw, 6, 9)  # abi_minor 9
    raw[0xF0:0x100] = b"\xff" * 16  # a newer minor may use the reserved space (0xEC is answers_skipped since ABI 1.0)
    longer = bytes(raw) + b"\xaa" * 64  # and the mailbox bytes after it are not ours to judge
    h = abi.parse_header(longer)
    assert h.abi_minor == 9
    assert replace(h, abi_minor=0) == abi.parse_header(golden("header.hex"))


def test_header_state_bits():
    for name, bit in abi.STATE_BITS.items():
        raw = poke(golden("header.hex"), 0x14, "I", 1 << bit)
        h = abi.parse_header(raw)
        assert [n for n in abi.STATE_BITS if h.has_state(n)] == [name]


def test_header_boot_nonce_zero_is_refused():
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_header(poke(golden("header.hex"), 0x10, "I", 0))
    assert e.value.reason == "PROBE_ABI" and e.value.result_class == "REFUSED"


@pytest.mark.parametrize("mutate", [
    lambda r: poke(r, 0xD0, "I", 0x100),  # pub on top of the counters (the review's probe)
    lambda r: poke(r, 0xD0, "I", 0x200),  # pub inside the counters
    lambda r: poke(r, 0xC8, "I", 0x900),  # counters on top of the pub
    lambda r: poke(r, 0xD8, "I", 0x1000),  # log on top of the pub
    lambda r: poke(r, 0xE0, "I", 0x2000),  # frame inside the log (still within the mailbox)
])
def test_header_overlapping_sections_are_refused(mutate):
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_header(mutate(golden("header.hex")))
    assert e.value.reason == "PROBE_ABI" and e.value.result_class == "REFUSED"
    assert "overlap" in e.value.text or "outside" in e.value.text


def test_header_strings_are_printable_ascii_and_reencode():
    raw = bytearray(golden("header.hex"))
    raw[0x80:0x84] = b"\xffa\x01b"  # non-ASCII and a control byte in build_id
    h = abi.parse_header(bytes(raw))
    assert h.build_id.startswith("?a?b") and h.build_id.isascii()
    assert abi.parse_header(abi.encode_header(h)) == h  # used to raise UnicodeEncodeError in the encoder


# --------------------------------------------------------------------------- counters / pub


def test_counters_golden():
    raw = golden("counters.hex")
    c = abi.parse_counters(raw)
    assert (c.n_counters, c.n_spans, c.frames) == (2, 1, 7380)
    assert (c.frame_us_last, c.frame_us_max, c.max_epoch) == (16650, 49900, 0)
    assert c.hist == (0, 7300, 60, 12, 6, 1, 1)
    assert c.counters == (("frames", 7380), ("edges", 1234))
    assert c.spans == (abi.Span("render", 0x0000000123456789, 7380, 16000),)
    assert abi.encode_counters(c) == raw


def test_counters_limits():
    raw = golden("counters.hex")
    for off, v in ((0, 33), (4, 9)):
        with pytest.raises(ProbeDecodeError) as e:
            abi.parse_counters(poke(raw, off, "I", v))
        assert e.value.reason == "PROBE_BAD_ANSWER"
    with pytest.raises(ProbeDecodeError):
        abi.parse_counters(raw[:0x7FF])


def test_counters_full_tables_roundtrip():
    c = abi.Counters(
        32, 8, 2**40, 1, 2, 3, tuple(range(7)),
        tuple((f"c{i:02d}", 2**63 + i) for i in range(32)),
        tuple(abi.Span(f"s{i}", 2**50 + i, i, i * 3) for i in range(8)),
    )  # fmt: skip
    assert abi.parse_counters(abi.encode_counters(c)) == c


def test_pub_golden_roundtrip():
    raw = golden("pub.hex")
    p = abi.parse_pub(raw)
    assert p.pub_done == p.pub_begin == 42 and p.pub_uptime_ms == 123400
    assert p.header == abi.parse_header(golden("header.hex"))
    assert p.counters == abi.parse_counters(golden("counters.hex"))
    again = abi.encode_pub(
        abi.encode_header(p.header), abi.encode_counters(p.counters),
        pub_done=p.pub_done, pub_uptime_ms=p.pub_uptime_ms,
    )  # fmt: skip
    assert again == raw


def test_pub_bracket_torn():
    raw = golden("pub.hex")
    for torn in (poke(raw, 0x910, "I", 43), poke(raw, 0, "I", 41)):
        with pytest.raises(ProbeDecodeError) as e:
            abi.parse_pub(torn)
        assert e.value.reason == "PROBE_TORN" and e.value.result_class == "FAILED"


def test_pub_short_or_unknown_major():
    raw = golden("pub.hex")
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_pub(raw[:0x900])
    assert e.value.reason == "PROBE_BAD_ANSWER"
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_pub(poke(raw, 0x10 + 4, "HH", 3, 0))
    assert e.value.reason == "PROBE_ABI"


def test_first_publish_in_progress_is_torn_not_an_abi_refusal():
    # pub_done is still 0 and the header copy is half written (the review's m3 probe)
    raw = bytearray(golden("pub.hex"))
    struct.pack_into("<I", raw, 0, 0)
    struct.pack_into("<I", raw, 0x910, 1)
    raw[0x10 + 0x80 :] = bytes(len(raw) - 0x10 - 0x80)  # the rest of the copy not written yet
    raw[0x10 + 8 : 0x10 + 12] = bytes(4)  # header_bytes still 0: "below 0x100" before the fix
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_pub(bytes(raw))
    assert e.value.reason == "PROBE_TORN" and e.value.result_class == "FAILED"
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_pub(bytes(abi.PUB_BYTES))  # all zero
    assert e.value.reason == "PROBE_TORN"


def test_pub_nonce_is_checked_when_given():
    raw = golden("pub.hex")
    assert abi.parse_pub(raw, nonce=NONCE).header.boot_nonce == NONCE
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_pub(raw, nonce=NONCE + 1)
    assert e.value.reason == "PROBE_BAD_ANSWER"


def test_pub_inside_a_file_never_reports_torn():
    torn = poke(golden("pub.hex"), 0x910, "I", 43)
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_pub(torn, files=True)
    assert e.value.reason == "PROBE_BAD_ANSWER" and e.value.result_class == "FAILED"
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_pub(torn)
    assert e.value.reason == "PROBE_TORN"


def test_hello_payload_checks_nonce_bracket_and_size():
    pub = golden("pub.hex")
    p = abi.parse_hello_payload(answer(pub, cmd=rq.CMD_HELLO))
    assert p.pub_done == 42 and p.header.boot_nonce == NONCE
    # response nonce 12345678 against a pub copy with 5eed1234: two nonces from one answer (M2b)
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_hello_payload(answer(pub, nonce=0x12345678, cmd=rq.CMD_HELLO))
    assert e.value.reason == "PROBE_BAD_ANSWER"
    for bad in (poke(pub, 0x910, "I", 43), pub + b"\0", pub[:-1]):
        with pytest.raises(ProbeDecodeError) as e:
            abi.parse_hello_payload(answer(bad, cmd=rq.CMD_HELLO))
        assert e.value.reason == "PROBE_BAD_ANSWER", "a torn copy inside a file is never PROBE_TORN"


# --------------------------------------------------------------------------- log ring

SIZE = 4096  # the smallest ring 4.5 allows


class Ring:
    """A model of the probe's ring writer (4.5)."""

    def __init__(self, size: int, base: int = 0) -> None:
        self.size = size
        self.data = bytearray(size)
        self.base = base  # logical position of the first byte ever written (0 on a real probe)
        self.head = base
        self.lines = 0
        self.dropped = 0
        self.written: list[tuple[int, bytes]] = []  # (start position, line with newline)

    def put(self, line: bytes) -> None:
        assert line.endswith(b"\n") and len(line) <= abi.MAX_LINE
        self.written.append((self.head, line))
        for b in line:
            self.data[self.head & (self.size - 1)] = b
            self.head += 1
        self.lines += 1

    def hdr(self) -> RingHeader:
        return RingHeader(self.head & abi.MASK32, self.size, self.lines, self.dropped)

    def text_since(self, pos: int) -> list[str]:
        return [ln.decode().rstrip("\n") for start, ln in self.written if start >= pos]

    def probe_state(self) -> abi.StatePayload:
        """What the probe puts in a ``state`` answer: the ring rule applied to its own ring (no concurrent writer)."""
        n = min(self.head - self.base, self.size - abi.MAX_LINE)
        log = bytes(self.data[(self.head - n + k) & (self.size - 1)] for k in range(n))
        start = (self.head - n) & abi.MASK32
        if start != 0 and n:  # mcpprobe_ring_snapshot: a partial first line is dropped, up to and including the first newline
            nl = log.find(b"\n")
            cut = n if nl < 0 else nl + 1
            log, start = log[cut:], (start + cut) & abi.MASK32
        return abi.StatePayload(None, start, self.head & abi.MASK32, self.lines, self.dropped, log)  # type: ignore[arg-type]


def test_ring_header_parse_and_checks():
    r = abi.parse_ring_header(abi.encode_ring_header(RingHeader(100, SIZE, 3, 4)), log_bytes=16 + SIZE)
    assert r == RingHeader(100, SIZE, 3, 4)
    for bad in (RingHeader(0, 1000, 0, 0), RingHeader(0, 64, 0, 0), RingHeader(0, 0, 0, 0), RingHeader(0, 2048, 0, 0),
                RingHeader(0, 131072, 0, 0)):
        with pytest.raises(ProbeDecodeError):
            abi.parse_ring_header(abi.encode_ring_header(bad))
    for ok in (4096, 8192, 16384, 65536):
        abi.parse_ring_header(abi.encode_ring_header(RingHeader(0, ok, 0, 0)))
    with pytest.raises(ProbeDecodeError):
        abi.parse_ring_header(abi.encode_ring_header(RingHeader(0, SIZE, 0, 0)), log_bytes=1000)
    with pytest.raises(ProbeDecodeError):
        abi.parse_ring_header(b"\0" * 8)


@pytest.mark.parametrize("size", [0, 1, 160, 512, 1000, 2048, 3000, 4095, 4097, 131072])
def test_ring_window_checks_the_ring_size_itself(size):
    # an unvalidated RingHeader (not from parse_ring_header) must not drive the mask (m5); the data length matches
    # the header, so only the size rule itself can refuse it
    bad = RingHeader(100, size, 0, 0)
    with pytest.raises(ProbeDecodeError) as e:
        abi.ring_window(bad, bad, bytes(size))
    assert e.value.reason == "PROBE_BAD_ANSWER"
    ok = RingHeader(100, SIZE, 0, 0)
    with pytest.raises(ProbeDecodeError):
        abi.ring_window(ok, bad, bytes(SIZE))


def test_log_window_names_its_unit():
    assert "lost_bytes" in abi.LogWindow.__dataclass_fields__ and "lost_to_wrap" not in abi.LogWindow.__dataclass_fields__


def test_ring_window_no_wrap_and_cursor():
    ring = Ring(SIZE)
    for i in range(5):
        ring.put(f"{i * 10} line {i}\n".encode())
    w = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data))
    assert w.lines == tuple(ring.text_since(0)) and w.lost_bytes == 0 and w.dropped == 0 and w.total_lines == 5
    assert w.next_cursor == ring.head
    cursor = w.next_cursor
    ring.put(b"50 later\n")
    w2 = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), cursor)
    assert w2.lines == ("50 later",) and w2.lost_bytes == 0
    w3 = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), w2.next_cursor)
    assert w3.lines == () and w3.next_cursor == ring.head


def test_ring_window_wrap_reports_lost_and_drops_partial_line():
    ring = Ring(SIZE)
    for i in range(250):
        ring.put(f"{i} wrapped line number {i}\n".encode())
    assert ring.head > SIZE
    w = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), 0)
    truth = ring.text_since(0)
    assert w.lines and list(w.lines) == truth[-len(w.lines) :]
    assert w.lines[-1] == truth[-1]
    assert w.lost_bytes > 0
    assert w.lost_bytes + sum(len(s) + 1 for s in w.lines) == ring.head  # every byte is kept or counted lost
    assert w.next_cursor == ring.head
    # the guard band: nothing older than head - size + MAX_LINE is returned
    assert sum(len(s) + 1 for s in w.lines) <= SIZE - abi.MAX_LINE


def test_ring_window_head_wraps_mod_2_32():
    ring = Ring(SIZE, base=0xFFFFFF00)
    for i in range(10):
        ring.put(f"x{i}\n".encode())
        ring.put(b"y" * 40 + b"\n")
    assert ring.head > 2**32
    since = 0xFFFFFF00
    w = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), since)
    assert len(w.lines) == 20 and w.lost_bytes == 0
    assert w.next_cursor == ring.head & abi.MASK32


def test_first_read_with_no_cursor_works_at_any_head_m4():
    # head = 0x80000010 with since=0 raised "cursor is ahead" on every read: a cursor 2**31 behind cannot be told
    # from one ahead. since=None means "the oldest safe byte".
    ring = Ring(SIZE, base=0x80000000)
    for i in range(300):
        ring.put(f"{i} far from zero\n".encode())
    assert ring.head >= 0x80000010
    with pytest.raises(ProbeDecodeError) as e:
        abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), since=0)
    assert e.value.reason == "PROBE_TORN"
    w = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data))
    truth = ring.text_since(0)
    assert w.lines and list(w.lines) == truth[-len(w.lines) :] and w.lost_bytes == 0
    assert w.next_cursor == ring.head & abi.MASK32
    w2 = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), w.next_cursor)  # the cursor works from then on
    assert w2.lines == () and w2.lost_bytes == 0


def test_no_cursor_after_the_u32_head_wrapped_does_not_start_mid_line():
    # head wrapped past 2**32, so it is small again while the ring is full and old; the line count gives it away
    ring = Ring(SIZE, base=0xFFFFF800)
    for i in range(100):
        ring.put(f"{i} wrapped head {'z' * (i % 90)}\n".encode())
    h = ring.hdr()
    assert h.head < SIZE and ring.written[0][0] > 0xFFFF0000
    young = abi.ring_window(replace(h, lines=3), replace(h, lines=3), bytes(ring.data))
    old = abi.ring_window(replace(h, lines=27_000_000), replace(h, lines=27_000_000), bytes(ring.data))
    truth = ring.text_since(0)
    assert list(old.lines) == truth[-len(old.lines) :] and old.lines[0] in truth  # whole lines only
    assert young.lines[0] not in truth  # without the line count, the cut first line of the full ring is returned
    assert old.next_cursor == young.next_cursor == h.head


def test_no_cursor_on_an_unwrapped_ring_returns_everything_and_an_empty_ring_nothing():
    ring = Ring(SIZE)
    assert abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data)).lines == ()
    for i in range(5):
        ring.put(f"{i} a\n".encode())
    w = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data))
    assert w.lines == tuple(ring.text_since(0))


def test_since_must_be_a_u32_or_none():
    ring = Ring(SIZE)
    for bad in (-1, 2**32):
        with pytest.raises(ValueError):
            abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), bad)


@pytest.mark.parametrize("seed", range(40))
def test_ring_window_with_a_writer_active_during_the_read(seed):
    rnd = random.Random(seed)
    size = rnd.choice([4096, 8192, 16384])
    ring = Ring(size)
    for i in range(rnd.randrange(1, 400)):
        ring.put((f"{i} " + "a" * rnd.randrange(0, 150) + "\n").encode())
    first = ring.hdr()
    since = rnd.choice([0, ring.written[rnd.randrange(len(ring.written))][0]])
    for i in range(rnd.randrange(0, 4)):  # lines committed while the data chunks were read
        ring.put((f"w{i} " + "b" * rnd.randrange(0, 150) + "\n").encode())
    second = ring.hdr()
    garbage = rnd.randrange(0, abi.MAX_LINE + 1)  # a line being written past the second head
    for k in range(garbage):
        ring.data[(second.head + k) & (size - 1)] = ord("Z")
    h1 = first.head
    w = abi.ring_window(first, second, bytes(ring.data), since)
    committed = [ln.decode().rstrip("\n") for st, ln in ring.written if st + len(ln) <= h1 and st >= since]
    assert list(w.lines) == committed[len(committed) - len(w.lines) :] if w.lines else True
    # every line that lies wholly inside the safe window and after the cursor is present
    lo = max(since, second.head - (size - abi.MAX_LINE))
    # (a line starting exactly at a window start that is not the cursor is dropped: its start cannot be proven)
    must = [
        ln.decode().rstrip("\n") for st, ln in ring.written
        if (st > lo or (st == lo and lo == since)) and st + len(ln) <= h1
    ]  # fmt: skip
    assert set(must) <= set(w.lines)
    assert all("Z" not in ln for ln in w.lines)
    assert w.next_cursor == h1
    assert w.lost_bytes + sum(len(x) + 1 for x in w.lines) == h1 - since  # every byte since the cursor: kept or lost


def test_ring_window_edge_cases():
    ring = Ring(SIZE)
    ring.put(b"hello\n")
    ok = ring.hdr()
    with pytest.raises(ProbeDecodeError) as e:
        abi.ring_window(RingHeader(100, SIZE, 0, 0), RingHeader(50, SIZE, 0, 0), bytes(SIZE))
    assert e.value.reason == "PROBE_TORN"
    with pytest.raises(ProbeDecodeError) as e:
        abi.ring_window(ok, ok, bytes(SIZE), since=ok.head + 5)  # cursor ahead of the head
    assert e.value.reason == "PROBE_TORN"
    with pytest.raises(ProbeDecodeError):
        abi.ring_window(ok, replace(ok, size=8192), bytes(SIZE))
    with pytest.raises(ProbeDecodeError):
        abi.ring_window(ok, ok, bytes(100))
    # the writer advanced a whole ring while we read: nothing is safe, nothing is returned, it is all lost
    far = replace(ok, head=ok.head + 50000)
    w = abi.ring_window(ok, far, bytes(SIZE), 0)
    assert w.lines == () and w.lost_bytes == ok.head and w.next_cursor == ok.head


def test_ring_window_sanitises_and_holds_back_a_partial_tail():
    ring = Ring(SIZE)
    ring.put(b"ok\n")
    ring.data[1] = 0x01  # a non-printable byte inside a committed line
    # a trailing partial line (the writer is not expected to commit one) is left for the next read
    for b in b"par":
        ring.data[ring.head & (SIZE - 1)] = b
        ring.head += 1
    w = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data))
    assert w.lines == ("o?",) and w.next_cursor == 3


# --------------------------------------------------------------------------- the state payload and its cursor rule


def state_body(log: bytes, from_pos: int = 100, to_pos: int | None = None, lines: int = 3, dropped: int = 7,
               pub: bytes | None = None) -> bytes:
    to = (from_pos + len(log)) & abi.MASK32 if to_pos is None else to_pos
    return (pub or golden("pub.hex")) + struct.pack("<IIII", from_pos, to, lines, dropped) + log


def test_state_payload_and_log_lines():
    log = b"1 first\n2 second\n3 partial"
    sp = abi.parse_state_payload(answer(state_body(log)))
    assert sp.pub.pub_done == 42 and (sp.from_pos, sp.to_pos, sp.lines, sp.dropped) == (100, 100 + len(log), 3, 7)
    assert sp.log == log
    assert abi.log_lines(sp.log) == ("1 first", "2 second")
    assert abi.log_lines(b"") == () and abi.log_lines(b"no newline") == ()
    with pytest.raises(ProbeDecodeError):
        abi.parse_state_payload(answer(golden("pub.hex") + b"\0" * 15))


def test_state_window_must_match_its_log_bytes():
    # from=100, to=5000 with two log bytes: the cursor would drop or repeat lines (the review's M3 probe)
    for bad in (state_body(b"a\n", 100, 5000), state_body(b"a\n", 100, 101), state_body(b"", 100, 101), state_body(b"a\n", 100, 99)):
        with pytest.raises(ProbeDecodeError) as e:
            abi.parse_state_payload(answer(bad))
        assert e.value.reason == "PROBE_BAD_ANSWER"
    # the window arithmetic is mod 2**32
    sp = abi.parse_state_payload(answer(state_body(b"abc\n", 0xFFFFFFFE, 2)))
    assert sp.log == b"abc\n" and sp.to_pos == 2
    abi.parse_state_payload(answer(state_body(b"", 5, 5)))


def test_state_payload_pub_nonce_must_equal_the_answers():
    body = state_body(b"x\n")
    assert abi.parse_state_payload(answer(body)).pub.header.boot_nonce == NONCE
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_state_payload(answer(body, nonce=0x12345678))
    assert e.value.reason == "PROBE_BAD_ANSWER"


def test_state_payload_torn_pub_in_a_file_is_bad_answer():
    body = state_body(b"x\n", pub=poke(golden("pub.hex"), 0x910, "I", 43))
    with pytest.raises(ProbeDecodeError) as e:
        abi.parse_state_payload(answer(body))
    assert e.value.reason == "PROBE_BAD_ANSWER"


def _sp(log: bytes, from_pos: int, lines: int = 0, dropped: int = 0) -> abi.StatePayload:
    return abi.parse_state_payload(answer(state_body(log, from_pos, None, lines, dropped)))


def test_state_window_cursor_inside_behind_ahead_and_none():
    sp = _sp(b"aa\nbb\ncc\npart", 100, lines=9, dropped=2)  # logical 100..113, a partial tail "part"
    w = abi.state_window(sp, 100)  # at the window start: nothing lost, nothing cut
    assert (w.lines, w.lost_bytes, w.next_cursor, w.dropped, w.total_lines) == (("aa", "bb", "cc"), 0, 109, 2, 9)
    w = abi.state_window(sp, 103)  # inside: skip what the server already has
    assert (w.lines, w.lost_bytes, w.next_cursor) == (("bb", "cc"), 0, 109)
    w = abi.state_window(sp, 109)  # at the partial tail
    assert (w.lines, w.lost_bytes, w.next_cursor) == ((), 0, 109)
    w = abi.state_window(sp, 113)  # at the head: the partial tail is behind the cursor, hold it back
    assert (w.lines, w.lost_bytes, w.next_cursor) == ((), 0, 113)
    # behind: 10 bytes are gone and `from` is a line start (ABI.md), so the first line "aa" is KEPT, not cut again
    w = abi.state_window(sp, 90)
    assert (w.lines, w.lost_bytes, w.next_cursor) == (("aa", "bb", "cc"), 10, 109)
    w = abi.state_window(sp, None)  # no cursor: everything from `from`, nothing cut, nothing lost
    assert (w.lines, w.lost_bytes) == (("aa", "bb", "cc"), 0)
    with pytest.raises(ProbeDecodeError) as e:
        abi.state_window(sp, 114)
    assert e.value.reason == "PROBE_TORN"
    with pytest.raises(ValueError):
        abi.state_window(sp, -1)


def test_state_window_never_cuts_the_first_line_whatever_the_cursor():
    """D pins `from` = 0 or a line start (ABI.md): a nonzero `from` with a whole first line must come through intact."""
    sp = _sp(b"first line\nsecond\n", 5000)
    for since in (None, 5000, 4000, 0xFFFFFF00):
        w = abi.state_window(sp, since)
        assert w.lines == ("first line", "second"), since
    assert abi.state_window(sp, 4000).lost_bytes == 1000 and abi.state_window(sp, None).lost_bytes == 0


def test_state_window_cursor_behind_still_counts_every_missed_byte_as_lost():
    sp = _sp(b"aa\nbb\n", 100)
    w = abi.state_window(sp, 40)
    assert w.lost_bytes == 60 and w.lines == ("aa", "bb") and w.next_cursor == 106


def test_state_window_wraps_mod_2_32():
    sp = _sp(b"aa\nbb\n", 0xFFFFFFFD)  # to = 3
    assert abi.state_window(sp, 0xFFFFFFFD).lines == ("aa", "bb")
    w = abi.state_window(sp, 0)  # inside the window across the wrap
    assert w.lines == ("bb",) and w.next_cursor == 3 and w.lost_bytes == 0
    w = abi.state_window(sp, 0xFFFFFFF0)  # 13 bytes before the window; the whole first line is kept
    assert w.lost_bytes == 13 and w.lines == ("aa", "bb")


def _equal_windows(ring: Ring, since: int | None) -> None:
    a = abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), since)
    b = abi.state_window(ring.probe_state(), since)
    assert (a.lines, a.next_cursor, a.lost_bytes, a.dropped, a.total_lines) == (
        b.lines, b.next_cursor, b.lost_bytes, b.dropped, b.total_lines), (since, ring.head)


@pytest.mark.parametrize("seed", range(60))
def test_one_ring_model_gives_the_memory_and_files_sources_the_same_window(seed):
    rnd = random.Random(1000 + seed)
    size = rnd.choice([4096, 8192])
    base = rnd.choice([0, 0, 0xFFFFF000, 0x7FFFF000])
    ring = Ring(size, base)
    for i in range(rnd.randrange(0, 260)):
        ring.put((f"{i} " + "q" * rnd.randrange(0, 150) + "\n").encode())
    # a ring whose head started at ``base`` has committed at least base / MAX_LINE lines (a real probe's counter)
    ring.dropped, ring.lines = rnd.randrange(50), ring.lines + rnd.randrange(3) + base // abi.MAX_LINE
    wrapped = ring.head - base >= size - abi.MAX_LINE
    if base == 0 or wrapped:  # a non-zero base with a half-empty ring is not a state a real probe can be in
        _equal_windows(ring, None)
    starts = [st & abi.MASK32 for st, _ in ring.written]
    cursors = [ring.head & abi.MASK32, base & abi.MASK32]
    cursors += [rnd.choice(starts) for _ in range(6)] if starts else []
    for since in cursors:
        if _s32_ok(ring.head, since) and (base == 0 or wrapped):
            _equal_windows(ring, since)
    with pytest.raises(ProbeDecodeError):  # a cursor ahead of the head raises the same way on both sources
        abi.ring_window(ring.hdr(), ring.hdr(), bytes(ring.data), (ring.head + 1) & abi.MASK32)
    with pytest.raises(ProbeDecodeError):
        abi.state_window(ring.probe_state(), (ring.head + 1) & abi.MASK32)


def _s32_ok(head: int, since: int) -> bool:
    return ((head - since) & abi.MASK32) < 2**31


# --------------------------------------------------------------------------- fuzz (hypothesis is not a dependency)
# Every decoder that accepts an input must encode its result back to that input (in every byte the format
# defines): a lenient acceptance (trailing bytes, a nonzero pad, a mismatched echo) then fails here.


def _mutants(rnd: random.Random, base: bytes, n: int):
    for _ in range(n):
        b = bytearray(base)
        for _ in range(rnd.randrange(1, 6)):
            b[rnd.randrange(len(b))] = rnd.randrange(256)
        cut = rnd.choice([len(b)] * 3 + [rnd.randrange(len(b) + 1)])
        yield bytes(b[:cut])
    for _ in range(n // 4):
        yield rnd.randbytes(rnd.randrange(0, 300))


def _fuzz(rnd, fn, base, n=800):
    """Yield (input, result) for every mutant ``fn`` accepts; anything but ProbeDecodeError escaping fails."""
    accepted = 0
    for data in _mutants(rnd, base, n):
        try:
            res = fn(data)
        except ProbeDecodeError:
            continue
        accepted += 1
        yield data, res
    assert accepted > 20, f"fuzz of {fn} accepted only {accepted}"


def test_fuzz_header_roundtrip():
    rnd = random.Random(0x3D5)
    for data, h in _fuzz(rnd, abi.parse_header, golden("header.hex")):
        enc = abi.encode_header(h)
        assert abi.parse_header(enc) == h
        assert enc[:0x80] == data[:0x80] and enc[0xC8:0xEC] == data[0xC8:0xEC]  # every defined numeric byte
        assert h.boot_nonce != 0 and h.build_id.isascii() and h.proc8.isascii()


def test_fuzz_counters_roundtrip():
    rnd = random.Random(0x3D6)
    for data, c in _fuzz(rnd, abi.parse_counters, golden("counters.hex")):
        enc = abi.encode_counters(c)
        assert abi.parse_counters(enc) == c
        assert enc[:0x38] == data[:0x38]
        assert c.n_counters <= abi.MAX_COUNTERS and c.n_spans <= abi.MAX_SPANS


def test_fuzz_pub_roundtrip():
    rnd = random.Random(0x3D7)
    for data, p in _fuzz(rnd, abi.parse_pub, golden("pub.hex")):
        assert p.pub_done == p.pub_begin and p.pub_done != 0
        assert p.header.boot_nonce != 0
        if (p.header.header_bytes, p.header.counters_bytes, p.header.pub_bytes) == (0x100, 0x800, abi.PUB_BYTES):
            again = abi.encode_pub(
                abi.encode_header(p.header), abi.encode_counters(p.counters),
                pub_done=p.pub_done, pub_uptime_ms=p.pub_uptime_ms,
            )  # fmt: skip
            assert abi.parse_pub(again) == p
            assert again[:8] == data[:8] and again[0x910:0x914] == data[0x910:0x914]


def test_fuzz_hello_and_state_payloads_roundtrip():
    rnd = random.Random(0x3D8)
    for data, p in _fuzz(rnd, lambda d: abi.parse_hello_payload(answer(d, cmd=rq.CMD_HELLO)), golden("pub.hex")):
        assert len(data) == p.header.pub_bytes and p.header.boot_nonce == NONCE
    base = state_body(b"1 a\n2 b\n3 c\n")
    for data, sp in _fuzz(rnd, lambda d: abi.parse_state_payload(answer(d)), base):
        assert sp.pub.header.boot_nonce == NONCE
        assert (sp.to_pos - sp.from_pos) & abi.MASK32 == len(sp.log)
        off = sp.pub.header.pub_bytes
        assert data[off:] == struct.pack("<IIII", sp.from_pos, sp.to_pos, sp.lines, sp.dropped) + sp.log


def test_fuzz_ring_header_roundtrip():
    rnd = random.Random(0x3D9)
    ring = Ring(SIZE)
    for i in range(30):
        ring.put(f"{i} fuzz\n".encode())
    for data, r in _fuzz(rnd, abi.parse_ring_header, abi.encode_ring_header(ring.hdr())):
        assert abi.encode_ring_header(r) == data[:16]
        assert r.size & (r.size - 1) == 0 and 4096 <= r.size <= 65536
    assert list(_fuzz(rnd, abi.log_lines, b"1 a\n2 b\n"))  # log_lines never raises at all


def test_fuzz_ring_window_invariants():
    rnd = random.Random(0x3DA)
    for _ in range(1500):
        size = rnd.choice([4096, 8192, 3000, 0, 100])
        h1 = RingHeader(rnd.getrandbits(32), size, 0, 0)
        h2 = RingHeader(rnd.choice([h1.head, h1.head + rnd.randrange(2000), rnd.getrandbits(32)]), size, 5, 6)
        data = rnd.randbytes(rnd.choice([size, size, 10, 512]))
        since = rnd.choice([None, 0, h1.head, (h1.head - rnd.randrange(3 * 4096)) & abi.MASK32, rnd.getrandbits(32)])
        try:
            w = abi.ring_window(h1, h2, data, since)
        except ProbeDecodeError:
            continue
        kept = sum(len(x) + 1 for x in w.lines)
        tail = (h1.head - w.next_cursor) & abi.MASK32
        assert all(x.isascii() and x.isprintable() for x in w.lines)  # no newline, no control byte survives
        assert (w.dropped, w.total_lines) == (6, 5)
        assert tail < size and kept + tail <= size - abi.MAX_LINE
        if since is not None:
            # bytes are conserved: every byte between the cursor and the head is kept, held back, or counted lost
            assert w.lost_bytes + kept + tail == (h1.head - since) & abi.MASK32
        else:
            assert w.lost_bytes == 0


# --------------------------------------------------------------------------- answers_skipped (0x0EC, ABI 1.0)
def test_answers_skipped_sits_at_0xEC_and_round_trips_a_nonzero_value():
    raw = poke(golden("header.hex"), 0xEC, "I", 41)
    h = abi.parse_header(raw)
    assert h.answers_skipped == 41 and (h.abi_major, h.abi_minor) == (1, 0)
    assert abi.encode_header(h) == raw
    assert ("answers_skipped", 0xEC) in abi._HEADER_U32
    # the golden header is unchanged by the field: encoding it back gives the golden bytes (checked above as well)
    golden_header = abi.parse_header(golden("header.hex"))
    assert golden_header.answers_skipped == 0 and abi.encode_header(golden_header) == golden("header.hex")


def test_answers_skipped_is_in_the_pub_copy_and_the_status_summary():
    from threeds_mcp.appprobe.service import summarise_header

    pub = poke(golden("pub.hex"), abi.PUB_HEADER_OFF + 0xEC, "I", 3)
    parsed = abi.parse_pub(pub)
    assert parsed.header.answers_skipped == 3
    assert summarise_header(parsed.header)["answers_skipped"] == 3


# --------------------------------------------------------------------------- ABI 1.1 v2 counters (KIT-PLAN 2.K9a)


def _v2_block() -> bytes:
    buf = bytearray(abi.COUNTERS_BYTES)
    struct.pack_into("<II", buf, 0, 0, 0)
    struct.pack_into("<I", buf, 0x440, 0x7F)
    struct.pack_into("<4Q", buf, 0x448, 11, 22, 33, 0)
    struct.pack_into("<Q", buf, 0x468, 99)
    struct.pack_into("<3I", buf, 0x470, 1, 2, 3)
    struct.pack_into("<III", buf, 0x47C, 4, 5, 6)  # linear_free, heap_high_water, ndsp_queued
    struct.pack_into("<II", buf, 0x488, 7, 8)  # ndsp_late, ndsp_dry
    struct.pack_into("<HH", buf, 0x490, 9, 10)
    struct.pack_into("<II", buf, 0x494, 11, 12)
    struct.pack_into("<I", buf, 0x49C, 13)
    struct.pack_into("<II", buf, 0x4A0, 14, 15)
    buf[0x4A8:0x4AB] = bytes([1, 1, 1])
    struct.pack_into("<I", buf, 0x4AC, 16)
    buf[0x4B0:0x4B6] = b"hello\0"
    buf[0x4D0 + 3] = 1
    buf[0x4D0 + 4] = 2
    return bytes(buf)


def test_v2_counters_decode_every_field() -> None:
    c = abi.parse_counters(_v2_block(), 1)
    assert c.v2_present == 0x7F
    assert c.idle_ticks == (11, 22, 33, 0) and c.idle_since_ticks == 99
    assert c.mem_free == (1, 2, 3) and (c.linear_free, c.heap_high_water, c.vram_free) == (4, 5, 13)
    assert (c.ndsp_queued, c.ndsp_late, c.ndsp_dry, c.ndsp_peak_last, c.ndsp_peak_max) == (6, 7, 8, 9, 10)
    assert (c.gpu_us_last, c.gpu_us_max, c.gpu_hang_count, c.gpu_hang_frame) == (11, 12, 14, 15)
    assert (c.clock_mode, c.l2_on, c.core2_claimed, c.step_seq, c.step_name) == (1, 1, 1, 16, "hello")
    assert c.selftest is not None and c.selftest[3:5] == (1, 2) and len(c.selftest) == 32
    assert abi.encode_counters(c) == _v2_block()  # the encoder is the decoder's inverse


def test_v2_absent_groups_and_old_minor_are_none() -> None:
    v1 = abi.parse_counters(golden("counters.hex"))
    assert v1.v2_present is None and v1.idle_ticks is None and v1.step_name is None and v1.selftest is None
    # a minor-1 mailbox that never set a group: the bits say absent, the bytes are not read
    blk = bytearray(_v2_block())
    struct.pack_into("<I", blk, 0x440, 1 << 4)  # clock only
    c = abi.parse_counters(bytes(blk), 1)
    assert c.clock_mode == 1 and c.idle_ticks is None and c.mem_free is None and c.step_name is None
    # a minor-0 reader ignores the same bytes
    assert abi.parse_counters(bytes(blk), 0).clock_mode is None
    # the golden counters still decode the same at minor 1 (its v2_present word is 0)
    g = abi.parse_counters(golden("counters.hex"), 1)
    assert g.v2_present == 0 and g.clock_mode is None and g.frames == v1.frames


def test_v2_idle_request_allows_only_0_and_1() -> None:
    base = dict(nonce=NONCE, session=1, seq=1)
    assert rq.CMD_NAMES[rq.CMD_IDLE] == "idle"
    rq.validate_request(rq.Request(cmd=rq.CMD_IDLE, arg=1, **base))
    rq.validate_request(rq.Request(cmd=rq.CMD_IDLE, arg=0, **base))
    with pytest.raises(ValueError):
        rq.validate_request(rq.Request(cmd=rq.CMD_IDLE, arg=2, **base))


# --------------------------------------------------------------------------- K9a fix pass: S6 (production decode paths) and S2 (idle share)


def _pub_at_minor(minor: int, block: bytes, uptime_ms: int = 1000) -> bytes:
    hdr = bytearray(golden("header.hex"))
    struct.pack_into("<H", hdr, 6, minor)
    return abi.encode_pub(bytes(hdr), block, pub_done=2, pub_uptime_ms=uptime_ms)


def test_parse_pub_passes_the_header_minor_to_the_counters_decode_s6() -> None:
    """parse_pub must hand header.abi_minor on: a minor-1 pub shows the v2 block, a minor-0 pub of the same bytes does not."""
    p1 = abi.parse_pub(_pub_at_minor(1, _v2_block()))
    assert p1.counters.clock_mode == 1 and p1.counters.idle_ticks == (11, 22, 33, 0)
    p0 = abi.parse_pub(_pub_at_minor(0, _v2_block()))
    assert p0.counters.clock_mode is None and p0.counters.v2_present is None


def test_summary_has_v2_keys_and_none_on_minor_0_s6() -> None:
    from threeds_mcp.appprobe.service import summarise_counters

    p1 = abi.parse_pub(_pub_at_minor(1, _v2_block()))
    s1 = summarise_counters(p1.counters, p1.header, p1.pub_uptime_ms)
    assert s1["clock_mode"] == 1 and s1["step_name"] == "hello" and s1["mem_free"] == (1, 2, 3)
    p0 = abi.parse_pub(_pub_at_minor(0, _v2_block()))
    s0 = summarise_counters(p0.counters, p0.header, p0.pub_uptime_ms)
    for key in ("clock_mode", "step_name", "mem_free", "idle_ticks", "idle_permille", "gpu_hang_count"):
        assert key in s0 and s0[key] is None


def test_summary_idle_permille_is_per_core_over_the_window_since_probe_start_s2() -> None:
    from threeds_mcp.appprobe.service import TICKS_PER_MS, summarise_counters

    blk = bytearray(_v2_block())
    since = 200 * TICKS_PER_MS  # counting started 200 ms into the run
    struct.pack_into("<Q", blk, 0x468, int(since))
    struct.pack_into("<4Q", blk, 0x448, int(400 * TICKS_PER_MS), int(100 * TICKS_PER_MS), 0, int(900 * TICKS_PER_MS))
    p = abi.parse_pub(_pub_at_minor(1, bytes(blk), uptime_ms=1000))  # window = 800 ms
    out = summarise_counters(p.counters, p.header, p.pub_uptime_ms)
    assert out["idle_permille"] == (500, 125, 0, 1000)  # core 3's 900 ms is clamped to the window
    # an empty window (the counting started at the snapshot) has no share
    struct.pack_into("<Q", blk, 0x468, int(1000 * TICKS_PER_MS))
    p = abi.parse_pub(_pub_at_minor(1, bytes(blk), uptime_ms=1000))
    assert summarise_counters(p.counters, p.header, p.pub_uptime_ms)["idle_permille"] is None


def test_summary_step_name_is_none_while_step_seq_is_odd_o7() -> None:
    from threeds_mcp.appprobe.service import summarise_counters

    for seq, expect in ((2, "hello"), (3, None)):
        blk = bytearray(_v2_block())
        struct.pack_into("<I", blk, 0x4AC, seq)
        p = abi.parse_pub(_pub_at_minor(1, bytes(blk)))
        assert summarise_counters(p.counters, p.header, p.pub_uptime_ms)["step_name"] == expect


# --------------------------------------------------------------------------- SW-2a (mcp-336): ABI 1.4 sound-tap fields at 0x548


def _snd_block(group_bit: bool = True) -> bytes:
    buf = bytearray(abi.COUNTERS_BYTES)
    struct.pack_into("<I", buf, 0x440, (1 << 9) if group_bit else 0)
    struct.pack_into("<I", buf, 0x548, 0b101)
    struct.pack_into("<II", buf, 0x54C, 12, 3)
    struct.pack_into("<II", buf, 0x554, 1, 2)
    struct.pack_into("<I", buf, 0x55C, 13)
    struct.pack_into("<Q", buf, 0x560, 0x100000002)
    return bytes(buf)


def test_abi14_sound_tap_fields_decode_at_minor_4_and_encode_back():
    c = abi.parse_counters(_snd_block(), 4)
    assert (c.snd_state, c.snd_chunks_written, c.snd_chunks_dropped) == (5, 12, 3)
    assert (c.snd_ring_overruns, c.snd_stops, c.snd_seq_next, c.snd_frames) == (1, 2, 13, 0x100000002)
    assert abi.encode_counters(c) == _snd_block()


def test_abi13_and_clear_group_bit_give_none_for_the_sound_tap():
    for c in (abi.parse_counters(_snd_block(), 3), abi.parse_counters(_snd_block(False), 4)):
        assert c.snd_state is None and c.snd_chunks_written is None and c.snd_frames is None
