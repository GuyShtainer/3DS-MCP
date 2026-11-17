"""`3ds-mcp rosalina check`: version go/no-go over a fake debugger stream, and the three-name card report."""

import io
import ftplib

import pytest

from tests.rosalina.test_cxi import make_file
from tests.rosalina.test_install import FakeFtp, module
from threeds_mcp import cli
from threeds_mcp.gdb.rsp import frame
from threeds_mcp.rosalina import check, install

PINS = check.Pins("v13.4", "b3282131c4c091cfa9a57d59c1b6fc67f08a3a3f")


class FakeStream:
    """A byte stream that answers each RSP request with the canned reply (acks every packet)."""

    def __init__(self, version_text):
        self.version_text = version_text
        self.incoming = b""
        self.closed = False
        self.sent = []

    async def send(self, data):
        self.sent.append(data)
        payload = data[1:data.index(b"#")]
        if payload == b"?":
            reply = b"W00"
        elif payload.startswith(b"qSupported"):
            reply = b"PacketSize=1000"
        elif payload == b"!":
            reply = b"OK"
        elif payload.startswith(b"qXfer:osdata:read::"):
            reply = b'l<osdata><item><column name="type">cfwversion</column></item></osdata>'
        else:
            reply = b"l" + self.version_text.encode()
        self.incoming += b"+" + frame(reply)

    async def receive(self, max_bytes=65536):
        if not self.incoming:
            raise check.anyio.EndOfStream
        chunk, self.incoming = self.incoming[:max_bytes], self.incoming[max_bytes:]
        return chunk

    async def aclose(self):
        self.closed = True


def connector_for(text):
    stream = FakeStream(text)

    async def connect(host, port):
        return stream

    return connect, stream


def args(sd=None, ftp=None):
    return type("A", (), {"sd": sd, "ftp": ftp})()


def run(text, **kw):
    connect, stream = connector_for(text)
    out, err = io.StringIO(), io.StringIO()
    code = check.run_check(args(**kw), out, err, "127.0.0.1", PINS, connect)
    return code, out.getvalue(), err.getvalue(), stream


def test_pinned_version_is_go():
    code, out, _, stream = run("Luma3DS v13.4")
    assert code == 0 and out.startswith("GO") and stream.closed


@pytest.mark.parametrize("text", ["Luma3DS v13.3", "Luma3DS v13.4-2-gabcdef0", "Luma3DS v14.0"])
def test_other_version_is_no_go(text):
    code, out, _, _ = run(text)
    assert code == 1 and out.startswith("NO-GO")


def test_debugger_off_is_no_go():
    async def refuse(host, port):
        raise ConnectionRefusedError

    out = io.StringIO()
    code = check.run_check(args(), out, io.StringIO(), "127.0.0.1", PINS, refuse)
    assert code == 1 and "debugger is off" in out.getvalue()


def test_card_report_lists_three_names_and_flags_a_cut_swap(tmp_path):
    card = tmp_path / "card"
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card, ".new").write_bytes(make_file())
    module(card, ".bak").write_bytes(b"old")
    code, out, _, _ = run("Luma3DS v13.4", sd=str(card))
    assert code == 1
    assert "rosalina.cxi: absent" in out and "rosalina.cxi.bak: 3 bytes" in out
    assert "a swap was cut; run the install again" in out


def test_card_report_healthy_over_ftp():
    ftp = FakeFtp({"/luma/sysmodules/rosalina.cxi": b"abc"})
    ftp.dirs.add("/luma/sysmodules")
    out = io.StringIO()
    connect, _ = connector_for("Luma3DS v13.4")
    code = check.run_check(args(ftp="192.0.2.9:5000"), out, io.StringIO(), "127.0.0.1", PINS, connect, lambda h, p: ftp)
    assert code == 0 and "rosalina.cxi: 3 bytes" in out.getvalue() and "rosalina.cxi.new: absent" in out.getvalue()


def test_read_pins_reads_the_project_file():
    pins = check.read_pins()
    assert pins.tag == "v13.4" and pins.commit.startswith("b3282131")


def test_cli_check_without_a_console_address_says_so(capsys):
    assert cli.main(["rosalina", "check"]) == 1
    assert "no console address" in capsys.readouterr().err
