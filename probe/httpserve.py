"""LAN-only HTTP for exactly one local file under a random path (docs/PLAN.md rule 11).

The server binds to the address it is given (the host's LAN address in a real run; never
0.0.0.0), serves one named file at ``/<random token>``, logs the bytes sent, and shuts down after
the transfer completes or after five minutes.  :mod:`probe.fbipush` accepts only a URL that a server
started by :func:`serve_file` is serving right now (a registry of live servers); once the server is
closed the URL is refused.
"""
from __future__ import annotations

import dataclasses
import ipaddress
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVE_TIMEOUT_S = 300.0
CHUNK = 16 * 1024
_live: dict[str, ServedFile] = {}
_live_lock = threading.Lock()


@dataclass(frozen=True)
class RequestRecord:
    """One request as the console made it (Phase 2 plan E4: when, from where, how).  Lives in the local run
    folder only; ``headers`` keeps every header name with its value, ``range`` is the Range header or None."""

    t: float                      # seconds on the server's timer (the probe's clock.mono) when the request line arrived
    peer: str                     # the peer's address
    method: str
    path_ok: bool                 # the request carried the random token (the token itself is never logged)
    headers: dict = field(default_factory=dict)
    range: str | None = None
    status: int = 0
    bytes_sent: int = 0


class ServeError(ValueError):
    """The request to serve a file was unsafe or malformed."""


class LocalFileUrl(str):
    """The http URL of a one-file server; valid only while that server is live (see :func:`is_issued`)."""


def is_issued(url: object) -> bool:
    """True only for the URL of a server started by :func:`serve_file` that has not been closed."""
    if not isinstance(url, LocalFileUrl):
        return False
    with _live_lock:
        return str(url) in _live


def _check_lan(bind: str) -> None:
    address = ipaddress.ip_address(bind)
    if address.is_unspecified or not (address.is_private or address.is_loopback):
        raise ServeError("bind address must be a private LAN or loopback address, never 0.0.0.0")


class ServedFile:
    """A running one-file server; ``url`` is the object to hand to fbipush."""

    def __init__(self, path: Path, bind: str, port: int, timeout_s: float, *,
                 timer: Callable[[], float] = time.monotonic, throttle_s: float = 0.0,
                 sleep: Callable[[float], None] = time.sleep):
        if not path.is_file():
            raise ServeError("only an existing local file can be served")
        _check_lan(bind)
        self.path = path
        self.size = path.stat().st_size
        self.token = secrets.token_urlsafe(16)
        self.bytes_sent = 0
        self.requests: list[str] = []
        self.log: list[RequestRecord] = []         # one record per request, in arrival order
        self.timer = timer
        self.throttle_s = max(0.0, throttle_s)     # the whole body takes at least this long (E13: Installing >= 10 s)
        self._sleep = sleep
        self.finished_t: float | None = None       # timer reading when one request had delivered the whole file
        self.finished = threading.Event()
        self._lock = threading.Lock()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.0"

            def log_message(self, *args) -> None:  # silence stderr; we keep our own log
                return

            def _allowed(self) -> bool:
                return self.path == "/" + owner.token

            def do_HEAD(self) -> None:
                self._respond(send_body=False)

            def do_GET(self) -> None:
                self._respond(send_body=True)

            def _respond(self, send_body: bool) -> None:
                arrived = owner.timer()
                allowed = self._allowed()
                with owner._lock:
                    owner.requests.append(f"{self.command} {'ok' if allowed else 'denied'}")
                    index = len(owner.log)
                    owner.log.append(RequestRecord(
                        t=arrived, peer=self.client_address[0], method=self.command, path_ok=allowed,
                        headers={k: v for k, v in self.headers.items()}, range=self.headers.get("Range"),
                        status=200 if allowed else 404))
                if not allowed:
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(owner.size))
                self.end_headers()
                if not send_body:
                    return
                sent_here = 0
                pause = owner.throttle_s * CHUNK / owner.size if owner.throttle_s and owner.size else 0.0
                with owner.path.open("rb") as handle:
                    while block := handle.read(CHUNK):
                        self.wfile.write(block)
                        sent_here += len(block)
                        with owner._lock:
                            owner.bytes_sent += len(block)
                            owner.log[index] = dataclasses.replace(owner.log[index], bytes_sent=sent_here)
                        if pause and sent_here < owner.size:
                            owner._sleep(pause)
                if sent_here >= owner.size:        # one request delivered the whole file
                    owner.finished_t = owner.timer()
                    owner.finished.set()
                    threading.Thread(target=owner.close, daemon=True).start()

        self._server = ThreadingHTTPServer((bind, port), Handler)
        self._server.daemon_threads = True
        host, bound_port = self._server.server_address[:2]
        self.url = LocalFileUrl(f"http://{host}:{bound_port}/{self.token}")
        self._closed = False
        with _live_lock:
            _live[str(self.url)] = self
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        self._timer = threading.Timer(timeout_s, self.close)
        self._timer.daemon = True
        self._timer.start()

    def close(self) -> None:
        """Stop serving (idempotent)."""
        with self._lock:
            if self._closed:
                return
            self._closed = True
        with _live_lock:
            _live.pop(str(self.url), None)
        self._timer.cancel()
        self._server.shutdown()
        self._server.server_close()

    def log_dicts(self) -> list[dict]:
        """The request log as plain dicts (for a result file)."""
        with self._lock:
            return [dataclasses.asdict(record) for record in self.log]

    @property
    def complete(self) -> bool:
        """True once a single request received the whole file (the handed-to-the-kernel check for an install;
        the build id after launch is the real effect check)."""
        return self.finished.is_set()

    def __enter__(self) -> ServedFile:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def serve_file(path: str | Path, bind: str, *, port: int = 0, timeout_s: float = SERVE_TIMEOUT_S,
               timer: Callable[[], float] = time.monotonic, throttle_s: float = 0.0,
               sleep: Callable[[float], None] = time.sleep) -> ServedFile:
    """Start serving ``path`` at ``http://<bind>:<port>/<random token>``.

    ``timer`` stamps every request (pass the probe clock's ``mono`` so the log lines up with the probe's own
    times); ``throttle_s`` > 0 spreads the body over at least that many seconds (Phase 2 E13)."""
    return ServedFile(Path(path), bind, port, timeout_s, timer=timer, throttle_s=throttle_s, sleep=sleep)
