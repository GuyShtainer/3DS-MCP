"""How the server finds the fork (PLAN 9.2, D14): one short connect, HELLO, and AUTH when a key is held.

Run it at server start and after a lost connection: at the start of the next routed call, inside its body, before the
tool reads its budget; never inside a settle window or a reply wait. It opens a connection of its own and
closes it again before it returns, so nothing is left holding the control role. The answer is a ``Detection``:

========================================  ===========  ===========================================================
What happens                              ``route``    ``code``
========================================  ===========  ===========================================================
no answer, or the port refuses            ``stock``    ``unreachable``
connect fails with EHOSTUNREACH           ``stock``    ``no_route``
HELLO answered and auth passes            ``link``     (empty)
HELLO says inert                          ``stock``    ``inert``
HELLO says not paired, or no key is held  ``stock``    ``not_paired``
auth fails                                ``stock``    ``bad_key``
frame version other than 3                ``stock``    ``version``
other refusal                             ``stock``    ``busy``, ``refused``
something answers but breaks the rules    ``stock``    ``protocol`` or ``lost``
========================================  ===========  ===========================================================

``stock`` with a code other than ``unreachable`` is "stock plus a note": a tool that only exists on the link says the one-line
fix (``routing.py``). Nothing is sent but HELLO, AUTH and one STATUS (read-only, best effort); the key is never printed.
"""

from __future__ import annotations

import errno
import os
from collections.abc import Callable
from dataclasses import dataclass, field

from threeds_mcp.link import client as link
from threeds_mcp.link import frames

DETECT_CONNECT_S = 0.3  # PLAN 9.2: a TCP connect with a 300 ms limit
DETECT_IO_S = 3.0  # then HELLO (and AUTH, STATUS): the console answers these in a few milliseconds

CAP_NAMES: dict[int, str] = {  # PROTOCOL.md section 7
    0: "hello_auth_status", 1: "raw_shot", 2: "pairing_ops_progress", 3: "arm", 4: "files", 5: "self_update",
    6: "title_list", 7: "install", 8: "delete", 9: "jpeg_shot", 10: "stream", 11: "reboot_self_remove", 12: "grants",
    13: "lossless_shot", 14: "radio_off", 15: "app_launch", 16: "trial_update", 18: "app_front", 19: "clock_set", 21: "power_off",
}  # fmt: skip
CAP_HELLO = 0
CAP_RAW_SHOT = 1
CAP_PAIRING_OPS = 2  # pairing by code, op query, progress, quiet, keep awake, net release
CAP_ARM = 3
CAP_FILES = 4
CAP_TITLE_LIST = 6
CAP_INSTALL = 7
CAP_DELETE = 8
CAP_REBOOT = 11
CAP_GRANTS = 12
CAP_LOSSLESS = 13  # SHOT format 2
CAP_RADIO_OFF = 14  # RADIO_OFF and STATUS bytes 130 to 135 (WIRELESS-OFF.md 26.2)
CAP_APP_LAUNCH = 15  # APP_LAUNCH and APP_CLOSE (PROTOCOL.md v3.8); a bit index, like the others (link/client.py holds the mask)
CAP_CLOCK_SET = 19  # CLOCK_SET (a bit index)
CAP_POWER_OFF = 21  # REBOOT flags 2 (POWER-OFF-PLAN 2); bits 17 and 20 are reserved
CAP_TRIAL = 16  # UPDATE_APPLY, UPDATE_COMMIT and STATUS bytes 136 to 153 (AUTO-UPDATE-PLAN 4.10)
CAP_APP_FRONT = 18  # APP_LAUNCH mode 2, restart into a title; bit 17 is reserved for another plan
STATE_FLAG_NAMES: dict[int, str] = {0: "paired", 1: "inert", 2: "paused_after_failed_start", 3: "pairing_code_shown",
                                    4: "autostart_skipped"}  # fmt: skip

# One line of fix per code, for a tool that only exists on the link (the REFUSED text names it).
FIXES: dict[str, str] = {
    "unreachable": "the fork does not answer: the console is off or asleep, Wi-Fi is down, or the fork is not installed "
                   "(`3ds-mcp rosalina install`)",
    "no_route": "no route to the console: it is off or asleep, or (on a Mac) Local Network privacy blocks this server's "
                "Python; `n3ds_status` checks which",
    "local_network_blocked": "macOS Local Network privacy blocks this server's Python (the console answers ping, this "
                             "process gets 'no route to host'): System Settings > Privacy & Security > Local Network, turn "
                             "on Python (the python.org build) or the app that started this server; the next call looks again",
    "not_paired": "the console and this Mac are not paired: open the MCP page on the console and run `3ds-mcp pair`",
    "inert": "the fork is inert (it does not match this Luma or console): `3ds-mcp rosalina check`",
    "bad_key": "the stored link key is not the one on the console: pair again with `3ds-mcp pair --replace`",
    "unsupported": "the console speaks a protocol this Mac does not: update one of them",
    "version": "the fork speaks another frame version than this Mac (3): the fork is too old or too new, update it",
    "busy": "another session holds the control connection: close it and try again",
    "refused": "the console refused the connection",
    "protocol": "something answers on the link port but it is not the fork",
    "lost": "the console answered and then went silent: try again",
    "no_host": "no console address is configured: `3ds-mcp setup --host <ip>`",
}  # fmt: skip


@dataclass(frozen=True)
class Detection:
    """What the last detection found. ``at`` is the clock time it ended (server clock, monotonic)."""

    route: str  # "link" or "stock"
    code: str  # "" for link, else a key of FIXES
    note: str
    at: float
    hello: frames.HelloR | None = None
    status: frames.Status | None = None
    problems: list[str] = field(default_factory=list)

    @property
    def caps(self) -> int:
        """The capability bits of HELLO_R (0 when nothing answered)."""
        return 0 if self.hello is None else self.hello.caps

    def has(self, bit: int) -> bool:
        """True when capability ``bit`` is set (only meaningful for a link detection)."""
        return bool(self.caps >> bit & 1)

    def cap_names(self) -> list[str]:
        """The names of the set capability bits, in bit order."""
        return [name for bit, name in CAP_NAMES.items() if self.has(bit)]

    def flag_names(self) -> list[str]:
        """The names of the HELLO_R state flags that are set."""
        flags = 0 if self.hello is None else self.hello.state_flags
        return [name for bit, name in STATE_FLAG_NAMES.items() if flags >> bit & 1]


def _stock(code: str, note: str, now: float, hello: frames.HelloR | None = None) -> Detection:
    return Detection("stock", code, note or FIXES.get(code, ""), now, hello)


def detect(
    host: str | None,
    port: int = link.DEFAULT_PORT,
    key: bytes | None = None,
    *,
    clock: link.Clock = link.SYSTEM_CLOCK,
    connect_timeout: float = DETECT_CONNECT_S,
    io_timeout: float = DETECT_IO_S,
    random_bytes: Callable[[int], bytes] = os.urandom,
) -> Detection:
    """Find out whether the fork answers at ``host`` and whether ``key`` (None: this Mac holds none) opens it. Never raises
    for a network or protocol problem: that is the answer (``route`` stock and a ``code``)."""
    if not host:
        return _stock("no_host", "", clock.now())
    client = link.LinkClient(host, port, key if key is not None else bytes(frames.KEY_LEN), connect_timeout=connect_timeout,
                             io_timeout=io_timeout, random_bytes=random_bytes, clock=clock)  # fmt: skip
    try:
        try:
            if key is None:
                hello = client.open_hello()  # HELLO only: there is no key to prove
            else:
                hello = client.connect()
        except link.LinkUnreachable as exc:
            if exc.errno == errno.EHOSTUNREACH:  # no ping here: a call never spends its budget on one (plan 3.2)
                return _stock("no_route", "", clock.now())
            return _stock("unreachable", "", clock.now())
        except link.LinkInert:
            return _stock("inert", "", clock.now(), client.hello)
        except link.LinkNotPaired:
            return _stock("not_paired", "", clock.now(), client.hello)
        except link.LinkBadKey:
            return _stock("bad_key", "", clock.now(), client.hello)
        except link.ConsoleError as exc:
            if exc.code == frames.ErrorCode.BUSY:
                return _stock("busy", "", clock.now())
            if exc.code == frames.ErrorCode.BAD_AUTH:
                return _stock("bad_key", "", clock.now())
            return _stock("refused", f"the console refused the connection: {exc.name}", clock.now())
        except link.LinkProtocolError as exc:
            if isinstance(exc.__cause__, frames.FrameVersionError):  # the header said version != 3
                return _stock("version", "", clock.now())
            return _stock("protocol", "", clock.now())
        except link.LinkLost:
            return _stock("lost", "", clock.now())
        if hello.version != frames.VERSION:  # a good header, but the payload names another version
            return _stock("version", "", clock.now(), hello)
        if key is None:  # HELLO answered and there is nothing to authenticate with
            if hello.inert:
                return _stock("inert", "", clock.now(), hello)
            return _stock("not_paired", "", clock.now(), hello)
        status: frames.Status | None = None
        problems: list[str] = []
        try:
            status = client.status_info()
        except link.LinkError as exc:  # read-only and best effort: auth passed, so the route is the link
            problems.append(f"STATUS after detection failed: {type(exc).__name__}")
        return Detection("link", "", "", clock.now(), hello, status, problems)
    finally:
        client.close()
