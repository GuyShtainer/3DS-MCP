"""The one-shot CIA HTTP server (PLAN 7.4).

Bind: an RFC 1918 or loopback address only (never a wildcard), OS-chosen port. Peer: only the console's IP;
any other peer is closed with no bytes and counted. Requests: GET of ``/<128-bit token>/<basename>`` only; HEAD,
Range, any other method or path: closed with no bytes. One file, served once: after one complete delivery, or the
first short one, the server accepts nothing more. FBI's http code sends only GET, no Range (A12, notes).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import ipaddress
import os
import secrets
import shutil
import socket
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType

CHUNK = 16384
REQUEST_LIMIT = 8192
REQUEST_TIMEOUT_S = 5.0
SEND_STALL_S = 20.0  # no progress for this long counts as a short delivery
CLOSE_WAIT_S = 10.0  # after the last byte and our EOF, how long we wait for the client's orderly close
MAX_CIA_BYTES = 64 << 20


class ServeError(Exception):
    """The server cannot be set up safely."""


@dataclass(frozen=True)
class Delivery:
    """What was sent: ``complete`` only when every byte was written and flushed; ``sha1`` only then."""

    bytes_sent: int
    complete: bool
    sha1: str | None


_ALLOWED = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8"))  # public-check: allow (the RFC 1918 + loopback ranges, not addresses)


def _private(addr: str) -> bool:
    """RFC 1918 or loopback IPv4 only (not link-local, documentation, benchmarking, reserved or wildcard)."""
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.version == 4 and any(ip in net for net in _ALLOWED)


def bind_host_for(console_ip: str) -> str:
    """The local address that routes to ``console_ip`` (a UDP ``connect()``; nothing is sent), private only."""
    if not _private(console_ip):
        raise ServeError("the console address must be a private (RFC 1918) or loopback IPv4 address")
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        probe.connect((console_ip, 9))
        host = str(probe.getsockname()[0])
    except OSError as exc:
        raise ServeError("no route to the console") from exc
    finally:
        probe.close()
    if not _private(host):
        raise ServeError("the route to the console leaves from a non-private address")
    return host


def copy_for_serving(src: Path, run_dir: Path, name: str = "serve.cia", *, max_bytes: int = MAX_CIA_BYTES,
                     expected_sha1: str | None = None) -> tuple[Path, str]:  # fmt: skip
    """Copy ``src`` (opened ``O_NOFOLLOW``, regular file only, at most ``max_bytes``) into ``run_dir``; return
    (copy, SHA-1). With ``expected_sha1`` (the inspected ``CiaInfo.sha1``) a different copy is refused and removed;
    on any error no partial copy is left behind."""
    if not name or "/" in name or "\\" in name or name in (".", "..") or "\0" in name:
        raise ServeError("bad copy name")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(src, flags)
    except OSError as exc:
        raise ServeError(f"cannot open the CIA safely ({exc.strerror})") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ServeError("the CIA is not a regular file")
        dest = run_dir / name
        digest = hashlib.sha1()
        total = 0
        try:
            with os.fdopen(fd, "rb", closefd=False) as source, open(dest, "wb") as out:
                while chunk := source.read(1 << 20):
                    total += len(chunk)
                    if total > max_bytes:
                        raise ServeError(f"the CIA is larger than {max_bytes} bytes")
                    digest.update(chunk)
                    out.write(chunk)
            if expected_sha1 is not None and digest.hexdigest() != expected_sha1:
                raise ServeError("the CIA changed since it was inspected")
        except BaseException:
            with contextlib.suppress(OSError):
                dest.unlink()
            raise
    finally:
        os.close(fd)
    return dest, digest.hexdigest()


def delete_copy(copy: Path) -> None:
    """Delete the run folder's copy once the delivery SHA-1 is recorded (PLAN 7.4)."""
    with contextlib.suppress(FileNotFoundError):
        copy.unlink()


class OneShotServer:
    """Serve ``file`` once to ``console_ip``; an async context manager owned by one tool call.

    ``Delivery.complete`` means: every byte was written, we sent EOF, and the client then closed the connection in
    an orderly way within ``close_wait_s``. It does NOT prove FBI stored, parsed or installed anything; the install
    proof is FBI's on-screen notify. Anything less (reset, early close, stall, bound, cancel) is ``complete=False``.
    """

    def __init__(self, file: Path, bind_host: str, console_ip: str, bound_s: float, *, basename: str = "app.cia",
                 close_wait_s: float = CLOSE_WAIT_S):  # fmt: skip
        if not _private(bind_host):
            raise ServeError("bind address must be RFC 1918 or loopback, never a wildcard")
        if not _private(console_ip):
            raise ServeError("the console address must be RFC 1918 or loopback")
        if "/" in basename or not basename:
            raise ServeError("bad basename")
        self._file = Path(file)
        self._bind = bind_host
        self._console = console_ip
        self._bound_s = float(bound_s)
        self._close_wait_s = float(close_wait_s)
        self._token = secrets.token_hex(16)  # 128 bits
        self._basename = basename
        self._server: asyncio.AbstractServer | None = None
        self._got = asyncio.Event()
        self._done = asyncio.Event()
        self._sent = 0
        self._complete = False
        self._sha1: str | None = None
        self._claimed = False  # the one delivery is taken: every other connection is closed with no bytes
        self._rejected = 0
        self._timer: asyncio.Task[None] | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._writers: set[asyncio.StreamWriter] = set()
        self._port = 0
        self.url = ""

    @property
    def rejected(self) -> int:
        """Connections closed with no bytes (other peer, HEAD, Range, wrong path, malformed, after the claim)."""
        return self._rejected

    @property
    def closed(self) -> bool:
        """True once the server no longer listens."""
        return self._server is None or not self._server.is_serving()

    @property
    def path(self) -> str:
        """The one URL path served."""
        return f"/{self._token}/{self._basename}"

    def _delivery(self) -> Delivery:
        return Delivery(self._sent, self._complete, self._sha1 if self._complete else None)

    async def __aenter__(self) -> OneShotServer:
        self._server = await asyncio.start_server(self._handle, self._bind, 0, backlog=4)
        self._port = int(self._server.sockets[0].getsockname()[1])
        self.url = f"http://{self._bind}:{self._port}{self.path}"
        self._timer = asyncio.create_task(self._bound())
        return self

    async def __aexit__(self, et: type[BaseException] | None, ev: BaseException | None, tb: TracebackType | None) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Stop listening, abort every in-flight connection and wait for the handlers (idempotent)."""
        timer, self._timer = self._timer, None
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()
        server, self._server = self._server, None
        if server is not None:
            server.close()
        for writer in list(self._writers):
            with contextlib.suppress(Exception):
                writer.transport.abort()
        pending = [t for t in self._tasks if t is not asyncio.current_task()]
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if server is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(server.wait_closed(), 1.0)
        self._done.set()

    async def _bound(self) -> None:
        await asyncio.sleep(self._bound_s)
        await self.aclose()

    async def wait_get(self, timeout_s: float) -> bool:
        """True when this call's GET arrived from the console's IP within ``timeout_s``."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._got.wait(), timeout_s)
        return self._got.is_set()

    async def wait_done(self, timeout_s: float) -> Delivery:
        """Wait for the delivery to end (complete, short, or the server bound); never raises on a timeout."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._done.wait(), timeout_s)
        return self._delivery()

    def _reject(self, writer: asyncio.StreamWriter) -> None:
        self._rejected += 1
        writer.close()

    async def _read_head(self, reader: asyncio.StreamReader) -> bytes | None:
        try:
            raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), REQUEST_TIMEOUT_S)
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ConnectionError):
            return None
        return raw if len(raw) <= REQUEST_LIMIT else None

    def _acceptable(self, raw: bytes) -> bool:
        lines = raw.decode("latin-1").split("\r\n")
        parts = lines[0].split(" ")
        if len(parts) != 3 or parts[0] != "GET" or parts[1] != self.path or not parts[2].startswith("HTTP/1."):
            return False
        return not any(line.lower().startswith(("range:", "if-range:")) for line in lines[1:])

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        self._writers.add(writer)
        try:
            peer = writer.get_extra_info("peername")
            if self._claimed or self._server is None or peer is None or peer[0] != self._console:
                self._reject(writer)
                return
            raw = await self._read_head(reader)
            if raw is None or not self._acceptable(raw) or self._claimed or self._server is None:
                self._reject(writer)  # the claim is checked again here: no await sits between check and set
                return
            self._claimed = True
            self._got.set()
            server = self._server
            server.close()  # one delivery: stop listening now
            await self._send(reader, writer)
        finally:
            self._writers.discard(writer)
            if task is not None:
                self._tasks.discard(task)
            with contextlib.suppress(Exception):
                writer.close()

    async def _send(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        digest = hashlib.sha1()
        try:
            size = self._file.stat().st_size
            head = (f"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: {size}\r\n"
                    "Connection: close\r\n\r\n")  # fmt: skip
            writer.write(head.encode("ascii"))
            with open(self._file, "rb") as handle:
                while chunk := handle.read(CHUNK):
                    writer.write(chunk)
                    await asyncio.wait_for(writer.drain(), SEND_STALL_S)
                    self._sent += len(chunk)
                    digest.update(chunk)
            if self._sent == size:
                writer.write_eof()
                await asyncio.wait_for(writer.drain(), SEND_STALL_S)
                # the strongest signal we can see: the client reads to our EOF and closes in an orderly way
                tail = await asyncio.wait_for(reader.read(), self._close_wait_s)
                del tail  # bytes after the request are ignored; reading to EOF is the signal
                self._complete = True
                self._sha1 = digest.hexdigest()
        except (OSError, ConnectionError, asyncio.TimeoutError):
            self._complete = False
        finally:
            self._done.set()
