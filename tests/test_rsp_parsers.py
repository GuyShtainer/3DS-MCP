"""The catch-run parsers of gdb/rsp.py (KIT-PLAN 2.K1): stop, O, F, threads and memory-map text."""

from __future__ import annotations

import pytest

from threeds_mcp.gdb import rsp
from threeds_mcp.gdb.rsp import RspError


def test_parse_stop_registers_and_flags() -> None:
    reply = b"T05thread:p1.2;core:1;0:78563412;d:00100000;e:11000000;f:22000000;19:10000060;swbreak:;1a:0000000000000000;"
    stop = rsp.parse_stop(reply)
    assert stop.signal == 5 and stop.thread == "p1.2" and stop.core == 1 and stop.pid == 1
    assert stop.registers["r0"] == 0x12345678 and stop.registers["sp"] == 0x1000 and stop.registers["pc"] == 0x22
    assert stop.registers["cpsr"] == 0x60000010
    assert "swbreak" in stop.extra


def test_parse_stop_plain_and_bad() -> None:
    assert rsp.parse_stop(b"W00").signal == 0
    assert rsp.parse_stop(b"S0b").signal == 11
    for bad in (b"", b"E01", b"m00", b"T05thread:p1.2;0:1234;"):
        with pytest.raises(RspError):
            rsp.parse_stop(bad)


def test_parse_output() -> None:
    assert rsp.parse_output(b"O" + b"hi\n".hex().encode()) == "hi\n"
    for bad in (b"Oabc", b"Ozz", b"X00"):
        with pytest.raises(RspError):
            rsp.parse_output(bad)


def test_parse_file_io() -> None:
    io = rsp.parse_file_io(b"Fwrite,1,10a000,5")
    assert io.func == "write" and io.args == ("1", "10a000", "5")
    assert rsp.parse_file_io(b"Fopen,1000/6,2,1b6").args[0] == "1000/6"
    for bad in (b"F-1,58", b"F5", b"Fwrite,zz", b"Fwrite;1", b"X"):
        with pytest.raises(RspError):
            rsp.parse_file_io(bad)


def test_parse_threads_xml() -> None:
    text = '<?xml version="1.0"?><threads><thread id="p1.2" core="1" name="a"/><thread id="p1.3"/></threads>'
    got = rsp.parse_threads_xml(text)
    assert [t.id for t in got] == ["p1.2", "p1.3"] and got[0].core == 1 and got[1].core is None
    for bad in ("", "<threads><evil/></threads>", "<threads><thread/></threads>", "<threads>", "x" * 70000):
        with pytest.raises(RspError):
            rsp.parse_threads_xml(bad)


def test_parse_threads_xml_row_cap() -> None:
    with pytest.raises(RspError):
        rsp.parse_threads_xml("<threads>" + '<thread id="p1.1"/>' * 300 + "</threads>")


def test_parse_memory_map_xml() -> None:
    got = rsp.parse_memory_map_xml('<memory-map><memory type="ram" start="0x100000" length="0x4000"/></memory-map>')
    assert got == [rsp.MapRegion("ram", 0x100000, 0x4000)]
    for bad in ('<memory-map><memory type="ram"/></memory-map>', "<memory-map><x/></memory-map>", "junk"):
        with pytest.raises(RspError):
            rsp.parse_memory_map_xml(bad)
