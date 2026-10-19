"""Push one URL to FBI's Receive URL(s) listener (TCP 5000): big-endian u32 length + the bytes.

Accepts ONLY a :class:`probe.httpserve.LocalFileUrl` (a URL made by httpserve for a local file);
anything else, including a plain string that happens to look the same, is refused.
"""
from __future__ import annotations

import ipaddress
import socket
import struct
from collections.abc import Callable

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


def push(host: str, url: httpserve.LocalFileUrl, *, port: int = FBI_PORT, timeout: float = 5.0,
         connect: Callable[[str, int, float], socket.socket] | None = None) -> None:
    """Send exactly one URL to FBI; the console must be on a private or loopback address."""
    wire = encode(url)  # refuses before any socket opens
    address = ipaddress.ip_address(host)
    if not (address.is_private or address.is_loopback):
        raise RefusedUrl("FBI is only reached on a private LAN address")
    opener = connect or (lambda h, p, t: socket.create_connection((h, p), t))
    with opener(host, port, timeout) as sock:
        sock.sendall(wire)
