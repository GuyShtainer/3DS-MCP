"""The guard's and the link client's socket checks, and the guard's keyboard read, work for a descriptor at or above FD_SETSIZE (1024).

Found 2026-12-02: late in the full suite the guard's accepted socket was past 1023, ``select.select`` raised
ValueError, and a confirm came back "internal error: ValueError" (a "no") although the user pressed y.
"""

import os
import resource
import socket
import time
from collections.abc import Iterator

import pytest

from threeds_mcp.guard import GuardServer, TtyKeys
from threeds_mcp.link import frames
from threeds_mcp.link.client import LinkClient

HIGH_FD = 1100  # past FD_SETSIZE (1024) with room to spare


@pytest.fixture
def filled_descriptors() -> Iterator[None]:
    """Every descriptor below ``HIGH_FD`` is taken, so the next ones opened are at or above it."""
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    wanted = HIGH_FD + 64
    if hard != resource.RLIM_INFINITY and hard < wanted:
        pytest.skip(f"the hard descriptor limit {hard} is below {wanted}")
    resource.setrlimit(resource.RLIMIT_NOFILE, (max(soft, wanted), hard))
    fillers: list[int] = []
    try:
        while (probe := os.open(os.devnull, os.O_RDONLY)) < HIGH_FD:
            fillers.append(probe)
        os.close(probe)
        yield
    finally:
        for fd in fillers:
            os.close(fd)
        resource.setrlimit(resource.RLIMIT_NOFILE, (soft, hard))


@pytest.fixture
def high_socketpair(filled_descriptors: None) -> Iterator[tuple[socket.socket, socket.socket]]:
    """A connected socket pair whose descriptors are both at or above ``HIGH_FD``."""
    pair = socket.socketpair()
    try:
        assert min(pair[0].fileno(), pair[1].fileno()) >= HIGH_FD - 1
        yield pair
    finally:
        for end in pair:
            end.close()


def test_client_gone_reads_a_high_descriptor_as_open_then_gone(high_socketpair):
    guard_end, client_end = high_socketpair
    assert guard_end.fileno() >= 1024
    assert GuardServer._client_gone(guard_end) is False  # the peer is open and silent
    client_end.send(b"x")
    assert GuardServer._client_gone(guard_end) is False  # data waiting is not a close
    guard_end.recv(1)
    client_end.close()
    assert GuardServer._client_gone(guard_end) is True  # EOF waiting: the client is gone


def test_an_upload_error_poll_reads_a_high_descriptor(high_socketpair):
    client_end, _console_end = high_socketpair
    client = LinkClient("localhost", 0, bytes(frames.KEY_LEN))
    client._sock = client_end  # connected by hand: no handshake is needed to ask "is a frame waiting?"
    assert client.poll_console_error() is None  # nothing waiting: the upload goes on


def test_the_keyboard_is_read_on_a_high_descriptor(filled_descriptors):
    """Found 2026-12-24 in the full suite: the guard window's keyboard read was the last ``select.select`` left."""
    master, slave = os.openpty()
    try:
        assert slave >= 1024
        with os.fdopen(slave, "r", closefd=False) as stream, TtyKeys(stream) as keys:
            began = time.monotonic()
            assert keys.poll(0.05) is None
            assert 0.04 <= time.monotonic() - began < 5  # the timeout is in seconds, and it is waited
            os.write(master, b"y")
            assert keys.poll(5.0) == "y"
    finally:
        os.close(master)
        os.close(slave)
