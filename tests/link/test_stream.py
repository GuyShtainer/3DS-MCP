"""M8c part A: the live screen on the Mac against the real console core (the ``fakeconsole`` host tool with its stream
switches). The fake serves one connection at a time, so each test holds only the stream role."""

import socket
import struct
import time

import pytest

from tests.link._shared import KEY
from tests.link.scripted import ScriptedConsole
from tests.link.test_shot import expected_picture
from threeds_mcp.link import frames, jpegdec
from threeds_mcp.link.client import Clock, LinkTarget, ResultKind
from threeds_mcp.link.stream import STALE_S, StreamSession, decode_stop_detail, parse_record


def session(fake, **kw) -> StreamSession:
    return StreamSession(LinkTarget("127.0.0.1", KEY, fake.port), **kw)


def wait_until(check, seconds=8.0):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if check():
            return True
        time.sleep(0.02)
    return False


class HandClock(Clock):
    """Moves only when the test says so; socket waits stay real."""

    t = 100.0

    def now(self) -> float:
        return self.t


def test_start_gives_a_real_frame_that_decodes_to_the_fakes_picture(fake):
    fk = fake("--stream", "--stream-still", "0", "--fmt", "2")
    s = session(fk)
    try:
        assert s.start(frames.SCREEN_TOP, quality=3).kind is ResultKind.OK
        result = s.screen()
        assert result.kind is ResultKind.OK, result
        pic = result.value.pixels["top"]
        assert (pic.width, pic.height) == (400, 240)
        want = expected_picture(0, 2, 400)
        err = sum(abs(a - b) for a, b in zip(pic.rgb, want, strict=True)) / len(want)
        assert err < 20, err  # the pattern has sawtooth edges; this catches rotation or colour mistakes
        assert result.value.age_s < 2.0
        assert s.counts["real"] >= 1
    finally:
        assert s.stop().kind is ResultKind.OK
    assert s.state == "idle"
    assert s.screen().code == "no_stream"


def test_second_start_is_refused_and_nothing_is_sent(fake):
    fk = fake("--stream")
    s = session(fk)
    try:
        assert s.start().kind is ResultKind.OK
        again = s.start()
        assert (again.kind, again.code, again.proof) == (ResultKind.REFUSED, "already_running", "nothing_sent")
    finally:
        s.stop()


def test_bad_arguments_are_refused(fake):
    s = session(fake("--stream"))
    for kw in ({"screens": 0}, {"screens": 4}, {"quality": 4}, {"scale": 3}, {"pin": 1}):
        assert s.start(**kw).code == "bad_argument", kw


def test_a_still_picture_gives_same_records_and_stays_fresh(fake):
    fk = fake("--stream", "--stream-still", "0")
    s = session(fk)
    try:
        s.start()
        assert wait_until(lambda: s.counts["same"] >= 2)
        kinds = [r.kind for r in s.records()]
        assert kinds[0] == "real" and "same" in kinds
        same = next(r for r in s.records() if r.kind == "same")
        assert same.jpegs == () and same.ref_seq >= 0 and same.tick > 0
        assert s.screen().kind is ResultKind.OK  # kept fresh by the same records
    finally:
        s.stop()


def test_stale_frame_when_nothing_arrives_within_the_limit(fake):
    fk = fake("--stream", "--stream-stall-after", "1", "--stream-stall-for", "1000")  # far under the console's 3 s no-frame stop
    clock = HandClock()
    s = session(fk, silence_s=1e6, clock=clock)
    try:
        s.start()
        assert wait_until(lambda: s.screen().kind is ResultKind.OK, 30.0)

        def aged(seconds: float) -> str:
            clock.t += seconds
            return s.screen().code

        assert aged(STALE_S - 0.1) == "ok"  # inside the limit
        assert wait_until(lambda: aged(STALE_S + 0.1) == "stale_frame", 30.0)  # again when a frame was still under way
        assert wait_until(lambda: s.screen().kind is ResultKind.OK, 30.0)  # the peer reads again: fresh frames
    finally:
        s.stop()


def test_a_stall_over_three_seconds_closes_the_link_because_the_note_cannot_go_out(fake):
    """The console's 3 s no-frame stop on a peer that reads nothing: the reason is REFUSED, and a socket that takes no byte cannot take
    the stopped record either, so the console closes the link at once (never a 60 s send spin, never a quiet stale picture). The fake
    therefore gives ``lost``, not a record; a record with a reason is proven by the console's host tests (test_stream.c)."""
    fk = fake("--stream", "--stream-stall-after", "1", "--stream-stall-for", "4500")
    s = session(fk, silence_s=20.0)
    try:
        s.start()
        assert s.screen().kind is ResultKind.OK
        assert wait_until(lambda: s.state in ("stopped", "lost"), 10.0), s.state
        assert s.state == "lost" and "console closed" in s.screen().message, (s.state, s.screen())
        assert s.screen().code == "stream_lost"
    finally:
        s.stop()


def test_a_silent_console_ends_the_receiver_and_screen_says_so(fake):
    fk = fake("--stream", "--stream-stall-after", "1")
    s = session(fk, silence_s=1.5)
    try:
        s.start()
        assert wait_until(lambda: s.state == "lost")
        lost = s.screen()
        assert (lost.kind, lost.code) == (ResultKind.FAILED, "stream_lost"), lost
    finally:
        s.stop()


def test_a_dropped_connection_ends_the_receiver(fake):
    fk = fake("--stream")
    s = session(fk)
    s.start()
    assert s.screen().kind is ResultKind.OK
    fk.proc.kill()
    fk.proc.wait(timeout=5)
    assert wait_until(lambda: s.state == "lost")
    assert s.screen().code == "stream_lost"
    assert s.stop().kind is ResultKind.OK


def test_busy_console_error_is_failed_with_its_name(fake):
    s = session(fake())  # no --stream: STREAM_START is UNSUPPORTED
    result = s.start()
    assert (result.kind, result.code) == (ResultKind.FAILED, "unsupported")
    assert s.state == "idle"


def test_unreachable_console_is_failed_nothing_sent():
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    s = StreamSession(LinkTarget("127.0.0.1", KEY, port))
    result = s.start()
    assert (result.kind, result.code) == (ResultKind.FAILED, "unreachable")


# ---- records built by hand: the stopped record and the rules of PROTOCOL.md 4 ---------------------------------------
def frame_of(payload: bytes, flags: int, seq: int = 5) -> frames.Frame:
    return frames.Frame(frames.T_FRAME, seq, flags, payload)


def test_stopped_record_parses_with_its_code_and_detail():
    flags = frames.STREAM_F_STOPPED | (6 << frames.STREAM_RUNG_SHIFT)
    record = parse_record(frame_of(struct.pack("<HI", frames.ErrorCode.TOO_BIG, 0), flags), 1.0, 1, True)
    assert (record.kind, record.code, record.detail, record.rung) == ("stopped", frames.ErrorCode.TOO_BIG, 0, 6)


def test_stopped_detail_decodes_to_reason_and_counts():
    detail = (2 << 24) | (7 << 16) | (200 << 8) | 3
    assert decode_stop_detail(detail) == {"raw": detail, "reason": 2, "reason_text": "refused", "stale": 7, "refused": 200, "replaced": 3}
    assert [decode_stop_detail(r << 24)["reason_text"] for r in (0, 1, 3, 4, 5, 9)] == ["none", "stale", "replaced", "silent", "errors", "unknown"]
    flags = frames.STREAM_F_STOPPED | (6 << frames.STREAM_RUNG_SHIFT)
    record = parse_record(frame_of(struct.pack("<HI", frames.ErrorCode.IO, (4 << 24)), flags), 1.0, 1, True)
    assert record.detail == 4 << 24 and record.stop_info["reason_text"] == "silent"


@pytest.mark.parametrize(
    ("payload", "flags", "have_real"),
    [
        (b"\0" * 12, frames.STREAM_F_SAME, False),  # same before any real frame
        (b"\0" * 11, frames.STREAM_F_SAME, True),
        (b"\0" * 6, frames.STREAM_F_SAME | frames.STREAM_F_STOPPED, True),
        (b"\0" * 5, frames.STREAM_F_STOPPED, True),
        (b"\0" * 6, 0x04, True),  # reserved flag bit
        (b"\0" * 30, 0, True),  # headers that do not add up
    ],
)
def test_records_that_break_the_protocol_are_rejected(payload, flags, have_real):
    with pytest.raises(frames.FrameError):
        parse_record(frame_of(payload, flags), 1.0, 1, have_real)


def _real_payload(count=1, stride=0, flags=(0, 0), screens=(0, 1)):
    jpeg = b"\xff\xd8\xff\xd9"
    heads = b"".join(
        frames.encode_image_header(frames.ImageHeader(screens[i], frames.FORMAT_JPEG, 240, 400, stride, flags[i], len(jpeg), 0))
        for i in range(count)
    )
    return heads + jpeg * count


@pytest.mark.parametrize(
    ("payload", "flags", "last_real"),
    [
        (struct.pack("<IQ", 7, 0), frames.STREAM_F_SAME, 9),  # a same record that names an older frame
        (struct.pack("<IQ", 7, 0), frames.STREAM_F_SAME | (7 << frames.STREAM_RUNG_SHIFT), 7),  # rung 7 to 15
        (_real_payload(stride=480), 0, None),  # a JPEG header carries stride 0
        (_real_payload(2, flags=(0, frames.IMAGE_FLAG_HALF)), 0, None),  # mixed half flags in one frame
    ],
)
def test_the_checks_the_parser_added_after_review(payload, flags, last_real):
    with pytest.raises(frames.FrameError):
        parse_record(frame_of(payload, flags), 1.0, 3, True, last_real)


def test_a_clean_real_record_still_parses():
    assert parse_record(frame_of(_real_payload(2), 0), 1.0, 3, False).screens == ("top", "bottom")


def test_stopped_by_the_console_after_a_self_stop():
    """TOO_BIG at the last rung (PROTOCOL.md 4): the console ends the stream itself; the next screen says so."""

    def scenario(conn):
        conn.read_frame()  # STREAM_START
        conn.ok()
        flags = frames.STREAM_F_STOPPED | (6 << frames.STREAM_RUNG_SHIFT)
        conn.send(frames.T_FRAME, struct.pack("<HI", frames.ErrorCode.TOO_BIG, 0), flags)
        time.sleep(0.5)

    console = ScriptedConsole(KEY, scenario)
    try:
        s = StreamSession(LinkTarget("127.0.0.1", KEY, console.port))
        assert s.start().kind is ResultKind.OK
        assert wait_until(lambda: s.state == "stopped")
        result = s.screen()
        assert (result.kind, result.code) == (ResultKind.FAILED, "stream_stopped")
        assert "TOO_BIG" in result.message
        assert "silent" not in result.message  # detail 0 names no reason
        assert s.records()[-1].kind == "stopped"
        s.stop()
    finally:
        console.stop()


def test_decoder_rejects_progressive_and_garbage():
    with pytest.raises(jpegdec.JpegError):
        jpegdec.decode(b"nope")
    with pytest.raises(jpegdec.JpegError):
        jpegdec.decode(b"\xff\xd8\xff\xc2\x00\x0b\x08\x00\x08\x00\x08\x01\x01\x11\x00")
