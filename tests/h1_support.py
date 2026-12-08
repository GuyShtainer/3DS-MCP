"""K6-H1 test support: answer one chosen packet of a fake stub with a stop reply, so the stop arrives mid-request."""

from __future__ import annotations

from typing import Any


def reply_once(stub: Any, head: bytes, reply: bytes) -> None:
    """The next packet that starts with ``head`` is answered with ``reply`` (a ``T..`` or ``W..`` stop) instead of its normal answer."""
    original = stub._answer  # noqa: SLF001
    pending = [True]

    async def patched(stream: Any, payload: bytes, held: Any) -> Any:
        if pending[0] and payload.startswith(head):
            pending[0] = False
            return reply, held
        return await original(stream, payload, held)

    stub._answer = patched  # noqa: SLF001


def fault_reply(pid: int) -> bytes:
    return b"T0bthread:p%x.%x;core:0;" % (pid, pid)
