"""Luma3DS v13.4's ONE socket thread, shared by every fake stub that stands for its GDB ports (4000-4003).

``server.c`` is a single select loop that serves every port from one thread. ``net.c`` GDB_ReceivePacket (184-260) peeks the
socket, and when the first byte is a lone ``+`` it consumes it and then calls a BLOCKING ``socRecv(..., MSG_PEEK)`` on that
same socket (net.c:194-213): until THAT client sends more, no other port is served. In NoAck mode a ``+`` as the first byte
drops the connection (net.c:197-198).

The fakes model it with one lock: a connection holds it while it reads a packet, and keeps holding it while it waits behind a
lone ``+``. A client that acks its last reply and goes idle therefore starves every other port, as on a console.
"""

from __future__ import annotations

import threading


class LumaSocketThread:
    """The single thread's lock. ``acquire_nowait`` is for async callers (poll it; a blocked thread is not cancellable)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        # Luma's contexts are shared by every port (server.c:240-252: the lowest free one). ``noack_sent`` is kept per context
        # and is NOT reset when a connection closes (server.c:181-215); only net.c:274 clears it (R4-M1).
        self.noack_sent: dict[int, bool] = {}
        self._busy: set[int] = set()
        self._ctx_lock = threading.Lock()

    def take_context(self) -> int:
        with self._ctx_lock:
            ctx = next(i for i in range(len(self._busy) + 1) if i not in self._busy)
            self._busy.add(ctx)
            return ctx

    def free_context(self, ctx: int) -> None:
        with self._ctx_lock:
            self._busy.discard(ctx)

    def acquire(self) -> None:
        self.lock.acquire()

    def acquire_nowait(self) -> bool:
        return self.lock.acquire(blocking=False)

    def release(self) -> None:
        try:
            self.lock.release()
        except RuntimeError:  # already free (a double release in a cleanup path)
            pass
