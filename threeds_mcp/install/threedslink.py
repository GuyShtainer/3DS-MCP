"""Our own sender of the 3dslink protocol (KIT-PLAN section 2.K4a): a ``.3dsx`` to the Homebrew Menu's network loader.

Protocol, read from the sources before it was coded (all integers are 32-bit little-endian):

* devkitPro ``3dslink`` host, ``host/src/main.c`` (github.com/devkitPro/3dslink, master): ``send3DSXFile`` (about lines 332-470) and
  ``main`` (about lines 565-650). ``NETLOADER_COMM_PORT`` is 17491 (line 39); the console listens, the host connects.
  1. connect TCP to the console, port 17491;
  2. send the name length, then the name (the file's base name, no path), then the file length (uncompressed);
  3. read a 4-byte answer: 0 is go; -1 could not create the file, -2 no space, -3 no memory (``send3DSXFile``'s switch);
  4. send the file as one zlib (deflate) stream cut into chunks, each ``length`` then bytes (the host reads 16 KiB of input
     and sends every non-empty output block; the stream ends with Z_FINISH);
  5. read a 4-byte answer (the host reads it and ignores its value);
  6. send the argument block: its length, then ``argv[0]`` (default ``sdmc:/3ds/<name>``) NUL, then each argument NUL (the
     host's ``cmdbuf`` is 3072 bytes);
  7. close the write side.
* With ``-s`` the host then listens on port 17491 (INADDR_ANY), accepts one connection and prints what arrives until it closes.
* libctru ``libctru/source/3dslink.c`` ``link3dsConnectToHost``: the app connects TCP to ``__3dslink_host`` (the host that sent
  it) on ``LINK3DS_COMM_PORT`` 17491 (``3dslink.h``) and ``dup2``s stdout and stderr onto that socket: raw bytes, no framing.

Differences from the host tool, on purpose: the stdio listener is opened BEFORE the connect (no race with a fast app); the
answers are decoded as real little-endian integers (the host's expression has an operator-precedence slip); every wait has a
bound. The console's address comes from the caller (the link target), never from a file of this repo.

Outcomes: :class:`NetloaderAbsent` nothing answered (nothing was sent); :class:`SendRefused` the console said no (a code);
:class:`SendLost` the connection broke before the file began (nothing started); :class:`SendUnsettled` it broke after the
file began and before the second answer or the argument block, so the app may be running.
"""

from __future__ import annotations

import socket
import struct
import time
import zlib
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Final

NETLOADER_PORT: Final = 17491
CHUNK: Final = 16 * 1024  # the host's ZLIB_CHUNK
CMD_CAP: Final = 3072  # the host's cmdbuf
MAX_ARGS: Final = 16
MAX_ARG_CHARS: Final = 128
CONNECT_TIMEOUT_S: Final = 5.0
ANSWER_TIMEOUT_S: Final = 30.0
STDIO_FIRST_S: Final = 10.0
ANSWER_TEXT: Final = {-1: "the loader could not create the file on the SD card", -2: "the console has no space for the file", -3: "the console has no memory for the file"}


class SendError(Exception):
    """Base of the sender's outcomes."""


class NetloaderAbsent(SendError):
    """No connection was made: the network loader is not open, or could not bind with the link up. Nothing was sent."""


class SendRefused(SendError):
    """The console answered the name and length with a nonzero code. Nothing started."""

    def __init__(self, code: int) -> None:
        super().__init__(ANSWER_TEXT.get(code, f"the console refused the file (answer {code})"))
        self.code = code


class SendLost(SendError):
    """The connection broke before any byte of the file was sent. Nothing started. ``loader_waiting`` is True when no
    connection to the console was made (the stdout listener could not bind), so the loader is still waiting."""

    def __init__(self, text: str, loader_waiting: bool = False) -> None:
        super().__init__(text)
        self.loader_waiting = loader_waiting


class SendUnsettled(SendError):
    """The connection broke after the file began: the app may have started."""


@dataclass
class SendResult:
    sent_bytes: int = 0
    compressed_bytes: int = 0
    chunks: int = 0
    stdio: list[str] = field(default_factory=list)  # lines the app wrote back (``stdio=True`` only)


def le32(value: int) -> bytes:
    return struct.pack("<I", value & 0xFFFFFFFF)


def arg_block(name: str, args: Sequence[str], argv0: str | None = None) -> bytes:
    """The argument block as the host builds it: length, ``argv[0]`` NUL, each argument NUL. Raises ValueError past the host's 3072 bytes."""
    body = (argv0 if argv0 is not None else f"sdmc:/3ds/{name}").encode() + b"\0" + b"".join(a.encode() + b"\0" for a in args)
    if len(body) + 4 > CMD_CAP:
        raise ValueError("the arguments are longer than the loader's 3072-byte block")
    return le32(len(body)) + body


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    out = b""
    while len(out) < count:
        got = sock.recv(count - len(out))
        if not got:
            raise ConnectionError("closed")
        out += got
    return out


def _answer(sock: socket.socket) -> int:
    return struct.unpack("<i", _recv_exact(sock, 4))[0]


def send_file(host: str, name: str, data: bytes, args: Sequence[str] = (), *, port: int = NETLOADER_PORT, stdio: bool = False,
              stdio_port: int = NETLOADER_PORT, sink: Callable[[str], None] | None = None, argv0: str | None = None,
              connect_timeout_s: float = CONNECT_TIMEOUT_S, answer_timeout_s: float = ANSWER_TIMEOUT_S,
              stdio_first_s: float = STDIO_FIRST_S, stdio_total_s: float = 20.0,
              on_file_start: Callable[[], None] | None = None) -> SendResult:
    """Send ``data`` as ``name`` and start it with ``args``. With ``stdio`` collect the app's output lines (also passed to ``sink``).

    ``name`` is a base name (no ``/``). Raises one of the :class:`SendError` outcomes; every socket is closed on the way out.
    """
    if not name or "/" in name or "\\" in name or "\0" in name or len(name.encode()) > 255:
        raise ValueError("name must be a base file name")
    block = arg_block(name, args, argv0)
    result = SendResult(sent_bytes=len(data))
    listener: socket.socket | None = None
    if stdio:
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("", stdio_port))
            listener.listen(1)
        except OSError as exc:
            listener.close()
            raise SendLost(f"the Mac could not listen on port {stdio_port} for the app's output ({exc.strerror or exc})", loader_waiting=True) from exc
    try:
        try:
            sock = socket.create_connection((host, port), timeout=connect_timeout_s)
        except OSError as exc:
            raise NetloaderAbsent(f"no connection on port {port}") from exc
        with sock:
            sock.settimeout(answer_timeout_s)
            phase = "before"  # before the file's first byte
            try:
                encoded = name.encode()
                sock.sendall(le32(len(encoded)) + encoded + le32(len(data)))
                code = _answer(sock)
                if code != 0:
                    raise SendRefused(code)
                phase = "file"
                if on_file_start is not None:
                    on_file_start()  # just before the first chunk: from here the file may land and the app may start
                comp = zlib.compressobj()
                pieces = (comp.compress(data[at : at + CHUNK]) for at in range(0, len(data), CHUNK))
                for out in (*pieces, comp.flush()):  # the flush tail too; each piece cut to the loader's 16 KiB receive buffer
                    for cut in range(0, len(out), CHUNK):
                        part = out[cut : cut + CHUNK]
                        sock.sendall(le32(len(part)) + part)
                        result.compressed_bytes += len(part)
                        result.chunks += 1
                _answer(sock)  # the host ignores its value
                sock.sendall(block)
                phase = "done"
                try:
                    sock.shutdown(socket.SHUT_WR)
                except OSError:
                    pass
            except (OSError, ConnectionError) as exc:
                if phase == "before":
                    raise SendLost("the connection broke before the file began") from exc
                raise SendUnsettled("the connection broke after the file began; the app may be running") from exc
        if listener is not None:
            _collect(listener, result, sink, stdio_first_s, stdio_total_s, _addresses(host))
        return result
    finally:
        if listener is not None:
            listener.close()


def _addresses(host: str) -> frozenset[str]:
    """The addresses ``host`` stands for: the only peer the app's output may come from."""
    try:
        return frozenset(str(info[4][0]) for info in socket.getaddrinfo(host, None, socket.AF_INET)) | {host}
    except OSError:
        return frozenset({host})


def _collect(listener: socket.socket, result: SendResult, sink: Callable[[str], None] | None, first_s: float, total_s: float,
             console: frozenset[str]) -> None:
    """Accept the app's stdio connection (waiting ``first_s`` for it) and copy its lines until it closes or ``total_s`` passes.
    Only a peer at the console's address counts: any other connection is closed and the wait goes on."""
    first_end = time.monotonic() + first_s
    while True:
        left = first_end - time.monotonic()
        if left <= 0:
            return  # the app never connected back: not an error, the run started
        listener.settimeout(left)
        try:
            conn, peer = listener.accept()
        except OSError:
            return
        if peer[0] in console:
            break
        conn.close()
    end = time.monotonic() + total_s
    pending = b""
    with conn:
        while True:
            left = end - time.monotonic()
            if left <= 0:
                break
            conn.settimeout(left)
            try:
                got = conn.recv(4096)
            except OSError:
                break
            if not got:
                break
            pending += got
            *lines, pending = pending.split(b"\n")
            for raw in lines:
                _line(raw, result, sink)
    if pending:
        _line(pending, result, sink)


def _line(raw: bytes, result: SendResult, sink: Callable[[str], None] | None) -> None:
    text = "".join(c if c.isprintable() else "?" for c in raw.decode("ascii", "replace").rstrip("\r"))
    result.stdio.append(text)
    if sink is not None:
        sink(text)


__all__ = ["NETLOADER_PORT", "NetloaderAbsent", "SendError", "SendLost", "SendRefused", "SendResult", "SendUnsettled", "arg_block", "send_file"]
