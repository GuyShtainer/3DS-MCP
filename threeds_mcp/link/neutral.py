"""The neutral step the link runs before an input stop it causes (PLAN 4.3): ``Link`` takes it as ``neutral_step``.

It lives in its own module so ``link/client.py`` stays importable alone; the config and the IR code are read only when a
step is built.
"""

from __future__ import annotations

from collections.abc import Callable


def udp_neutral_step(host: str) -> Callable[[], int]:
    """A callable that sends the neutral sequence (three packets 20 ms apart, then at least 50 ms of waiting) to the input
    port of the console at ``host``. The port is read when the step runs, so a test's loopback override is honoured. It
    returns how many packets were sent and raises ``OSError`` after the whole step when a send failed."""
    from threeds_mcp.config import ir_port  # noqa: PLC0415 - deferred: keeps the link client importable alone
    from threeds_mcp.ir import send_neutral_udp  # noqa: PLC0415

    def step() -> int:
        return send_neutral_udp(host, ir_port(host))

    return step


__all__ = ["udp_neutral_step"]
