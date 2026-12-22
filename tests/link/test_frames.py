"""Byte vectors written by hand from PROTOCOL.md (tests/link/vectors/*.hex): the Mac side against bytes, not against the C."""

from pathlib import Path

import pytest

from threeds_mcp.link import auth, frames
from threeds_mcp.link.convert import ConvertError, to_pixels

VECTORS = Path(__file__).parent / "vectors"
KEY = bytes(range(32))  # K = 00..1f
NC = bytes(range(0xA0, 0xB0))
NM = bytes(range(0xB0, 0xC0))
SESSION = auth.session_key(KEY, NC, NM)


def vector(name: str) -> bytes:
    lines = (VECTORS / f"{name}.hex").read_text().splitlines()
    return bytes.fromhex("".join(line for line in lines if not line.startswith("#")).replace(" ", ""))


def test_hello_vector():
    assert frames.encode_frame(frames.T_HELLO, frames.encode_hello(), seq=0) == vector("hello")


def test_hello_r_vector_parses():
    frame = frames.decode_frame(vector("hello_r"), key=None, sender=frames.DIR_CONSOLE)
    hello = frames.decode_hello_r(frame.payload)
    assert (frame.type, frame.seq) == (frames.T_HELLO_R, 0)
    assert (hello.version, hello.build, hello.luma_major, hello.luma_minor) == (3, 1, 13, 4)
    assert hello.luma_commit == bytes.fromhex("b3282131")
    assert hello.paired and not hello.inert and hello.caps == 3 and hello.nonce == NC
    assert frames.encode_hello_r(hello) == frame.payload


def test_auth_vector():
    payload = auth.auth_payload(KEY, NC, NM, frames.ROLE_CONTROL)
    assert frames.encode_frame(frames.T_AUTH, payload, seq=1) == vector("auth")


def test_auth_r_vector():
    frame = frames.decode_frame(vector("auth_r"), key=None, sender=frames.DIR_CONSOLE)
    assert frame.type == frames.T_AUTH_R and frame.seq == 1
    assert auth.check_auth_r(KEY, NM, NC, frame.payload)
    assert not auth.check_auth_r(bytes(32), NM, NC, frame.payload)


@pytest.mark.parametrize(
    ("name", "ftype", "seq", "payload"),
    [("ping", frames.T_PING, 2, b""), ("status_req", frames.T_STATUS, 3, b""), ("shot_req", frames.T_SHOT, 4, bytes([3, 0, 0, 1]))],
)
def test_tagged_mac_frames(name, ftype, seq, payload):
    assert frames.encode_frame(ftype, payload, seq=seq, key=SESSION) == vector(name)


def test_ok_ping_vector_decodes_with_console_direction_only():
    raw = vector("ok_ping")
    frame = frames.decode_frame(raw, key=SESSION, sender=frames.DIR_CONSOLE)
    assert (frame.type, frame.seq, frame.payload) == (frames.T_OK, 2, b"")
    with pytest.raises(frames.FrameError, match="tag"):  # a frame played back to its sender fails
        frames.decode_frame(raw, key=SESSION, sender=frames.DIR_MAC)


def test_image_header_vector():
    header = frames.decode_image_header(vector("image_header"))
    assert header == frames.ImageHeader(0, 2, 240, 400, 480, 1, 192000, 0x0102030405060708)
    assert header.torn
    assert frames.encode_image_header(header) == vector("image_header")


def test_data_frames_have_no_tag():
    raw = frames.encode_frame(frames.T_DATA, b"abc", seq=5, key=SESSION)
    assert len(raw) == frames.HEADER_LEN + 3
    assert frames.decode_frame(raw, key=SESSION, sender=frames.DIR_CONSOLE).payload == b"abc"


def test_flipped_bytes_and_bad_headers_are_refused():
    good = vector("ping")
    for index in (0, 2, 4, 14, len(good) - 1):  # magic, version, seq (tag covers it), reserved, tag
        bad = bytearray(good)
        bad[index] ^= 1
        with pytest.raises(frames.FrameError):
            frames.decode_frame(bytes(bad), key=SESSION, sender=frames.DIR_MAC)
    over = frames.encode_header(frames.Header(frames.T_DATA, 0, 65536, 0))
    assert frames.decode_header(over).length == 65536
    with pytest.raises(frames.FrameError):
        frames.encode_header(frames.Header(frames.T_PING, 0, 4097, 0))


def test_end_payload_forms():
    assert frames.decode_end(b"\x05" + bytes(7)) == (5, None)
    assert frames.decode_end(b"\x05" + bytes(7) + b"h" * 32) == (5, b"h" * 32)
    with pytest.raises(frames.FrameError):
        frames.decode_end(bytes(9))


# ---------------------------------------------------------------- convert
def _header(fmt, lines=2, stride=None):
    bpp = frames.FORMAT_BYTES[fmt]
    stride = stride or 240 * bpp
    return frames.ImageHeader(0, fmt, 240, lines, stride, 0, stride * lines, 0)


def test_convert_rotation_stride_and_formats():
    # RGB565: stored line 0 pixel 239 (the top row) = pure red; stride has 4 pad bytes that must be skipped
    header = _header(2, lines=2, stride=484)
    data = bytearray(b"\xaa" * header.length)
    data[239 * 2 : 239 * 2 + 2] = (0xF800).to_bytes(2, "little")
    data[484 + 0 : 484 + 2] = (0x001F).to_bytes(2, "little")  # line 1, pixel 0 = bottom row: pure blue
    pic = to_pixels(header, bytes(data))
    assert (pic.width, pic.height) == (2, 240)
    assert pic.rgb[0:3] == b"\xff\x00\x00"  # top row, column 0: red
    assert pic.rgb[(239 * 2 + 1) * 3 : (239 * 2 + 1) * 3 + 3] == b"\x00\x00\xff"  # bottom row, column 1: blue


@pytest.mark.parametrize(
    ("fmt", "stored", "rgb"),
    [
        (0, bytes([0xFF, 0x30, 0x20, 0x10]), (0x10, 0x20, 0x30)),  # bytes A B G R
        (1, bytes([0x30, 0x20, 0x10]), (0x10, 0x20, 0x30)),  # bytes B G R
        (2, (0b10101_011010_01100).to_bytes(2, "little"), (0b10101101, 0b01101001, 0b01100011)),
        (3, (0b10101_01101_01100_1).to_bytes(2, "little"), (0b10101101, 0b01101011, 0b01100011)),
        (4, (0xA5C3).to_bytes(2, "little"), (0xAA, 0x55, 0xCC)),
    ],
)
def test_convert_each_format(fmt, stored, rgb):
    header = _header(fmt, lines=1)
    data = bytearray(header.length)
    data[: len(stored)] = stored  # stored pixel 0 of the line is the bottom row (y = 239)
    pic = to_pixels(header, bytes(data))
    assert tuple(pic.rgb[(239 * pic.width) * 3 : (239 * pic.width) * 3 + 3]) == rgb


def test_convert_rejects_bad_geometry():
    with pytest.raises(ConvertError):
        to_pixels(_header(2), b"short")
    with pytest.raises(ConvertError):
        to_pixels(frames.ImageHeader(0, 9, 240, 1, 480, 0, 480, 0), bytes(480))


def test_status_119_vector_decodes_every_field():
    status = frames.decode_status(vector("status_ok_119"))
    assert (status.build, status.boot_count, status.journal_line, status.call_seconds) == (0x0102, 7, 40, 5)
    assert (status.free_system, status.free_base, status.free_application, status.floor) == (1000, 2000, 3000, 500)
    assert (status.battery_pct, status.charging, status.sd_free) == (74, True, 4 << 30)
    assert (status.quiet_ms_left, status.keep_awake_ms_left, status.release_ms_left) == (1000, 2000, 3000)
    assert (status.running_title, status.cpu_mhz, status.module_headroom) == (0x0004000000ABCDEF, 804, None)
    assert (status.permissions, status.delete_setting, status.input_arm, status.debugger_arm) == (3, "own", 2, 1)
    assert (status.granted_folders, status.staged_update, status.staged_sha4, status.stream) == (5, True, bytes.fromhex("deadbeef"), True)
    assert status.carried == {name for name, *_ in frames.STATUS_FIELDS} - {"enc_core"}  # a 119-byte console: no byte 119
    assert status.enc_core is None
    assert status.unread == {"module_headroom"} and not status.anomalies  # byte 104 is never filled


def test_status_120_vector_carries_the_encoder_core():
    """M8b-2 fix (PROTOCOL v3.6): byte 119 is the core mcp_enc runs on; 0xFF is not running; anything but 1 or 3 is an anomaly."""
    status = frames.decode_status(vector("status_ok_120"))
    assert frames.STATUS_BASE_LEN == 120 and len(vector("status_ok_120")) == 120
    assert status.enc_core == 3 and status.carried == {name for name, *_ in frames.STATUS_FIELDS}
    assert status.unread == {"module_headroom"} and not status.anomalies
    for raw, core in ((1, 1), (3, 3)):
        payload = bytearray(vector("status_ok_120"))
        payload[119] = raw
        assert frames.decode_status(bytes(payload)).enc_core == core
    payload = bytearray(vector("status_ok_120"))
    payload[119] = 0xFF
    off = frames.decode_status(bytes(payload))
    assert off.enc_core is None and "enc_core" in off.unread and not off.anomalies
    payload[119] = 2
    bad = frames.decode_status(bytes(payload))
    assert bad.enc_core is None and bad.anomalies == ("enc_core_out_of_range",)


def test_status_94_vector_decodes_what_the_console_sends_since_m1c_1():
    """PROTOCOL 8.1 bytes 0 to 93 (hand written): the Mac decodes the 94 bytes and does not carry the fields past them."""
    status = frames.decode_status(vector("status_ok_94"))
    assert len(vector("status_ok_94")) == 94
    assert (status.build, status.boot_count, status.journal_line, status.call_seconds) == (0x0102, 7, 40, 5)
    assert (status.battery_pct, status.charging, status.sd_free) == (74, True, 4 << 30)
    assert (status.quiet_ms_left, status.keep_awake_ms_left, status.release_ms_left) == (1000, 2000, 3000)
    carried = {"battery_pct", "charging", "sd_free", "quiet_ms_left", "keep_awake_ms_left", "release_ms_left"}
    assert carried <= status.carried
    assert not ({"running_title", "cpu_mhz", "module_headroom", "permissions", "stream"} & status.carried)
    assert status.unread == set() and not status.anomalies


def test_byte_104_any_value_but_all_ones_is_an_anomaly_and_never_a_headroom():
    """R2-S1: PROTOCOL 8.1 row 104 is never filled (always 0xFFFFFFFF); a value there is not read as this console's headroom."""
    payload = bytearray(vector("status_ok_119"))
    payload[104:108] = (0x100000).to_bytes(4, "little")
    status = frames.decode_status(bytes(payload))
    assert status.module_headroom is None and "module_headroom" not in status.unread
    assert status.anomalies == ("module_headroom_out_of_range",)


def test_status_low_memory_text_under_the_floor_and_not_at_it():
    from tests.link.scripted import status_payload

    assert frames.decode_status(status_payload(free_system=1023, floor=1024)).low_memory == "low memory (an applet may be open)"
    assert frames.decode_status(status_payload(free_system=1024, floor=1024)).low_memory is None


# ---------------------------------------------------------------- the trial update (AUTO-UPDATE-PLAN 4.10): AU4a
TRIAL_ALL = {"trial_state": 2, "trial_result": 5, "trial_boots": 255, "stuck_reason": 4, "trial_seconds_left": 300, "old_build": 0x1234,
             "old_sha4": bytes.fromhex("0a0b0c0d"), "running_sha4": bytes.fromhex("11223344"), "trial_flags": 0b10101}


def test_the_trial_bytes_are_read_only_with_the_bit_and_154_bytes():
    from tests.link.scripted import status_payload

    payload = status_payload(trial=TRIAL_ALL)
    assert len(payload) == frames.STATUS_TRIAL_LEN == 154
    status = frames.decode_status(payload, trial=True)
    assert (status.trial_state, status.trial_result, status.trial_boots, status.stuck_reason) == (frames.TrialState.PENDING, frames.TrialResult.NOT_APPLIED, 255, 4)
    assert (status.trial_seconds_left, status.old_build, status.old_sha4, status.running_sha4, status.trial_flags) == (300, 0x1234, bytes.fromhex("0a0b0c0d"), bytes.fromhex("11223344"), 21)
    assert not status.anomalies and "running_sha4" not in status.unread
    off = frames.decode_status(payload)  # the same bytes without the bit: nothing of bytes 136 on is read
    assert (off.trial_state, off.trial_result, off.trial_boots, off.running_sha4, off.trial_flags) == (None, None, None, None, None)
    assert not {name for name, *_ in frames.TRIAL_FIELDS} & off.carried
    assert frames.decode_status(payload[:120], trial=True).trial_state is None  # a 120-byte table is as it was
    assert frames.decode_status(payload[:136], radio=True, trial=True).trial_state is None  # a 136-byte table with radio is as it was


@pytest.mark.parametrize("length", [145, 153])
@pytest.mark.parametrize("trial", [True, False])
def test_a_status_between_136_and_154_bytes_is_a_frame_error(length, trial):
    from tests.link.scripted import status_payload

    with pytest.raises(frames.FrameError):
        frames.decode_status(status_payload(trial=TRIAL_ALL)[:length], trial=trial)


def test_trial_sentinels_and_out_of_range_values():
    from tests.link.scripted import status_payload

    nothing = frames.decode_status(status_payload(trial={"trial_state": 0xFF}), trial=True)
    assert nothing.trial_state is None and "trial_state" in nothing.unread and not nothing.anomalies
    assert nothing.trial_seconds_left is None and "trial_seconds_left" in nothing.unread  # 0xFFFF: none
    assert nothing.running_sha4 is None and "running_sha4" in nothing.unread  # four zeros: the console's own hash failed
    odd = frames.decode_status(status_payload(trial={"trial_state": 8, "trial_result": 9}), trial=True)
    assert odd.trial_state is None and odd.trial_result is None
    assert odd.anomalies == ("trial_state_out_of_range", "trial_result_out_of_range")


def test_update_requests_are_the_plain_bytes():
    sha4, key = bytes.fromhex("a1b2c3d4"), bytes.fromhex("1122334455667788")
    assert frames.encode_update_apply(sha4, key) == bytes.fromhex("a1b2c3d4" "1122334455667788")
    assert frames.encode_update_commit(sha4) == bytes.fromhex("a1b2c3d4")
    for bad in ((sha4[:3], key), (sha4 + b"\0", key), (sha4, key[:7]), (sha4, key + b"\0"), (sha4, bytes(8))):
        with pytest.raises(frames.FrameError):
            frames.encode_update_apply(*bad)
    for bad in (sha4[:3], sha4 + b"\0", b""):
        with pytest.raises(frames.FrameError):
            frames.encode_update_commit(bad)


def test_trial_constants_are_the_plan_values():
    assert (frames.T_UPDATE_APPLY, frames.T_UPDATE_COMMIT) == (0x52, 0x53)
    assert frames.max_len(frames.T_UPDATE_APPLY) == frames.MAX_LEN_CMD
    assert frames.ErrorCode.TRIAL == 32 and frames.error_name(32) == "TRIAL"
    assert frames.TRIAL_DETAILS == {1: "trial_open", 2: "no_trial", 3: "trial_ended", 4: "duplicate", 5: "key_mismatch"}
    assert [state.name for state in frames.TrialState] == ["NONE", "APPLIED", "PENDING", "ROLLBACK_OWED", "ROLLED_BACK", "STUCK", "ESCAPED", "APPLYING"]
    assert [state.value for state in frames.TrialState] == list(range(8)) and [r.value for r in frames.TrialResult] == list(range(8))
