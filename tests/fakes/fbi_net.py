"""The network half of a fake FBI (lane A; B2's FbiFake builds on it).

``FbiListener`` plays FBI's Receive URL(s) listener on loopback: it can send a ftpd-style ``220`` banner first,
reads the u32-BE-length frame, records the URL, optionally fetches it (GET, HEAD or Range, from a chosen path),
and sends the one 0x00 ack byte after a delay (or never, or drops the connection). ``http_request`` is a tiny
raw HTTP client for talking to the one-shot server.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
from dataclasses import dataclass, field
from urllib.parse import urlsplit

HOST = "127.0.0.1"


async def http_request(host: str, port: int, path: str, *, method: str = "GET", headers: dict[str, str] | None = None,
                       read_timeout: float = 5.0) -> tuple[bytes, bytes]:  # fmt: skip
    """Send one request; return (raw head, body bytes read until EOF). Empty head means closed with no bytes."""
    reader, writer = await asyncio.open_connection(host, port)
    extra = "".join(f"{k}: {v}\r\n" for k, v in (headers or {}).items())
    writer.write(f"{method} {path} HTTP/1.1\r\nHost: {host}\r\n{extra}\r\n".encode())
    await writer.drain()
    try:
        data = await asyncio.wait_for(reader.read(-1), read_timeout)
    except (ConnectionError, asyncio.TimeoutError):
        data = b""
    writer.close()
    with contextlib.suppress(Exception):
        await writer.wait_closed()
    head, _, body = data.partition(b"\r\n\r\n")
    return head, body


@dataclass
class FbiListener:
    """A fake Receive URL(s) listener; async context manager."""

    banner: bytes = b""  # b"220 ftpd\r\n" plays ftpd
    ack_delay_s: float | None = 0.0  # None: never ack
    ack_byte: bytes = b"\x00"
    drop_after_frame: bool = False  # close without an ack
    fetch: str | None = None  # "GET" | "HEAD" | "RANGE": fetch the pushed URL
    fetch_delay_s: float = 0.0
    fetch_path: str | None = None  # override the URL path (a wrong-path fetch)
    urls: list[str] = field(default_factory=list)
    frames: list[bytes] = field(default_factory=list)
    fetch_head: bytes = b""
    fetch_body: bytes = b""
    connections: int = 0
    port: int = 0
    _tasks: set = field(default_factory=set)

    async def __aenter__(self) -> FbiListener:
        self._server = await asyncio.start_server(self._handle, HOST, 0)
        self.port = int(self._server.sockets[0].getsockname()[1])
        return self

    async def __aexit__(self, *exc: object) -> None:
        self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        with contextlib.suppress(Exception):
            await asyncio.wait_for(self._server.wait_closed(), 2.0)

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.connections += 1
        task = asyncio.current_task()
        if task is not None:
            self._tasks.add(task)
        try:
            if self.banner:
                writer.write(self.banner)
                await writer.drain()
            try:
                raw_len = await reader.readexactly(4)
                body = await reader.readexactly(struct.unpack(">I", raw_len)[0])
            except (asyncio.IncompleteReadError, ConnectionError):
                return
            self.frames.append(raw_len + body)
            self.urls.extend(u for u in body.decode().split("\n") if u)
            if self.fetch and self.urls:
                await asyncio.sleep(self.fetch_delay_s)
                parts = urlsplit(self.urls[-1])
                method = "GET" if self.fetch == "RANGE" else self.fetch
                hdrs = {"Range": "bytes=0-9"} if self.fetch == "RANGE" else None
                self.fetch_head, self.fetch_body = await http_request(
                    parts.hostname or HOST, parts.port or 80, self.fetch_path or parts.path, method=method, headers=hdrs
                )
            if self.drop_after_frame or self.ack_delay_s is None:
                if self.drop_after_frame:
                    return
                await asyncio.sleep(3600)
            await asyncio.sleep(self.ack_delay_s or 0)
            writer.write(self.ack_byte)
            await writer.drain()
            await asyncio.sleep(0.05)
        except asyncio.CancelledError:
            raise
        finally:
            writer.close()
