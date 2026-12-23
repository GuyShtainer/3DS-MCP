"""The FBI "Receive URL(s)" push (PLAN 7.4): connect, listen for a banner, send the frame, hold, read the ack.

Frame: u32 big-endian length, then the URL(s), newline separated (``remoteinstall.c`` reads the length, then that
many bytes). FBI sends one byte, 0x00, when the install action ends (success, failure or No: indistinguishable;
see the lane A notes) and nothing before. ftpd on the same port sends a ``220`` banner first.
"""

from __future__ import annotations

import asyncio
import contextlib
import struct
import time
from dataclasses import dataclass
from typing import Literal

PORT = 5000
CONNECT_TIMEOUT_S = 5.0
MAX_FRAME = 8192


class PushError(Exception):
    """Base of the push errors."""


class NotFbi(PushError):
    """Something other than silence arrived before the frame (ftpd's ``220``, or any byte)."""

    def __init__(self, first: bytes) -> None:
        super().__init__("the listener spoke first; it is not FBI")
        self.first = first[:16]


class NoListener(PushError):
    """The connect was refused, timed out, or the peer closed during the banner window."""


@dataclass(frozen=True)
class AckResult:
    """``ack`` (one byte arrived), ``closed`` (EOF before any byte) or ``timeout``."""

    kind: Literal["ack", "closed", "timeout"]
    at_mono: float
    data: bytes


def frame(url: str) -> bytes:
    """The wire frame of one URL: u32 BE length of ``url + "\\n"``, then those bytes."""
    if "\n" in url or "\r" in url or not url:
        raise ValueError("one URL, no newline")
    body = url.encode("ascii") + b"\n"
    if len(body) > MAX_FRAME:
        raise ValueError("URL too long")
    return struct.pack(">I", len(body)) + body


_OPEN_PUSHES: dict[tuple[str, int], int] = {}  # (address, port) -> open connections of this server (FTP-PLAN 3.4)


def push_open(host: str, port: int = PORT) -> bool:
    """True while this server has a ``PushConnection`` open to ``host``:``port``. The FTP look asks it: FBI's Receive screen takes the
    first connection and shows an error for every later one, so nothing looks at that port meanwhile. Plain dict read: any thread."""
    return _OPEN_PUSHES.get((host, port), 0) > 0


class PushConnection:
    """One open connection to FBI's listener. It is recorded as open (``push_open``) from ``open`` until ``close``."""

    def __init__(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, *, address: tuple[str, int] | None = None) -> None:
        self._reader = reader
        self._writer = writer
        self._address = address
        if address is not None:
            _OPEN_PUSHES[address] = _OPEN_PUSHES.get(address, 0) + 1
        self._task: asyncio.Task[AckResult] | None = None
        self._result: AckResult | None = None

    @classmethod
    async def open(cls, console_ip: str, banner_ms: int, *, port: int = PORT) -> PushConnection:
        """Connect and wait ``banner_ms`` for silence; any byte raises ``NotFbi``, a refusal ``NoListener``."""
        try:
            reader, writer = await asyncio.wait_for(asyncio.open_connection(console_ip, port), CONNECT_TIMEOUT_S)
        except (OSError, asyncio.TimeoutError) as exc:
            raise NoListener("connect refused or timed out") from exc
        try:
            first = await asyncio.wait_for(reader.read(64), banner_ms / 1000.0)
        except asyncio.TimeoutError:
            return cls(reader, writer, address=(console_ip, port))
        except OSError as exc:
            writer.close()
            raise NoListener("connection failed during the banner window") from exc
        writer.close()
        if first:
            raise NotFbi(first)
        raise NoListener("the peer closed the connection during the banner window")

    async def send(self, url: str) -> None:
        """Send the frame and keep the connection open; the ack reader starts here."""
        if self._task is not None:
            raise PushError("already sent: one frame per connection")
        self._writer.write(frame(url))
        try:
            await asyncio.wait_for(self._writer.drain(), CONNECT_TIMEOUT_S)
        except (OSError, asyncio.TimeoutError) as exc:
            raise PushError("the listener did not take the frame") from exc
        self._task = asyncio.create_task(self._read_ack())

    async def _read_ack(self) -> AckResult:
        try:
            data = await self._reader.read(1)
        except OSError:
            data = b""
        kind: Literal["ack", "closed"] = "ack" if data else "closed"
        self._result = AckResult(kind, time.monotonic(), data)
        return self._result

    async def ack(self, timeout_s: float) -> AckResult:
        """Wait up to ``timeout_s`` for the ack; the connection stays usable after a timeout."""
        if self._task is None:
            raise PushError("send() first")
        try:
            return await asyncio.wait_for(asyncio.shield(self._task), timeout_s)
        except asyncio.TimeoutError:
            return AckResult("timeout", time.monotonic(), b"")

    def early_ack(self) -> AckResult | None:
        """Non-blocking: the result if it is already here, else None. NOTE: it may be ``kind == "closed"`` (EOF),
        not only ``"ack"``; callers must branch on ``.kind``."""
        return self._result

    async def close(self) -> None:
        """Close the connection and stop the reader (idempotent); the open-push record is emptied first."""
        if self._address is not None:
            left = _OPEN_PUSHES.get(self._address, 0) - 1
            if left > 0:
                _OPEN_PUSHES[self._address] = left
            else:
                _OPEN_PUSHES.pop(self._address, None)
            self._address = None
        if self._task is not None and not self._task.done():
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._writer.close()
        with contextlib.suppress(Exception):
            await self._writer.wait_closed()
