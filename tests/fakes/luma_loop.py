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

    def acquire(self) -> None:
        self.lock.acquire()

    def acquire_nowait(self) -> bool:
        return self.lock.acquire(blocking=False)

    def release(self) -> None:
        try:
            self.lock.release()
        except RuntimeError:  # already free (a double release in a cleanup path)
            pass
