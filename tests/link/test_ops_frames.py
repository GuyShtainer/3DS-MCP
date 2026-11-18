"""Byte layouts of the M4-1 payloads, against hand-written bytes (not produced by the code under test)."""

import struct

import pytest

from threeds_mcp.link import frames

OP = bytes(range(16))


def test_op_id_layout():
    assert frames.make_op_id(5, 40, b"abcdefgh") == bytes.fromhex("05000000 28000000") + b"abcdefgh"
    with pytest.raises(frames.FrameError):
        frames.make_op_id(1, 1, b"short")


@pytest.mark.parametrize(
    ("raw", "want"),
    [
        (b"\x00", (frames.OpState.NOT_SEEN, 0)),
        (b"\x01", (frames.OpState.STARTED, 0)),
        (b"\x02", (frames.OpState.DONE_OK, 0)),
        (bytes.fromhex("03 0900"), (frames.OpState.DONE_ERROR, 9)),
        (b"\x04", (frames.OpState.CANCELLED, 0)),
        (b"\x05", (frames.OpState.UNKNOWN, 0)),
        (b"\x06", (frames.OpState.PENDING, 0)),
    ],
)
def test_op_reply(raw, want):
    assert frames.decode_op_reply(raw) == want


@pytest.mark.parametrize("raw", [b"", b"\x07", b"\x03", b"\x03\x00", b"\x02\x00"])
def test_op_reply_rejects(raw):
    with pytest.raises(frames.FrameError):
        frames.decode_op_reply(raw)


def test_progress_is_19_bytes():
    raw = bytes([8]) + struct.pack("<QQH", 1, 2, 3)
    assert len(raw) == 19 == frames.PROGRESS_LEN
    assert frames.decode_progress(raw) == frames.Progress(8, 1, 2, 3)
    with pytest.raises(frames.FrameError):
        frames.decode_progress(raw[:-1])


def test_reboot_arm_net_release_selftest_payloads():
    assert frames.encode_reboot(OP) == OP + b"\x00"
    assert frames.encode_reboot(OP, force=True) == OP + b"\x01"
    assert frames.encode_arm(OP, 3) == OP + b"\x03"
    assert frames.encode_net_release(OP, 60) == OP + bytes.fromhex("3c00")
    assert frames.encode_selftest(OP, 0x11, 600) == OP + bytes.fromhex("11 58020000")
    for bad in (0, 4):
        with pytest.raises(frames.FrameError):
            frames.encode_arm(OP, bad)
    for bad in (0, 61):
        with pytest.raises(frames.FrameError):
            frames.encode_net_release(OP, bad)


def test_arm_reply_is_10_bytes():
    raw = bytes.fromhex("01 00000000 03 fbffffff")
    assert frames.decode_arm_reply(raw) == ((1, 0), (3, -5))
    with pytest.raises(frames.FrameError):
        frames.decode_arm_reply(raw[:-1])


def test_status_offsets():
    raw = bytearray(72)
    struct.pack_into("<I", raw, 26, 7)
    struct.pack_into("<I", raw, 30, 99)
    raw[50] = 8
    struct.pack_into("<Q", raw, 51, 11)
    struct.pack_into("<Q", raw, 59, 22)
    struct.pack_into("<H", raw, 67, 130)
    raw[69] = 2
    struct.pack_into("<H", raw, 70, 4)
    s = frames.decode_status(bytes(raw))
    assert (s.boot_count, s.journal_line, s.job, s.job_done, s.job_total, s.call_seconds, s.random_source, s.last_error) == (
        7, 99, 8, 11, 22, 130, 2, 4,
    )
    with pytest.raises(frames.FrameError):
        frames.decode_status(bytes(71))
