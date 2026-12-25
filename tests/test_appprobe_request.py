"""Lane H1: request records, marker names and response files (PLAN 4.7, 4.8) against the golden files."""

from __future__ import annotations

import random
import struct
import zlib

import pytest

from tests.test_appprobe_abi import GOLDEN, golden
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe.abi import ProbeDecodeError

NONCE, SESS = 0x5EED1234, 0xA1B2C3D4


def hello():
    return rq.encode_request(rq.CMD_HELLO, nonce=0, session=SESS, seq=1)


def hush():
    return rq.encode_request(rq.CMD_HUSH, nonce=NONCE, session=SESS, seq=2, arg=30)


def reset():
    return rq.encode_request(rq.CMD_RESET, nonce=NONCE, session=SESS, seq=3)


def test_golden_requests_roundtrip():
    assert hello() == golden("request-hello.hex")
    assert hush() == golden("request-hush.hex")
    assert rq.decode_request(golden("request-hello.hex")) == rq.Request(0, 0, SESS, 1, 0)
    assert rq.decode_request(golden("request-hush.hex")) == rq.Request(3, NONCE, SESS, 2, 30)
    for name in ("request-hello.hex", "request-hush.hex"):
        raw = golden(name)
        assert len(raw) == 64
        assert rq.request_crc(raw) == zlib.crc32(raw[:0x3C])


def test_all_five_commands_encode_and_decode():
    cases = [
        rq.Request(rq.CMD_HELLO, 0, 5, 1),
        rq.Request(rq.CMD_STATE, 9, 5, 2),
        rq.Request(rq.CMD_FRAME, 9, 5, 3, 0, 1, 1),
        rq.Request(rq.CMD_HUSH, 9, 5, 4, 600),
        rq.Request(rq.CMD_RESET, 9, 5, 5),
    ]
    for r in cases:
        raw = rq.encode_request(r.cmd, nonce=r.nonce, session=r.session, seq=r.seq, arg=r.arg, screen=r.screen, eye=r.eye)
        assert rq.decode_request(raw) == r


@pytest.mark.parametrize("kw", [
    dict(cmd=9, nonce=1, session=1, seq=1),
    dict(cmd=rq.CMD_STATE, nonce=0, session=1, seq=1),  # only hello has nonce 0
    dict(cmd=rq.CMD_HELLO, nonce=1, session=1, seq=1),
    dict(cmd=rq.CMD_STATE, nonce=1, session=0, seq=1),
    dict(cmd=rq.CMD_STATE, nonce=1, session=1, seq=0),
    dict(cmd=rq.CMD_HUSH, nonce=1, session=1, seq=1, arg=0),
    dict(cmd=rq.CMD_HUSH, nonce=1, session=1, seq=1, arg=601),
    dict(cmd=rq.CMD_STATE, nonce=1, session=1, seq=1, arg=1),
    dict(cmd=rq.CMD_STATE, nonce=1, session=1, seq=1, screen=1),
    dict(cmd=rq.CMD_FRAME, nonce=1, session=1, seq=1, eye=300),
    dict(cmd=rq.CMD_STATE, nonce=2**32, session=1, seq=1),
])
def test_encode_rejects_what_the_protocol_forbids(kw):
    cmd = kw.pop("cmd")
    with pytest.raises(ValueError):
        rq.encode_request(cmd, **kw)


def test_decode_request_rejects_like_the_app():
    good = hush()
    def fix_crc(b):
        b = bytearray(b)
        struct.pack_into("<I", b, 0x3C, zlib.crc32(bytes(b[:0x3C])))
        return bytes(b)
    bad = [
        good[:63], good + b"\0", b"MCPX" + good[4:],
        fix_crc(good[:4] + b"\x02" + good[5:]),  # version 2
        fix_crc(good[:5] + b"\x10" + good[6:]),  # cmd 16 (15 is feed since ABI 1.6)
        fix_crc(good[:0x20] + b"\x01" + good[0x21:]),  # nonzero padding
        good[:0x10] + b"\x09" + good[0x11:],  # CRC no longer matches
        good[:0x3C] + b"\0\0\0\0",
    ]
    for raw in bad:
        with pytest.raises(ProbeDecodeError) as e:
            rq.decode_request(raw)
        assert e.value.reason == "PROBE_BAD_REQUEST"


def test_validate_request_is_the_encoders_rule_and_is_public():
    ok = rq.Request(rq.CMD_HUSH, NONCE, SESS, 2, 30)
    rq.validate_request(ok)
    bad = [
        rq.Request(9, 1, 1, 1), rq.Request(rq.CMD_STATE, 0, 1, 1), rq.Request(rq.CMD_HELLO, 1, 1, 1),
        rq.Request(rq.CMD_STATE, 1, 0, 1), rq.Request(rq.CMD_STATE, 1, 1, 0),
        rq.Request(rq.CMD_HUSH, 1, 1, 1, 0), rq.Request(rq.CMD_HUSH, 1, 1, 1, 10**6),
        rq.Request(rq.CMD_STATE, 1, 1, 1, 1), rq.Request(rq.CMD_STATE, 1, 1, 1, 0, 1, 0),
        rq.Request(rq.CMD_RESET, 1, 1, 1, 0, 0, 1), rq.Request(rq.CMD_FRAME, 1, 1, 1, 0, 256, 0),
        rq.Request(rq.CMD_STATE, 2**32, 1, 1), rq.Request(rq.CMD_STATE, 1, -1, 1),
    ]
    for r in bad:
        with pytest.raises(ValueError):
            rq.validate_request(r)
        with pytest.raises(ValueError):
            rq.encode_request(r.cmd, nonce=r.nonce, session=r.session, seq=r.seq, arg=r.arg, screen=r.screen, eye=r.eye)


def test_decode_request_is_as_loose_as_the_app_but_pack_inverts_it():
    # the app's accept list (4.7) does not name the hush range, so the decoder does not enforce it (m8): the
    # fake app may call validate_request itself
    loose = rq._pack_request(rq.Request(rq.CMD_HUSH, NONCE, SESS, 2, 10**6))
    r = rq.decode_request(loose)
    assert r.arg == 10**6
    with pytest.raises(ValueError):
        rq.validate_request(r)


@pytest.mark.parametrize("fn", [rq.request_name, rq.response_name])
def test_file_names_refuse_values_that_are_not_u32(fn):
    for session, seq in ((2**32, 1), (1, 2**32), (-1, 1), (1, -1)):
        with pytest.raises(ValueError):
            fn(session, seq)
    assert len(fn(2**32 - 1, 2**32 - 1)) == len("req-ffffffff-ffffffff.bin")


def test_marker_names_golden():
    lines = (GOLDEN / "marker-names.hex").read_bytes()
    names = bytes.fromhex("".join(lines.decode().split())).decode().splitlines()
    assert len(names) == 2
    assert rq.marker_name(hello(), 0) == names[0]
    assert rq.marker_name(hush(), 0x0001E3A0) == names[1]
    m = rq.parse_marker_name(names[1])
    assert m == rq.Marker(SESS, 2, 0x0001E3A0, rq.request_crc(hush()))
    assert names[0].startswith("go-a1b2c3d4-00000001-00000000-")
    assert names[1] == "go-a1b2c3d4-00000002-0001e3a0-cbc19ee0"


def test_marker_name_rules():
    with pytest.raises(ValueError):
        rq.marker_name(hello(), 5)  # a hello has no expiry
    with pytest.raises(ValueError):
        rq.marker_name(hush(), 0)  # every other command has one
    with pytest.raises(ProbeDecodeError):
        rq.marker_name(b"x" * 64, 1)
    for bad in [
        "", "go-a1b2c3d4-00000002-0001e3a0", "go-A1B2C3D4-00000002-0001e3a0-cbc19ee0",
        "go-a1b2c3d4-00000002-0001e3a0-cbc19ee0.bin", "go-a1b2c3d4-2-0001e3a0-cbc19ee0",
        "go-a1b2c3d4-00000002-0001e3a0-cbc19ee0\n", "go-a1b2c3d4-00000002-0001e3a0-cbc19eg0", "req-a1b2c3d4-00000002.bin",
    ]:  # fmt: skip
        with pytest.raises(ProbeDecodeError):
            rq.parse_marker_name(bad)


def test_file_names():
    assert rq.request_name(SESS, 2) == "req-a1b2c3d4-00000002.bin"
    assert rq.response_name(SESS, 2) == "rsp-a1b2c3d4-00000002.bin"


# --------------------------------------------------------------------------- responses


def test_golden_responses_roundtrip_and_check():
    raw = golden("response-hush.hex")
    r = rq.check_response(raw, hush())
    assert (r.cmd, r.result, r.result_name, r.nonce, r.session, r.seq, r.app_ms) == (3, 5, "HUSH_SET", NONCE, SESS, 2, 123460)
    assert rq.parse_hush_payload(r.payload) == rq.HushPayload(153456, 0)
    assert rq.encode_response(3, 5, nonce=NONCE, session=SESS, seq=2, payload=r.payload, app_ms=123460) == raw

    raw = golden("response-reset.hex")
    r = rq.check_response(raw, reset())
    assert (r.cmd, r.result_name, r.seq, r.app_ms) == (4, "OK", 3, 123900)
    assert rq.parse_reset_payload(r.payload) == 1
    assert rq.encode_response(4, 0, nonce=NONCE, session=SESS, seq=3, payload=r.payload, app_ms=123900) == raw


def test_hello_answer_learns_the_nonce():
    ans = rq.encode_response(0, 0, nonce=0xDEADBEEF, session=SESS, seq=1, payload=b"pub!")
    assert rq.check_response(ans, hello()).nonce == 0xDEADBEEF
    with pytest.raises(ProbeDecodeError):  # a non-hello must carry the expected nonce
        rq.check_response(golden("response-hush.hex")[:8] + b"\x01\0\0\0" + golden("response-hush.hex")[12:], hush())


def _mut(raw: bytes, off: int, data: bytes) -> bytes:
    return raw[:off] + data + raw[off + len(data) :]


_MUTATIONS = [
    ("magic", lambda r: b"MCPX" + r[4:]),
    ("version", lambda r: _mut(r, 4, b"\x02")),
    ("cmd echo", lambda r: _mut(r, 5, b"\x01")),
    ("session echo", lambda r: _mut(r, 12, b"\x00")),
    ("seq echo", lambda r: _mut(r, 16, b"\x09")),
    ("nonce", lambda r: _mut(r, 8, b"\x00")),
    ("nonce zero", lambda r: _mut(r, 8, b"\x00\x00\x00\x00")),
    ("size too big", lambda r: _mut(r, 20, b"\x09")),
    ("truncated", lambda r: r[:-1]),
    ("extra byte", lambda r: r + b"\0"),
    ("payload CRC", lambda r: r[:-1] + b"\xff"),
    ("crc field", lambda r: _mut(r, 24, b"\x00\x00\x00\x00")),
    ("short", lambda r: r[:20]),
    ("empty", lambda r: b""),
]


@pytest.mark.parametrize("name,mutate", _MUTATIONS)
def test_response_check_failures_are_bad_answer(name, mutate):
    with pytest.raises(ProbeDecodeError) as e:
        rq.check_response(mutate(golden("response-reset.hex")), reset())
    assert e.value.reason == "PROBE_BAD_ANSWER" and e.value.result_class == "FAILED", name


@pytest.mark.parametrize("name,mutate", _MUTATIONS)
def test_every_hush_answer_failure_is_unknown_and_latches(name, mutate):
    # 5: a hush answer that exists but is unreadable means a hush may be set with an unknown end (B2)
    with pytest.raises(ProbeDecodeError) as e:
        rq.check_response(mutate(golden("response-hush.hex")), hush())
    assert e.value.reason == "PROBE_HUSH_UNREADABLE" and e.value.result_class == "UNKNOWN", name


def test_the_review_probe_a_corrupted_hush_payload_byte():
    raw = bytearray(golden("response-hush.hex"))
    raw[-1] ^= 0x40
    with pytest.raises(ProbeDecodeError) as e:
        rq.check_response(bytes(raw), hush())
    assert (e.value.reason, e.value.result_class) == ("PROBE_HUSH_UNREADABLE", "UNKNOWN")
    with pytest.raises(ProbeDecodeError) as e:  # decode_response directly, as H2's body may call it
        rq.decode_response(bytes(raw), cmd=rq.CMD_HUSH, session=SESS, seq=2, nonce=NONCE)
    assert e.value.result_class == "UNKNOWN"


def test_only_hush_failures_are_unknown():
    for cmd, ans in ((rq.CMD_STATE, 1), (rq.CMD_FRAME, 2), (rq.CMD_RESET, 4), (rq.CMD_HELLO, 0)):
        with pytest.raises(ProbeDecodeError) as e:
            rq.decode_response(b"MCPR", cmd=cmd, session=SESS, seq=ans)
        assert (e.value.reason, e.value.result_class) == ("PROBE_BAD_ANSWER", "FAILED")


def _answer(cmd, result):
    return rq.encode_response(cmd, result, nonce=NONCE, session=SESS, seq=4)


@pytest.mark.parametrize("cmd,result", [
    (c, r) for c in rq.CMD_NAMES for r in (0, 1, 2, 3, 4, 5, 6, 77, 0xFFFF) if r not in rq.ALLOWED_RESULTS[c]
])
def test_a_result_code_the_command_may_not_answer_with_is_bad_answer(cmd, result):
    with pytest.raises(ProbeDecodeError) as e:
        rq.decode_response(_answer(cmd, result), cmd=cmd, session=SESS, seq=4, nonce=None if cmd == 0 else NONCE)
    if cmd == rq.CMD_HUSH:
        assert (e.value.reason, e.value.result_class) == ("PROBE_HUSH_UNREADABLE", "UNKNOWN")
    else:
        assert (e.value.reason, e.value.result_class) == ("PROBE_BAD_ANSWER", "FAILED")


def test_the_allowed_result_sets_are_exactly_the_plan_4_8_ones():
    assert rq.ALLOWED_RESULTS == {
        rq.CMD_HELLO: {0}, rq.CMD_STATE: {0}, rq.CMD_RESET: {0}, rq.CMD_HUSH: {5}, rq.CMD_FRAME: {0, 1, 2, 3, 4}, rq.CMD_IDLE: {0},
        rq.CMD_OVERRIDE: {0}, rq.CMD_OVERRIDE_CLEAR: {0}, rq.CMD_SCRIPT: {0}, rq.CMD_RECORD: {0},
        rq.CMD_DUMP_FRAMES: {0}, rq.CMD_DUMP_TOUCHES: {0}, rq.CMD_HASH_SCREENS: {0}, rq.CMD_SOUND: {0},
        rq.CMD_SENSE: {0}, rq.CMD_FEED: {0},
    }
    for cmd, allowed in rq.ALLOWED_RESULTS.items():
        for result in allowed:
            r = rq.decode_response(_answer(cmd, result), cmd=cmd, session=SESS, seq=4, nonce=None)
            assert r.result == result


def test_hello_answer_with_nonce_zero_is_refused_before_the_server_learns_it():
    ans = rq.encode_response(0, 0, nonce=0, session=SESS, seq=1, payload=b"pub!")
    with pytest.raises(ProbeDecodeError) as e:
        rq.check_response(ans, hello())
    assert e.value.reason == "PROBE_BAD_ANSWER"
    # ... so no console-supplied value can reach encode_request(nonce=0) and raise a bare ValueError


def test_unknown_result_names_are_still_printable():
    assert rq.Response(1, 77, NONCE, SESS, 4, 0, b"").result_name == "RESULT_77"


def test_small_payload_sizes():
    for fn, n, cls in ((rq.parse_hush_payload, 8, "UNKNOWN"), (rq.parse_reset_payload, 4, "FAILED")):
        for size in (0, n - 1, n + 1):
            with pytest.raises(ProbeDecodeError) as e:
                fn(b"\0" * size)
            assert e.value.result_class == cls  # an unreadable hush payload latches (B2)


def test_fuzz_accept_implies_exact_roundtrip():
    rnd = random.Random(7)
    bases = [golden("response-hush.hex"), golden("response-reset.hex"), hush(), hello(), reset()]
    seen = {"req": 0, "rsp": 0, "mark": 0}
    for _ in range(6000):
        b = bytearray(rnd.choice(bases))
        for _ in range(rnd.randrange(1, 5)):
            b[rnd.randrange(len(b))] = rnd.randrange(256)
        if rnd.random() < 0.3:  # a mutated field with a valid CRC reaches the checks behind the CRC
            if len(b) == 64:
                struct.pack_into("<I", b, 0x3C, zlib.crc32(bytes(b[:0x3C])))
            else:
                struct.pack_into("<I", b, 24, zlib.crc32(bytes(b[32:])))
        raw = bytes(b[: rnd.choice([len(b)] * 3 + [rnd.randrange(len(b) + 1)])])
        try:
            req = rq.decode_request(raw)
        except ProbeDecodeError:
            pass
        else:
            seen["req"] += 1
            assert rq._pack_request(req) == raw  # nothing in an accepted request is ignored
            try:
                rq.validate_request(req)
            except ValueError:
                pass
            else:
                assert rq.encode_request(
                    req.cmd, nonce=req.nonce, session=req.session, seq=req.seq, arg=req.arg, screen=req.screen, eye=req.eye
                ) == raw
        for cmd in rq.CMD_NAMES:
            try:
                r = rq.decode_response(raw, cmd=cmd, session=SESS, seq=rnd.choice([2, 3]))
            except ProbeDecodeError as e:
                assert e.result_class == ("UNKNOWN" if cmd == rq.CMD_HUSH else "FAILED")
                continue
            seen["rsp"] += 1
            assert r.nonce != 0 and r.result in rq.ALLOWED_RESULTS[cmd]
            assert rq.encode_response(
                r.cmd, r.result, nonce=r.nonce, session=r.session, seq=r.seq, payload=r.payload, app_ms=r.app_ms
            ) == raw
        for text in (raw.hex()[: rnd.randrange(60)], rq.marker_name(hush(), 5 + rnd.randrange(2**32 - 5))):
            if rnd.random() < 0.5:
                text = text[: rnd.randrange(len(text) + 1)] + rnd.choice(["", "0", "g", "-"]) + text[rnd.randrange(len(text) + 1):]
            try:
                m = rq.parse_marker_name(text)
            except ProbeDecodeError:
                continue
            seen["mark"] += 1
            assert f"go-{m.session:08x}-{m.seq:08x}-{m.exp:08x}-{m.crc:08x}" == text
    assert all(v > 20 for v in seen.values()), seen


# ---- cmd 14, sense (ABI 1.5) -------------------------------------------------------------------------------------
@pytest.mark.parametrize(
    "values,arg",
    [({"lid": "closed"}, 0x0A01), ({"lid": "sleep", "lid_seconds": 120}, 0x7802), ({"headset": "in"}, 0x8), ({"headset": "out"}, 0x4),
     ({"lid": "open"}, 0x3), ({"lid": "sleep", "lid_seconds": 10, "headset": "in"}, 0x0A0A)],
)  # fmt: skip
def test_sense_words_are_the_c_table(values, arg):
    assert rq.pack_sense_arg(values) == arg and rq.sense_arg_ok(arg)
    assert rq.encode_override_values(values) == (None, arg)


@pytest.mark.parametrize(
    "values",
    [{"lid": "sleep", "lid_seconds": 121}, {"lid": "sleep", "lid_seconds": 0}, {"lid": "shut"}, {"headset": True}, {"lid_seconds": 5},
     {"lid": "open", "lid_seconds": 5}, {"headset": "in", "lid_seconds": 5}, {"lids": "open"}, {}],
)  # fmt: skip
def test_sense_values_that_change_nothing_or_are_out_of_range(values):
    with pytest.raises(ValueError):
        rq.encode_override_values(values)


def test_one_call_splits_into_the_field_block_and_the_sense_word():
    fields, arg = rq.encode_override_values({"slider": 7, "headset": "in"})
    assert fields == rq.encode_override_fields({"slider": 7}) and arg == 0x8
    assert rq.encode_override_values({"slider": 7}) == (fields, None)


@pytest.mark.parametrize("arg", [0, 0x0001, 0x0A00, 0x0A03, 0x000C, 0x0010, 0x7902, 0x10008])
def test_a_sense_word_the_app_refuses_is_not_encoded(arg):
    assert not rq.sense_arg_ok(arg)
    with pytest.raises(ValueError):
        rq.encode_request(rq.CMD_SENSE, nonce=NONCE, session=SESS, seq=4, arg=arg)


def test_sense_request_golden():
    raw = golden("request-sense.hex")
    req = rq.decode_request(raw)
    assert (req.cmd, req.nonce, req.seq, req.arg) == (rq.CMD_SENSE, NONCE, 4, 0x0A0A)
    assert rq.encode_request(rq.CMD_SENSE, nonce=NONCE, session=req.session, seq=4, arg=0x0A0A) == raw
    assert rq.MIN_MINOR[rq.CMD_SENSE] == 5 and rq.ALLOWED_RESULTS[rq.CMD_SENSE] == {rq.RESULT_OK}


def test_feed_request_and_mic_file_goldens():  # the same bytes the C helper is tested against
    raw, file = golden("request-feed.hex"), golden("feed-mic.hex")
    req = rq.decode_request(raw)
    assert (req.cmd, req.arg) == (rq.CMD_FEED, rq.FEED_MIC << rq.FEED_KIND_SHIFT | len(file))
    assert rq.encode_request(rq.CMD_FEED, nonce=req.nonce, session=req.session, seq=req.seq, arg=req.arg) == raw
    assert rq.build_mic_file(rq.MIC_RATE, struct.pack("<4h", 0, 1000, -1000, 32767)) == file
    assert rq.MIN_MINOR[rq.CMD_FEED] == 6
