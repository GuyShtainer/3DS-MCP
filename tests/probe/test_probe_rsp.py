import hashlib

import pytest

from probe import rsp
from probe.rsp import RspClient, Rule7Violation, VFileError


def client(rig):
    return RspClient("127.0.0.1", 4002, connect=rig.connect)


def test_framing_roundtrip_and_escapes():
    payload = b"a#b$c}d*e"
    assert rsp.unescape(rsp.escape(payload)) == payload
    framed = rsp.frame(rsp.escape(payload))
    assert framed.startswith(b"$") and framed[-3] == ord("#")
    assert int(framed[-2:], 16) == rsp.checksum(framed[1:-3])
    assert b"#" not in framed[1:-3] and b"$" not in framed[1:-3]


def test_session_commands(rig):
    with client(rig) as c:
        features = c.q_supported()
        assert features["PacketSize"] == "400"
        c.start_no_ack()
        c.enable_extended()
        names = [name for _, name in c.processes()]
        assert "0MCPTEST" in names
        assert "v13.4" in c.cfw_version()
        pid = next(p for p, n in c.processes() if n == "0MCPTEST")
        assert c.v_attach(pid) == b"S05"
        data = c.read_memory(0x00100000, 8)
        assert len(data) == 8
        assert c.detach() == b"OK"
    assert rig.stub.violations == []


def test_read_memory_is_chunked_at_512(rig):
    with client(rig) as c:
        with pytest.raises(rsp.RspError):
            c.read_memory(0x00100000, 600)  # beyond the fake's mapped range: second chunk errors
    assert any(line.startswith("m100000,200") for line in rig.stub.log)


def test_exists_before_open_and_missing_never_opened(rig):
    with client(rig) as c:
        with pytest.raises(VFileError):
            c.vfile.open("sdmc:/3ds-mcp/testapp/nope.txt")
        assert not any("vFile:open" in line for line in rig.stub.log)
        fd = c.vfile.open("sdmc:/3ds-mcp/testapp/boot.txt")
        assert c.vfile.pread(fd, 100, 0).startswith(b"build-id")
        c.vfile.close(fd)
    assert rig.stub.violations == []


def test_create_needs_parent_stat(rig):
    with client(rig) as c:
        with pytest.raises(VFileError):
            c.vfile.open("sdmc:/missing-dir/x.bin", rsp.O_WRONLY | rsp.O_CREAT)
        assert not any("vFile:open" in line for line in rig.stub.log)
        c.vfile.write_file("sdmc:/3ds-mcp/probe.bin", b"\x00#$}*" * 300 + b"\x01")  # a final #$*} is never read back (net.c:64)
        assert c.vfile.read_file("sdmc:/3ds-mcp/probe.bin") == b"\x00#$}*" * 300 + b"\x01"


def test_reconnect_at_30_opens(rig):
    with client(rig) as c:
        for _ in range(65):
            fd = c.vfile.open("sdmc:/3ds-mcp/testapp/boot.txt")
            c.vfile.close(fd)
        assert c.connections == 3  # initial + after 30 + after 60
    assert rig.stub.max_opens_seen <= 30


def test_max_opens_override_gives_emfile_on_33rd_fresh_connection_only(rig):
    with client(rig) as c:
        c.vfile.exists("sdmc:/3ds-mcp/testapp/boot.txt")
        c.vfile.set_probe_max_opens(100)
        for _ in range(32):
            c.vfile.close(c.vfile.open("sdmc:/3ds-mcp/testapp/boot.txt"))
        with pytest.raises(VFileError) as error:
            c.vfile.open("sdmc:/3ds-mcp/testapp/boot.txt")
        assert error.value.errno == rsp.ERRNO_EMFILE
        c.reconnect()
        c.vfile.close(c.vfile.open("sdmc:/3ds-mcp/testapp/boot.txt"))  # opens again after reconnect
        with pytest.raises(Rule7Violation):
            c.vfile.set_probe_max_opens(100)  # not fresh any more


def test_pipelined_stats_in_order(rig):
    with client(rig) as c:
        paths = ["sdmc:/3ds-mcp/testapp/boot.txt", "sdmc:/nope-a", "sdmc:/3ds-mcp", "sdmc:/nope-b",
                 "sdmc:/3ds-mcp/testapp/frames.csv", "sdmc:/nope-c", "sdmc:/luma"]
        assert c.vfile.exists_many(paths) == [True, False, True, False, True, False, True]


def test_big_file_roundtrip_sha1(rig):
    blob = bytes(range(256)) * 1024
    with client(rig) as c:
        c.vfile.write_file("sdmc:/3ds-mcp/probe.bin", blob)
        back = c.vfile.read_file("sdmc:/3ds-mcp/probe.bin", chunk=4096)
        assert hashlib.sha1(back).digest() == hashlib.sha1(blob).digest()
        c.vfile.unlink("sdmc:/3ds-mcp/probe.bin", owned={"sdmc:/3ds-mcp/probe.bin"})
    assert rig.console.unlinked == ["sdmc:/3ds-mcp/probe.bin"]
