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


# ---- R3: the one socket thread, no acks from the client, D;pid, vKill, the pwrite bound ----------------------------------
import socket as _socket
import threading as _threading

import anyio

from tests.fakes.gdb import FakeRspStub
from tests.fakes.luma_loop import LumaSocketThread
from threeds_mcp.files.vfile import checksum


def _read_reply(sock: _socket.socket, timeout: float = 2.0) -> bytes:
    sock.settimeout(timeout)
    data = b""
    while b"#" not in data or len(data) < data.index(b"#") + 3:
        chunk = sock.recv(4096)
        if not chunk:
            return b"<closed>"
        data += chunk
    return data


def test_luma_net_c_194_213_a_lone_plus_pins_the_single_socket_thread():
    # net.c:194-213 + server.c: one thread; a lone '+' makes it block on that socket until the same client sends again
    loop = LumaSocketThread()
    a, b = FakeVFileStub({PATH: b"x"}, loop=loop), FakeVFileStub({PATH: b"x"}, loop=loop)
    try:
        s1 = a.connect("127.0.0.1", 0, 5.0)
        s1.sendall(frame(b"?"))
        assert b"W00" in _read_reply(s1)
        s1.sendall(b"+")  # the lone ack
        s2 = b.connect("127.0.0.1", 0, 0.5)
        s2.sendall(frame(b"?"))
        with pytest.raises(_socket.timeout):
            _read_reply(s2, 0.5)  # starved while s1 holds the thread
        s1.sendall(frame(b"?"))  # the same client sends again: the thread is free
        assert b"W00" in _read_reply(s2, 3.0)
        s1.close()
        s2.close()
    finally:
        a.close()
        b.close()


def test_luma_net_c_197_a_plus_in_noack_mode_drops_the_connection(stub):
    sock = stub.connect("127.0.0.1", 0, 5.0)
    try:
        sock.sendall(frame(b"QStartNoAckMode"))
        assert b"OK" in _read_reply(sock)
        sock.sendall(frame(b"?"))  # net.c:253-257: this one is still acked, then NoAck starts
        assert _read_reply(sock).startswith(b"+")
        sock.sendall(b"+")
        sock.settimeout(2.0)
        assert sock.recv(10) == b""  # dropped
    finally:
        sock.close()


def test_the_vfile_client_never_sends_an_ack_and_negotiates_noack(stub):
    sent: list[bytes] = []

    def spy(host, port, timeout):
        real = stub.connect(host, port, timeout)

        class Spy:
            def __getattr__(self, name):
                return getattr(real, name)

            def sendall(self, data):
                sent.append(bytes(data))
                return real.sendall(data)

        return Spy()

    c = VFileClient("127.0.0.1", connect=spy, pause_s=0.0)
    assert c.read_file(PATH, meter) == b"abc*def"
    assert stub.noack_requests == 1 and c.no_ack
    assert all(chunk.startswith(b"$") for chunk in sent), sent  # nothing but whole packets: no '+', no '-'


def test_a_bad_checksum_from_the_stub_raises_and_sends_nothing(stub):
    received: list[bytes] = []
    a, b = _socket.socketpair()

    def fake_luma():
        try:
            while True:
                data = b.recv(4096)
                if not data:
                    return
                received.append(data)
                b.sendall(b"+$W00#00")  # wrong checksum on purpose (net.c:219-227 would otherwise get a '-' from a naive client)
        except OSError:
            return

    _threading.Thread(target=fake_luma, daemon=True).start()
    c = VFileClient("127.0.0.1", connect=lambda host, port, timeout: a, pause_s=0.0, timeout=2.0)
    with pytest.raises(Exception, match="bad checksum"):
        c.stat(PATH)
    c.close()
    b.close()
    assert received and all(chunk.startswith(b"$") for chunk in received), received  # no '-' and no '+' ever


def test_the_pwrite_bound_keeps_the_worst_packet_inside_the_receive_buffer():
    # R3-m4, net.c:242: '#' and its 2 digits must fit the 1028-byte buffer (gdb.h:153)
    assert PWRITE_ESCAPED_MAX == 980
    assert luma.worst_pwrite_packet_size(PWRITE_ESCAPED_MAX) <= luma.RECV_BUFFER
    assert luma.worst_pwrite_packet_size(PWRITE_ESCAPED_MAX) <= 1028
    assert luma.worst_pwrite_packet_size(1001) > 1028  # the old bound counted the '#' but not its two checksum digits


async def _gdb_exchange(port: int, payloads: list[bytes], wait: float = 1.0) -> list[bytes]:
    out = []
    async with await anyio.connect_tcp("127.0.0.1", port) as stream:
        for payload in payloads:
            await stream.send(frame(payload))
            data = b""
            with anyio.move_on_after(wait):
                while data.count(b"#") < 1 or len(data) < data.index(b"#") + 3:
                    data += await stream.receive(4096)
            out.append(data[data.index(b"$") + 1:data.index(b"#")] if b"$" in data else b"<none>")
    return out


@pytest.mark.anyio
async def test_a_vfile_session_gone_idle_does_not_starve_the_debugger_port(stub):
    # R3-B1 end to end: net.c:194-213 + server.c. After a vFile read the client is idle; port 4000's qSupported must still answer.
    loop = LumaSocketThread()
    vstub = FakeVFileStub({PATH: b"abc*def"}, loop=loop)
    gstub = FakeRspStub(loop=loop)
    try:
        c = VFileClient("127.0.0.1", connect=vstub.connect, pause_s=0.0)
        await anyio.to_thread.run_sync(lambda: c.read_file(PATH, meter))  # the session now sits idle, connection still open
        async with gstub.serving():
            replies = await _gdb_exchange(gstub.port, [b"qSupported:multiprocess+"], wait=1.5)
        assert replies[0].startswith(b"PacketSize=400"), replies
        c.close()
    finally:
        vstub.close()


@pytest.mark.anyio
async def test_luma_debug_c_155_bare_d_after_multiprocess_is_refused_and_d_pid_detaches():
    stub = FakeRspStub()
    async with stub.serving():
        got = await _gdb_exchange(stub.port, [b"qSupported:multiprocess+", b"!", b"vAttach;2a", b"D", b"D;2a"])
    assert got[2:] == [b"S05", b"E8a", b"OK"]  # the bare D detached nothing: the D;pid did
    assert stub.count("detach") == 1


@pytest.mark.anyio
async def test_luma_debug_c_173_k_has_no_reply_and_vkill_answers_ok():
    stub = FakeRspStub()
    async with stub.serving():
        got = await _gdb_exchange(stub.port, [b"qSupported:multiprocess+", b"!", b"vAttach;2a", b"k"], wait=0.3)
        assert got[3] == b"<none>" and stub.count("kill") == 1
    stub = FakeRspStub()
    async with stub.serving():
        got = await _gdb_exchange(stub.port, [b"qSupported:multiprocess+", b"!", b"vAttach;2a", b"vKill;2a"])
    assert got[3] == b"OK" and stub.count("kill") == 1


# ---- R4: noAckSent survives a close (server.c:181-215); m after a detach is E0e (gdb.c:156-157, mem.c:179-181) -----------------
def _wait_contexts_free(loop: LumaSocketThread) -> None:
    import time as _time
    deadline = _time.monotonic() + 3.0
    while loop._busy and _time.monotonic() < deadline:  # the stub notices the close on its own thread
        _time.sleep(0.01)
    assert not loop._busy


def _leave_noack_pending(stub: FakeVFileStub) -> None:
    """A connection whose LAST packet is QStartNoAckMode, then closes: query.c:115-119 leaves noAckSent set on its context."""
    sock = stub.connect("127.0.0.1", 0, 5.0)
    try:
        sock.sendall(frame(b"QStartNoAckMode"))
        assert b"OK" in _read_reply(sock)
    finally:
        sock.close()
    _wait_contexts_free(stub.loop)


def test_luma_server_c_181_noacksent_survives_the_close_and_the_next_connection_gets_one_ack_then_none():
    stub = FakeVFileStub({PATH: b"x"})
    try:
        _leave_noack_pending(stub)
        sock = stub.connect("127.0.0.1", 0, 5.0)  # the lowest free context: the same one
        try:
            sock.sendall(frame(b"?"))
            assert _read_reply(sock).startswith(b"+")  # net.c:243-251: the first packet is acked, net.c:253-257 turns NoAck on
            sock.sendall(frame(b"?"))
            second = _read_reply(sock)
            assert second.startswith(b"$"), second  # no '+' from the second packet on
        finally:
            sock.close()
    finally:
        stub.close()


def test_the_vfile_client_survives_a_context_left_in_noack_and_re_arms_nothing_it_cannot_read():
    # R4-M1: with a required '+' the QStartNoAckMode reply was swallowed by the ack hunt and the read timed out, every time.
    stub = FakeVFileStub({PATH: b"abc*def"})
    try:
        _leave_noack_pending(stub)
        for _ in range(2):  # the client's own QStartNoAckMode re-arms the flag on close: the second run meets it again
            c = VFileClient("127.0.0.1", connect=stub.connect, pause_s=0.0, timeout=2.0)
            assert c.read_file(PATH, meter) == b"abc*def"
            c.close()
            _wait_contexts_free(stub.loop)
    finally:
        stub.close()


@pytest.mark.anyio
async def test_a_gdb_client_and_a_vfile_client_both_work_after_a_connection_closed_right_after_qstartnoackmode():
    from threeds_mcp.gdb.rsp import RspStream
    loop = LumaSocketThread()
    vstub = FakeVFileStub({PATH: b"abc*def"}, loop=loop)
    gstub = FakeRspStub(loop=loop)
    try:
        await anyio.to_thread.run_sync(_leave_noack_pending, vstub)
        async with gstub.serving():
            async with await anyio.connect_tcp("127.0.0.1", gstub.port) as stream:
                rsp = RspStream(stream)
                assert (await rsp.transact("qSupported:multiprocess+", 2.0)).startswith(b"PacketSize=400")
                assert await rsp.transact("QStartNoAckMode", 2.0) == b"OK"
                assert await rsp.transact("!", 2.0) == b"OK"
            await anyio.to_thread.run_sync(_wait_contexts_free, loop)
            c = VFileClient("127.0.0.1", connect=vstub.connect, pause_s=0.0, timeout=2.0)
            assert await anyio.to_thread.run_sync(lambda: c.read_file(PATH, meter)) == b"abc*def"
            c.close()
    finally:
        vstub.close()


@pytest.mark.anyio
async def test_c_on_a_gdb_context_left_in_noack_returns_without_waiting_for_a_plus():
    # R5-M1: net.c:253-257 + server.c:181-215: noAckSent survives a close, so a fresh connection on that context gets no '+' from
    # its second packet on; `c` has no reply until a stop, so send_only must not wait for an ack once a '$' was taken as a reply.
    from threeds_mcp.gdb.rsp import RspStream
    loop = LumaSocketThread()
    vstub = FakeVFileStub({PATH: b"abc*def"}, loop=loop)
    gstub = FakeRspStub(loop=loop)
    try:
        await anyio.to_thread.run_sync(_leave_noack_pending, vstub)
        async with gstub.serving():
            async with await anyio.connect_tcp("127.0.0.1", gstub.port) as stream:
                rsp = RspStream(stream)
                await rsp.transact("?", 2.0)
                assert (await rsp.transact("qSupported:multiprocess+", 2.0)).startswith(b"PacketSize=400")
                assert await rsp.transact("!", 2.0) == b"OK"
                await rsp.transact("vAttach;2a", 2.0)
                assert rsp.no_ack
                await rsp.send_only("c", 1.5)  # raised RspTimeout before the fix
    finally:
        vstub.close()


@pytest.mark.anyio
async def test_luma_mem_c_179_m_with_nothing_attached_is_e0e_before_vattach_and_after_a_detach():
    stub = FakeRspStub()
    stub.memory[0x100000] = bytes(range(16))
    async with stub.serving():
        got = await _gdb_exchange(
            stub.port, [b"qSupported:multiprocess+", b"!", b"m100000,4", b"vAttach;2a", b"m100000,4", b"D;2a", b"m100000,4"])
    assert got[2] == b"E0e"  # never attached
    assert got[4] == b"00010203"  # attached: answered
    assert got[6] == b"E0e"  # gdb.c:156-157 the detach cleared the debug handle; mem.c:179-181
