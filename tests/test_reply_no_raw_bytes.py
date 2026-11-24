"""R7 (review N6, K1-A N7): a catch tool's reply never carries a hex run longer than 16 bytes.

The checker lives in ``threeds_mcp.gdb.rawbytes`` so K1-B's tools call it on every reply they build; these tests show the check
itself fails on a 32-byte run, including one written as ``0x`` words.
"""
from __future__ import annotations

import pytest

from threeds_mcp.gdb.rawbytes import MAX_BYTES, RawBytesInReply, check_no_raw_bytes, longest_hex_run


def test_a_short_reply_passes():
    check_no_raw_bytes("pc=0x0010a2c4 sp=0x0fffff00 bytes 01 02 03 04")


def test_sixteen_bytes_pass():
    check_no_raw_bytes(" ".join(["ab"] * 16))
    assert longest_hex_run(" ".join(["ab"] * 16)) == MAX_BYTES


def test_a_fixture_reply_with_a_32_byte_run_fails():
    with pytest.raises(RawBytesInReply):
        check_no_raw_bytes("stack: " + "ab" * 32)


def test_0x_words_count_by_their_digits():
    """N7: five 0x words are 20 bytes; the old checker counted none of them (the ``0x`` broke every pair)."""
    with pytest.raises(RawBytesInReply):
        check_no_raw_bytes("stack: 0x01020304 0x05060708 0x090a0b0c 0x0d0e0f10 0x11121314")
    assert longest_hex_run("0x01020304 0x05060708") == 8
    check_no_raw_bytes("pc=0x0010a2c4 lr=0x0010a2c0 sp=0x0fffff00 r0=0x00000001")


def test_separators_do_not_hide_a_run():
    with pytest.raises(RawBytesInReply):
        check_no_raw_bytes(":".join(["ab"] * 20))
    with pytest.raises(RawBytesInReply):
        check_no_raw_bytes(", ".join(["0xabcd"] * 9))


def test_newline_joined_and_json_list_runs_are_found():
    """N-K1-1: the separators are whitespace, colons, commas, quotes and brackets, so a run cannot hide in a joined text or a JSON list."""
    import json

    words = ["ab"] * 20
    with pytest.raises(RawBytesInReply):
        check_no_raw_bytes("\n".join(words))
    with pytest.raises(RawBytesInReply):
        check_no_raw_bytes(json.dumps(words))
    with pytest.raises(RawBytesInReply):
        check_no_raw_bytes(json.dumps(["0x01020304"] * 5))
    check_no_raw_bytes("\n".join(["12 stdout: hello", "13 stdout: world", "14 stop: fault"]))
