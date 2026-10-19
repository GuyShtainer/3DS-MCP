"""LAN-only HTTP for exactly one local file under a random path (docs/PLAN.md rule 11).

The server binds to the address it is given (the host's LAN address in a real run; never
0.0.0.0), serves one named file at ``/<random token>``, logs the bytes sent, and shuts down after
the transfer completes or after five minutes.  :mod:`probe.fbipush` accepts only a URL that a server
started by :func:`serve_file` is serving right now (a registry of live servers); once the server is
closed the URL is refused.
"""
from __future__ import annotations

import ipaddress
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

SERVE_TIMEOUT_S = 300.0
CHUNK = 16 * 1024
_live: dict[str, ServedFile] = {}
_live_lock = threading.Lock()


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

    def __init__(self, path: Path, bind: str, port: int, timeout_s: float):
        if not path.is_file():
            raise ServeError("only an existing local file can be served")
        _check_lan(bind)
        self.path = path
        self.size = path.stat().st_size
        self.token = secrets.token_urlsafe(16)
        self.bytes_sent = 0
        self.requests: list[str] = []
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
                with owner._lock:
                    owner.requests.append(f"{self.command} {'ok' if self._allowed() else 'denied'}")
                if not self._allowed():
                    self.send_error(404)
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Content-Length", str(owner.size))
                self.end_headers()
                if not send_body:
                    return
                sent_here = 0
                with owner.path.open("rb") as handle:
                    while block := handle.read(CHUNK):
                        self.wfile.write(block)
                        sent_here += len(block)
                        with owner._lock:
                            owner.bytes_sent += len(block)
                if sent_here >= owner.size:        # one request delivered the whole file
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

    @property
    def complete(self) -> bool:
        """True once a single request received the whole file (the handed-to-the-kernel check for an install;
        the build id after launch is the real effect check)."""
        return self.finished.is_set()

    def __enter__(self) -> ServedFile:
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def serve_file(path: str | Path, bind: str, *, port: int = 0,
               timeout_s: float = SERVE_TIMEOUT_S) -> ServedFile:
    """Start serving ``path`` at ``http://<bind>:<port>/<random token>``."""
    return ServedFile(Path(path), bind, port, timeout_s)
