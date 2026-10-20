"""The async RSP client's pure parts: framing, escaping, stop replies, osdata."""

import pytest

from threeds_mcp.gdb.bootinfo import parse_last_block
from threeds_mcp.gdb.rsp import (
    RspError,
    checksum,
    decode_memory,
    escape,
    frame,
    is_stop_reply,
    parse_cfw_version,
    parse_processes,
    stop_signal,
    unescape,
)


def test_frame_and_escape_round_trip():
    raw = bytes(range(256))
    assert unescape(escape(raw)) == raw
    assert b"#" not in escape(b"a#b") and b"$" not in escape(b"a$b")
    assert frame(b"OK") == b"$OK#" + b"%02x" % checksum(b"OK")


@pytest.mark.parametrize("reply, signal", [(b"S05", 5), (b"T0bthread:p1.2;", 11), (b"W00", 0), (b"X0b", 11)])
def test_stop_replies(reply, signal):
    assert is_stop_reply(reply) and stop_signal(reply) == signal


@pytest.mark.parametrize("reply", [b"OK", b"E01", b"", b"deadbeef", b"S", b"m<osdata/>"])
def test_not_stop_replies(reply):
    assert not is_stop_reply(reply) and stop_signal(reply) is None


def test_decode_memory():
    assert decode_memory(b"0a0b", 2) == b"\x0a\x0b"
    for bad in (b"E14", b"0a", b"zz00"):
        with pytest.raises(RspError):
            decode_memory(bad, 2)


def test_parse_processes_and_version():
    xml = ('<osdata type="processes"><item><column name="pid">42</column><column name="command">0MCPTEST</column></item>'
           '<item><column name="pid">11</column><column name="command">menu</column></item></osdata>')
    assert parse_processes(xml) == [(42, "0MCPTEST"), (11, "menu")]
    with pytest.raises(RspError):
        parse_processes("not xml")
    assert parse_cfw_version('<column name="version">Luma3DS v13.4</column>') == "v13.4"
    assert parse_cfw_version("Luma3DS 13.4") == "v13.4"
    assert parse_cfw_version("<osdata/>") == ""


def test_boot_txt_last_block_wins():
    text = "build_id=A\ng_frame_addr=0x10\n\nbuild_id=B\ng_frame_addr=%p\ng_ms_addr=0x2000\n\n"
    block = parse_last_block(text)
    assert block.build_id == "B" and block.addresses == {"g_ms": 0x2000}
    assert parse_last_block("build-id: X\n").build_id == "X"
    assert parse_last_block("").build_id == ""
