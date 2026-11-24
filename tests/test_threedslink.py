"""KIT-PLAN 2.K4a-2: our 3dslink sender against a fake network loader (no console)."""

from __future__ import annotations

import socket
import struct
import threading

import pytest

from tests.fakes.netloader import FakeNetloader
from threeds_mcp.install import threedslink as tl


def test_a_file_arrives_whole_with_its_args():
    fake = FakeNetloader()
    data = bytes(range(256)) * 300  # several chunks
    result = tl.send_file("127.0.0.1", "app.3dsx", data, ["a", "b c"], port=fake.port)
    fake.thread.join(5)
    assert fake.name == b"app.3dsx" and fake.file == data and fake.length == len(data)
    assert fake.args == ["sdmc:/3ds/app.3dsx", "a", "b c"]
    assert result.sent_bytes == len(data) and result.chunks >= 1


def test_arg_block_is_capped_and_little_endian():
    assert tl.arg_block("x.3dsx", [])[:4] == struct.pack("<I", len(b"sdmc:/3ds/x.3dsx\0"))
    with pytest.raises(ValueError):
        tl.arg_block("x.3dsx", ["a" * 128] * 30)


def test_nothing_listening_is_netloader_absent():
    free = socket.socket()
    free.bind(("127.0.0.1", 0))
    port = free.getsockname()[1]
    free.close()
    with pytest.raises(tl.NetloaderAbsent):
        tl.send_file("127.0.0.1", "a.3dsx", b"x", port=port, connect_timeout_s=1)


@pytest.mark.parametrize("code", [-1, -2, -3])
def test_a_refusal_carries_its_code(code):
    fake = FakeNetloader(answer=code)
    with pytest.raises(tl.SendRefused) as info:
        tl.send_file("127.0.0.1", "a.3dsx", b"x", port=fake.port)
    assert info.value.code == code


def test_cut_before_the_file_is_lost_and_after_it_is_unsettled():
    fake = FakeNetloader(cut_after="name")
    with pytest.raises(tl.SendLost):
        tl.send_file("127.0.0.1", "a.3dsx", b"x" * 100, port=fake.port)
    fake = FakeNetloader(cut_after="file")
    with pytest.raises(tl.SendUnsettled):
        tl.send_file("127.0.0.1", "a.3dsx", b"x" * 100, port=fake.port)


@pytest.mark.parametrize("name", ["", "a/b.3dsx", "a\0b"])
def test_a_bad_name_is_refused_before_any_socket(name):
    with pytest.raises(ValueError):
        tl.send_file("127.0.0.1", name, b"x", port=1)


def test_stdio_lines_come_back():
    fake = FakeNetloader()
    probe = socket.socket()
    probe.bind(("127.0.0.1", 0))
    sport = probe.getsockname()[1]
    probe.close()
    lines: list[str] = []

    def app() -> None:  # the app connects back to the sender's port once the send is done
        fake.thread.join(5)
        for _ in range(50):
            try:
                with socket.create_connection(("127.0.0.1", sport), timeout=1) as c:
                    c.sendall(b"hello\nargc=2\n")
                return
            except OSError:
                threading.Event().wait(0.1)

    t = threading.Thread(target=app)
    t.start()
    result = tl.send_file("127.0.0.1", "a.3dsx", b"x", port=fake.port, stdio=True, stdio_port=sport, sink=lines.append, stdio_first_s=5)
    t.join(5)
    assert result.stdio == ["hello", "argc=2"] == lines


def test_random_bytes_never_make_a_chunk_over_16_kib():
    """Random data does not compress: zlib gives out more than 16 KiB at once. The loader's buffer is 16 KiB."""
    import random

    data = random.Random(7).randbytes(64 * 1024)
    fake = FakeNetloader()
    result = tl.send_file("127.0.0.1", "a.3dsx", data, port=fake.port)
    fake.thread.join(5)
    assert fake.oversize == 0 and fake.file == data and result.chunks >= 4


def test_a_stranger_cannot_put_lines_into_stdout():
    """Only the console's address counts: a connection from another address is closed and its lines never reach the result."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)
    port = listener.getsockname()[1]

    def stranger() -> None:  # this machine is not the console (203.0.113.9 is): its connection is the stranger's
        with socket.create_connection(("127.0.0.1", port), timeout=2) as c:
            c.sendall(b"evil\n")
            threading.Event().wait(0.3)

    t = threading.Thread(target=stranger)
    t.start()
    result = tl.SendResult()
    got: list[str] = []
    tl._collect(listener, result, got.append, 1.0, 2.0, frozenset({"203.0.113.9"}))
    t.join(5)
    listener.close()
    assert result.stdio == [] and got == []
