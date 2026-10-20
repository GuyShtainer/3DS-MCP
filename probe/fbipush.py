"""Push one URL to FBI's Receive URL(s) listener (TCP 5000): big-endian u32 length + the bytes.

Accepts ONLY a :class:`probe.httpserve.LocalFileUrl` (a URL made by httpserve for a local file);
anything else, including a plain string that happens to look the same, is refused.
"""
from __future__ import annotations

import ipaddress
import socket
import struct
import time
from collections.abc import Callable
from dataclasses import dataclass

from probe import httpserve

FBI_PORT = 5000
URL_TERMINATOR = b"\n"  # FBI splits the received text into URLs at newlines


class RefusedUrl(ValueError):
    """The URL was not produced by httpserve for a local file."""


def encode(url: httpserve.LocalFileUrl) -> bytes:
    """The wire bytes: u32 big-endian length, then the URL and its newline."""
    if not httpserve.is_issued(url):
        raise RefusedUrl("fbipush accepts only a URL object built by httpserve for a local file")
    body = str(url).encode() + URL_TERMINATOR
    return struct.pack(">I", len(body)) + body


@dataclass(frozen=True)
class AckRecord:
    """What FBI sent back on the held connection: ``byte`` is the ack byte, or None when the connection was
    closed without one (``closed`` is then True).  ``t`` is on the push's timer."""

    t: float
    byte: int | None
    closed: bool = False


class HeldPush:
    """The push connection kept open (E4 ``--hold``): FBI sends one ack byte when its install action ends.

    The connection is closed by :meth:`close` (or leaving the ``with`` block); until then FBI sees the push as
    still in progress.  ``t_push`` is the timer reading right after the last byte was sent."""

    def __init__(self, sock: socket.socket, t_push: float, timer: Callable[[], float]):
        self.sock, self.t_push, self._timer = sock, t_push, timer
        self.ack: AckRecord | None = None

    def wait_ack(self, timeout: float) -> AckRecord | None:
        """Wait up to ``timeout`` seconds (real time) for the ack byte; None = nothing yet, connection open."""
        if self.ack is not None:
            return self.ack
        self.sock.settimeout(max(timeout, 0.001))
        try:
            data = self.sock.recv(1)
        except (TimeoutError, socket.timeout):
            return None
        except OSError:
            self.ack = AckRecord(self._timer(), None, closed=True)
            return self.ack
        self.ack = AckRecord(self._timer(), data[0] if data else None, closed=not data)
        return self.ack

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self) -> HeldPush:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def push(host: str, url: httpserve.LocalFileUrl, *, port: int = FBI_PORT, timeout: float = 5.0,
         connect: Callable[[str, int, float], socket.socket] | None = None, hold: bool = False,
         timer: Callable[[], float] = time.monotonic) -> HeldPush | None:
    """Send exactly one URL to FBI; the console must be on a private or loopback address.

    Without ``hold`` the connection is closed right after the send and nothing is returned (the census).  With
    ``hold`` the connection stays open and a :class:`HeldPush` is returned, so the caller can log t(ack) and the
    ack byte FBI sends when its install action ends."""
    wire = encode(url)  # refuses before any socket opens
    address = ipaddress.ip_address(host)
    if not (address.is_private or address.is_loopback):
        raise RefusedUrl("FBI is only reached on a private LAN address")
    opener = connect or (lambda h, p, t: socket.create_connection((h, p), t))
    if not hold:
        with opener(host, port, timeout) as sock:
            sock.sendall(wire)
        return None
    sock = opener(host, port, timeout)
    try:
        sock.sendall(wire)
    except BaseException:
        sock.close()
        raise
    return HeldPush(sock, timer(), timer)
