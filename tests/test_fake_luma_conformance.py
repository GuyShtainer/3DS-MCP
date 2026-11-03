"""The fakes behave like Luma3DS v13.4 (tio.c / net.c / gdb.c / gdb.h), pinned rule by rule, and the client survives them.

Each test names the source line it copies. If one fails, the fake drifted from Luma, not the other way round.
"""

from __future__ import annotations

import pytest

from tests.fakes import luma_rules as luma
from tests.fakes.files import FakeVFileStub
from threeds_mcp.files.vfile import (
    PWRITE_ESCAPED_MAX,
    VFileClient,
    VFileError,
    WirePathError,
    escape,
    frame,
    pieces,
    readback_matches,
    tail_status,
    wire_path,
)

PATH = "sdmc:/3ds-mcp/testapp/a.bin"


def meter(count: int) -> None:
    return None


def raw(stub: FakeVFileStub, payloads: list[bytes]) -> list[bytes]:
    """Send packets on one connection without the client; return each reply payload (the '+' acks dropped)."""
    sock = stub.connect("127.0.0.1", 0, 5.0)
    out = []
    try:
        for payload in payloads:
            sock.sendall(frame(payload))
            data = b""
            while not (b"#" in data and len(data) >= data.index(b"#") + 3):
                chunk = sock.recv(65536)
                if not chunk:
                    out.append(b"<closed>")
                    break
                data += chunk
            else:
                body = data.lstrip(b"+")
                out.append(body[1:body.index(b"#")])
                sock.sendall(b"+")
                continue
            break
    finally:
        sock.close()
    return out


def status_first(stub: FakeVFileStub, payloads: list[bytes]) -> list[bytes]:
    return raw(stub, [b"?", *payloads])[1:]


@pytest.fixture
def stub():
    s = FakeVFileStub({PATH: b"abc*def", "sdmc:/3ds-mcp/testapp/hash.bin": b"x#"})
    yield s
    s.close()


def client(stub, **kwargs) -> VFileClient:
    return VFileClient("127.0.0.1", connect=stub.connect, pause_s=0.0, **kwargs)


def hexpath(path: str) -> bytes:
    return path.encode().hex().encode()


def test_vfile_stat_is_not_a_luma_command_and_gets_an_empty_reply(stub):
    # tio.c:494-504 has no `stat`; tio.c:517-526 -> GDB_HandleUnsupported -> GDB_ReplyEmpty (gdb.c:191-194)
    assert status_first(stub, [b"vFile:stat:" + hexpath("/3ds-mcp/testapp/a.bin")]) == [b""]


def test_fstat_takes_a_hex_path_and_answers_f0_repeated(stub):
    # tio.c:380-390 (handler `Stat` registered as "fstat", tio.c:500); body tio.c:371-377
    assert status_first(stub, [b"vFile:fstat:" + hexpath("/3ds-mcp/testapp/a.bin")]) == [luma.STAT_REPLY]
    assert len(luma.STAT_REPLY) == 67
    assert status_first(stub, [b"vFile:fstat:" + hexpath("/3ds-mcp/testapp/none.bin")]) == [b"F-1,2"]


def test_a_path_with_the_scheme_or_a_colon_or_no_leading_slash_is_einval(stub):
    # tio.c:165-184 passes the bytes on; FS refuses them (Azahar path_parser.cpp:20,28) -> 0xE0E046BE -> EINVAL (tio.c:133)
    for bad in ("sdmc:/3ds-mcp/testapp/a.bin", "3ds-mcp/a.bin", "/3ds-mcp/a:b"):
        assert status_first(stub, [b"vFile:fstat:" + hexpath(bad)]) == [b"F-1,16"], bad
        assert status_first(stub, [b"vFile:unlink:" + hexpath(bad)]) == [b"F-1,16"], bad


def test_the_client_strips_the_scheme_and_refuses_what_is_still_not_a_path():
    assert wire_path("sdmc:/a/b.txt") == "/a/b.txt"
    assert wire_path("sdmc:/") == "/"
    assert wire_path("sdmc:/a/b/") == "/a/b"
    for bad in ("a/b", "sdmc:a", "sdmc:/a:b", ""):
        with pytest.raises(WirePathError):
            wire_path(bad)


def test_the_client_sends_fstat_with_the_scheme_stripped(stub):
    c = client(stub)
    assert c.stat(PATH).exists
    assert c.stat("sdmc:/3ds-mcp/testapp/none.bin").exists is False
    assert [r.exists for r in c.stat_many([PATH, "sdmc:/3ds-mcp/testapp/none.bin"])] == [True, False]
    assert stub.log and all(line.startswith(("vFile:fstat", "vFile:open")) for line in stub.log)
    assert stub.log[0] == "vFile:fstat:" + hexpath("/3ds-mcp/testapp/a.bin").decode()


def test_only_the_errnos_convert_result_can_make_are_ever_answered(stub):
    # tio.c:124-137 (+ EMFILE tio.c:223, EBADF for a bad fd); no EISDIR (21) and no 18
    assert luma.CONVERT_RESULT_ERRNOS == {2, 17, 22, 28, 91, 9999}
    replies = status_first(stub, [
        b"vFile:fstat:" + hexpath("/3ds-mcp/testapp/none.bin"),
        b"vFile:open:" + hexpath("/3ds-mcp/testapp") + b",0,1a4",  # a folder: a failed open, ENOENT here
        b"vFile:close:63",
        b"vFile:pread:63,10,0",
    ])
    assert replies == [b"F-1,2", b"F-1,2", b"F-1,9", b"F-1,9"]


def test_pread_count_is_capped_at_1010_and_the_header_counts_bytes_consumed():
    # tio.c:318-327: buf = GDB_BUF_LEN - 4 - 2 - 8; net.c:64 clamps the escape budget to the bytes read; tio.c:342-343 header = consumed
    assert luma.PREAD_MAX == 1010
    reply = luma.pread_reply(bytes(range(65, 91)) * 60, 0, 4096)
    assert reply.startswith(b"F%08x;" % 1010) and len(reply) == 10 + 1010


def test_a_final_escapable_byte_is_lost_exactly_as_net_c_64_does():
    for last in b"#$*}":
        data = b"ab" + bytes((last,))
        encoded, consumed = luma.escape_budget(data, 3)
        assert (encoded, consumed) == (b"ab", 2), chr(last)  # the byte needs 2 and the budget is 3 - 2 = 1 left
        assert luma.pread_reply(data, 2, 1) == b"F00000000;"  # a 1-byte read of it is the same as EOF
        assert luma.pread_reply(data, 2, 2) == b"F00000000;"
    # an escapable byte with another after it is returned
    assert luma.pread_reply(b"a*b", 1, 2) == b"F00000001;" + escape(b"*")
    # in the middle of a window the escaped bytes use up budget, so fewer bytes are consumed
    assert luma.pread_reply(b"****", 0, 4) == b"F00000002;" + escape(b"**")


def test_client_reads_whole_files_even_when_escapable_bytes_end_a_piece(stub):
    c = client(stub)
    assert c.read_file(PATH, meter) == b"abc*def"
    data = b"*" * 3000
    stub.files["sdmc:/3ds-mcp/testapp/stars.bin"] = data
    # all escapable: Luma returns 1 byte per 2-byte window or so; the last byte is lost for good
    assert c.read_file("sdmc:/3ds-mcp/testapp/stars.bin", meter) == data[:-1]


def test_a_final_escapable_byte_is_one_byte_missing_and_the_size_is_still_exact(stub):
    c = client(stub)
    p = "sdmc:/3ds-mcp/testapp/hash.bin"
    assert c.read_file(p, meter) == b"x"  # the file is b"x#": the last byte is lost
    assert tail_status(b"x") == "unverifiable"
    c2 = client(stub)
    stub.files[p] = b"x#y#"
    assert c2.read_file(p, meter) == b"x#y"
    assert tail_status(b"x#y#"[:3]) == "unverifiable"
    stub.files[p] = b"xy##"  # ends in an escapable byte that WAS returned, so one more escapable byte follows
    got = client(stub).read_file(p, meter)
    assert got == b"xy#" and tail_status(got) == "one_byte_missing"
    assert client(stub).file_size(p, meter, limit=1 << 20) == 4  # exact: n + 1


def test_file_size_probes_with_two_byte_reads_so_an_escapable_byte_cannot_hide_the_end(stub):
    for blob in (b"abcdef", b"*" * 7 + b"z", b"a#" * 40 + b"b", bytes(100), b"q", b"**" * 30):
        stub.files[PATH] = blob
        got = client(stub).file_size(PATH, meter, limit=1 << 20)
        assert got == len(blob), blob
    # the one case nothing can tell apart from a shorter file: a plain byte, then an escapable LAST byte (net.c:64)
    stub.files[PATH] = b"a#" * 40
    assert client(stub).file_size(PATH, meter, limit=1 << 20) == 79
    assert [line for line in stub.log if line.startswith("vFile:pread")]
    assert all(",2," in line for line in stub.log if line.startswith("vFile:pread"))


def test_pwrite_packet_must_have_its_hash_inside_the_1028_byte_receive_buffer(stub):
    # net.c:228-232 / gdb.h:153: otherwise the packet is malformed and the connection is dropped
    c = client(stub)
    fd = c.open(PATH, 0x1)
    assert c.pwrite(fd, 0, b"*" * (PWRITE_ESCAPED_MAX // 2)) == PWRITE_ESCAPED_MAX // 2
    with pytest.raises((OSError, Exception)):
        c.pwrite(fd, 0, b"*" * 600)  # 1200 escaped bytes
    assert luma.RECV_BUFFER == 1028


def test_pieces_keep_every_escaped_piece_inside_the_budget():
    for blob in (b"*" * 5000, b"#" * 1 + bytes(2000), bytes(range(256)) * 9, b""):
        parts = pieces(blob)
        assert b"".join(parts) == blob
        assert all(len(escape(part)) <= PWRITE_ESCAPED_MAX for part in parts)
    # worst-case packet: "$vFile:pwrite:" + 2-digit fd + "," + 8-digit offset + "," + escaped + "#"
    worst = len(b"$vFile:pwrite:") + 2 + 1 + 8 + 1 + PWRITE_ESCAPED_MAX
    assert worst <= luma.RECV_BUFFER - 1


def test_the_open_limit_is_32_and_a_close_does_not_give_one_back(stub):
    # gdb.h:26 MAX_TIO_OPEN_FILE; tio.c:223 numOpenTioFiles is never decremented by close (tio.c Close handler)
    open_packet = b"vFile:open:" + hexpath("/3ds-mcp/testapp/a.bin") + b",0,1a4"
    stat_packet = b"vFile:fstat:" + hexpath("/3ds-mcp/testapp/a.bin")
    packets = []
    for fd in range(3, 35):
        packets += [stat_packet, open_packet, b"vFile:close:%x" % fd]
    replies = status_first(stub, [*packets, stat_packet, open_packet])
    assert replies[-1] == b"F-1,18"  # EMFILE (24 decimal = 0x18)


def test_create_and_exclusive_on_an_existing_name_is_eexist(stub):
    # tio.c:261: FSUSER_CreateFile -> 0x082044BE -> EEXIST
    replies = status_first(stub, [
        b"vFile:fstat:" + hexpath("/3ds-mcp/testapp/a.bin"),
        b"vFile:open:" + hexpath("/3ds-mcp/testapp/a.bin") + b",a01,1a4",
    ])
    assert replies[1] == b"F-1,11"


def test_readback_tolerates_only_a_missing_final_escapable_byte():
    assert readback_matches(b"ab*", b"ab*") == (True, False)
    assert readback_matches(b"ab*", b"ab") == (True, True)
    assert readback_matches(b"abc", b"ab") == (False, False)
    assert readback_matches(b"ab*", b"xb") == (False, False)
