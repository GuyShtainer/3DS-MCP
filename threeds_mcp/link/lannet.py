"""Is macOS Local Network privacy the reason a connect to the console fails? (C1-HANDSFREE plan 3.2)

When this server's Python is denied under System Settings > Privacy & Security > Local Network, a TCP connect to the console
fails with "no route to host" while ``ping`` still reaches it. So: one ICMP ping. ICMP reaches no TCP port, so the fork is
never touched. Pure and injectable; nothing here runs inside a routed call (``detect`` does not import this module): only
the status tool asks, and the verdict is cached per host for ``PING_CACHE_S`` seconds.

:func:`reach` is the other question, asked by ``n3ds_status`` on every call and never cached: does this console answer on the
network now? An answer means only that, never that the module works.
"""

from __future__ import annotations

import ipaddress
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

PING_CACHE_S = 60.0
PING_TIMEOUT_S = 1.1  # with ping -t 1: the status tool waits at most about 1.1 s, once per PING_CACHE_S, only with a cached no_route

PRESENCE_PING = "/sbin/ping"
# Three echoes, 0.3 s apart, ended by the first answer (-o): one lost packet must not read as a console that is off.
PRESENCE_ARGS = ("-c", "3", "-o", "-i", "0.3", "-t", "2")
PRESENCE_TIMEOUT_S = 2.2
_PING_NO_REPLY = 2  # macOS ping: sent, nothing came back; any other non-zero exit is an error of ping itself

_cache: dict[str, tuple[float, bool]] = {}


@dataclass(frozen=True)
class Reach:
    """``on_network`` True or False when the console was asked, None when it was not; ``why`` then says why not."""

    on_network: bool | None
    why: str = ""


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host == "localhost"


def reach(host: str | None, *, platform: str | None = None) -> Reach:
    """Ping ``host`` now (blocking, at most ``PRESENCE_TIMEOUT_S``). Never raises for a network or ping problem, never guesses."""
    if not host:
        return Reach(None, "no address")
    if (platform or sys.platform) != "darwin":
        return Reach(None, "only asked on macOS")
    if _is_loopback(host):
        return Reach(None, "the address is this Mac itself")
    try:
        done = subprocess.run(
            [PRESENCE_PING, *PRESENCE_ARGS, "--", host],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=PRESENCE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return Reach(False)
    except OSError:
        return Reach(None, "ping is not available")
    if done.returncode == 0:
        return Reach(True)
    return Reach(False) if done.returncode == _PING_NO_REPLY else Reach(None, "ping could not ask")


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
