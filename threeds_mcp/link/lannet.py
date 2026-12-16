"""Is macOS Local Network privacy the reason a connect to the console fails? (C1-HANDSFREE plan 3.2)

When this server's Python is denied under System Settings > Privacy & Security > Local Network, a TCP connect to the console
fails with "no route to host" while ``ping`` still reaches it. So: one ICMP ping. ICMP reaches no TCP port, so the fork is
never touched. Pure and injectable; nothing here runs inside a routed call (``detect`` does not import this module): only
the status tool asks, and the verdict is cached per host for ``PING_CACHE_S`` seconds.
"""

from __future__ import annotations

import subprocess
import sys
import time
from collections.abc import Callable

PING_CACHE_S = 60.0
PING_TIMEOUT_S = 1.1  # with ping -t 1: the status tool waits at most about 1.1 s, once per PING_CACHE_S, only with a cached no_route

_cache: dict[str, tuple[float, bool]] = {}


def run_ping(host: str) -> bool:
    """True when one ICMP echo to ``host`` is answered. No shell, output discarded, ``PING_TIMEOUT_S`` cap.

    ``--`` ends the options, so a host can never read as one. A missing ``ping`` binary, a timeout or a non-zero exit is "no answer" (False), never an exception.
    """
    try:
        done = subprocess.run(
            ["/sbin/ping", "-c", "1", "-t", "1", "--", host],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=PING_TIMEOUT_S,
            check=False,
        )
    except (subprocess.TimeoutExpired, OSError):
        return False
    return done.returncode == 0


def local_network_blocked(
    host: str,
    *,
    platform: str = sys.platform,
    ping: Callable[[str], bool] = run_ping,
    now: Callable[[], float] = time.monotonic,
) -> bool | None:
    """True when the console answers ping, so a "no route" from a connect is Local Network privacy blocking this Python.

    ``None`` off macOS (no such privacy switch, nothing asked). False when the ping gets no answer (the console is off,
    asleep or elsewhere). The verdict is cached per host for ``PING_CACHE_S``.
    """
    if platform != "darwin":
        return None
    stamp = now()
    cached = _cache.get(host)
    if cached is not None and stamp - cached[0] < PING_CACHE_S:
        return cached[1]
    verdict = bool(ping(host))
    _cache[host] = (stamp, verdict)
    return verdict


def forget() -> None:
    """Drop every cached verdict (tests, and a fresh look after the user changed the setting)."""
    _cache.clear()
