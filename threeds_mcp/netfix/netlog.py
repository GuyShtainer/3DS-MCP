"""The network fixture's request log: one scrubbed entry per request, an append writer, an after-stop reader.

Stdlib only and 3.10-safe: this file runs inside the PC pyjob too, so it imports nothing from ``threeds_mcp`` (the
secret-name rules below are a copy of ``run/redact.py``; ``tests/test_netfix_log.py`` pins the two together).

An entry never holds a secret, an address or a raw header value: known strings first (the bind host becomes
``[fixture address]``, the console host ``[console address]``), then IPv4 / MAC / user@host shapes. Query values and
header values whose name says secret become ``[redacted]``; ``Host`` is always ``[fixture address]``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any

FIXTURE_PLACEHOLDER = "[fixture address]"
CONSOLE_PLACEHOLDER = "[console address]"
REDACTED = "[redacted]"
BODY_HEAD_BYTES = 128
PATH_MAX_CHARS = 1024
LOG_CAP_BYTES = 8 * 1024 * 1024
LOG_FOLDER, LOG_NAME = "net", "requests.jsonl"
READ_LIMIT_BYTES = LOG_CAP_BYTES + 1024 * 1024  # the reader never loads more than the cap plus one entry's slack

# copy of run/redact.py (m-11): pinned equal by tests/test_netfix_log.py
SECRET_TOKENS = frozenset({
    "password", "passwd", "pwd", "passphrase", "secret", "token", "apikey", "cookie", "bearer", "pin",
    "credential", "credentials", "authorization",
})  # fmt: skip
SECRET_PAIRS = frozenset({("api", "key"), ("private", "key"), ("access", "key"), ("session", "id"), ("bind", "code"), ("host", "digest")})  # kept equal to run/redact.py (a test checks)
SECRET_WHOLE = frozenset({"auth", "code", "peer", "host", "addr"})  # `peer`/`host`/`addr`: a console address (MULTI-CONSOLE 2.7)
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[\s_.\-]+")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+")
_PAIR = re.compile(r"(?i)\b(password|passwd|pwd|token|secret|passphrase)(\s*[:=]\s*)[^\s&]+")
# the shape of recipes/backend_emu_batch.py's scrub: user@host, MAC, IPv4 (user@host first: it may hold an address)
_EMAIL = re.compile(r"\S+@\S+")
_MAC = re.compile(r"\b[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){5}\b")
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")


class LogRefused(ValueError):
    """The log file or folder may not be used (inside a git tree, a link, an unsafe name)."""


def is_secret_key(key: str) -> bool:
    """True when the key name says its value is a secret (the same rule as ``run.redact.is_secret_key``)."""
    text = str(key)
    if text.strip().lower() in SECRET_WHOLE:
        return True
    tokens = [part for part in _SPLIT.split(_CAMEL.sub(" ", text).lower()) if part]
    if any(token in SECRET_TOKENS for token in tokens):
        return True
    return any(pair in SECRET_PAIRS for pair in zip(tokens, tokens[1:]))


def scrub(text: object, bind_host: str = "", console_host: str = "") -> str:
    """Known strings first, then the address shapes, then ``password=...`` and bearer pairs."""
    out = str(text)
    for known, placeholder in ((bind_host, FIXTURE_PLACEHOLDER), (console_host, CONSOLE_PLACEHOLDER)):
        if known:
            out = out.replace(known, placeholder)
    out = _EMAIL.sub("[email]", out)
    out = _MAC.sub("[mac address]", out)
    out = _IPV4.sub("[address]", out)
    out = _BEARER.sub("bearer " + REDACTED, out)
    return _PAIR.sub(lambda m: m.group(1) + m.group(2) + REDACTED, out)


def scrub_header(name: str, value: str, bind_host: str = "", console_host: str = "") -> str:
    """A header value as it may be shown: ``Host`` is the fixture placeholder, a secret-named header is redacted."""
    if name.strip().lower() == "host":
        return FIXTURE_PLACEHOLDER
    if is_secret_key(name):
        return REDACTED
    return scrub(value, bind_host, console_host)


def _scrub_path(path: str, bind_host: str, console_host: str) -> str:
    """A request target: secret-named query values redacted, then the usual scrub, cut to ``PATH_MAX_CHARS``."""
    base, sep, query = path.partition("?")
    if sep:
        pairs = []
        for part in query.split("&"):
            key, eq, value = part.partition("=")
            pairs.append(key + eq + REDACTED if eq and is_secret_key(key) else part)
        path = base + "?" + "&".join(pairs)
    return scrub(path, bind_host, console_host)[:PATH_MAX_CHARS]


def _body_head(body: bytes, bind_host: str, console_host: str) -> str:
    """The first 128 bytes as scrubbed text; a body that is not text gives ``""``."""
    head = body[:BODY_HEAD_BYTES]
    text = None
    for cut in range(4):  # a cut multi-byte tail is dropped, a bad byte inside is binary
        try:
            text = head[: len(head) - cut].decode("utf-8")
            break
        except UnicodeDecodeError:
            if len(body) <= BODY_HEAD_BYTES:
                break
    if text is None or any(ord(ch) < 32 and ch not in "\t\r\n" for ch in text):
        return ""
    return scrub(text, bind_host, console_host)


def build_entry(
    *,
    t_ms: int,
    service: str,
    peer: str,
    method: str,
    path: str,
    headers: Iterable[tuple[str, str]],
    body: bytes,
    matched: str | None,
    reply: str,
    unexpected: bool,
    bind_host: str = "",
    console_host: str = "",
) -> dict[str, Any]:
    """One log entry. Header values are not kept (only names); the body is kept as its length, SHA-256 of the raw
    bytes, and a scrubbed text head."""
    return {
        "t_ms": int(t_ms),
        "service": scrub(service, bind_host, console_host),
        "peer": scrub(peer, bind_host, console_host),
        "method": scrub(method, bind_host, console_host)[:16],
        "path": _scrub_path(path, bind_host, console_host),
        "header_names": [scrub(name, bind_host, console_host)[:64] for name, _ in headers],
        "body_len": len(body),
        "body_sha256": hashlib.sha256(body).hexdigest(),
        "body_head": _body_head(body, bind_host, console_host),
        "matched": None if matched is None else scrub(matched, bind_host, console_host),
        "reply": scrub(reply, bind_host, console_host),
        "unexpected": bool(unexpected),
    }


def encode_line(entry: dict[str, Any]) -> bytes:
    """One whole line (JSON, newline last) for a single ``write()``."""
    return json.dumps(entry, separators=(",", ":")).encode("ascii") + b"\n"  # json escapes non-ASCII by default


def _inside_git_tree(folder: str) -> bool:
    current = os.path.realpath(folder)
    while True:
        if os.path.exists(os.path.join(current, ".git")):
            return True
        parent = os.path.dirname(current)
        if parent == current:
            return False
        current = parent


def log_path(run_folder: str | os.PathLike[str]) -> str:
    """``<run folder>/net/requests.jsonl``, its folders made 0700. Refused inside a git tree or through a link."""
    folder = os.path.realpath(os.fspath(run_folder))
    if _inside_git_tree(folder):
        raise LogRefused("the run folder is inside a git work tree")
    for part in (folder, os.path.join(folder, LOG_FOLDER)):
        if os.path.islink(part):
            raise LogRefused("a folder on the log path is a link")
        os.makedirs(part, mode=0o700, exist_ok=True)
        os.chmod(part, 0o700)
    target = os.path.join(folder, LOG_FOLDER, LOG_NAME)
    if os.path.islink(target):
        raise LogRefused("the request log is a link")
    return target


class LogWriter:
    """Append-only writer. Opened once (``O_APPEND|O_NOFOLLOW``, 0600); one ``write()`` per whole line; the caller's lock
    covers that write and the ``update`` hook only (never the open or close). Past ``cap`` bytes logging stops and
    ``log_capped`` counts each dropped entry. The caller must not hold ``lock`` when calling ``append``."""

    def __init__(self, path: str, lock: Any, cap: int = LOG_CAP_BYTES) -> None:
        self.path, self._lock, self._cap = path, lock, cap
        self.log_capped = 0
        self.log_errors = 0
        self._fd = -1
        self._size = 0

    def open(self) -> None:
        if self._fd >= 0:
            return
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        try:
            self._fd = os.open(self.path, flags, 0o600)
        except OSError as error:
            raise LogRefused(f"the request log cannot be opened: {error.strerror}") from error
        os.fchmod(self._fd, 0o600)
        self._size = os.fstat(self._fd).st_size

    def append(self, entry: dict[str, Any], update: Callable[[str], None] | None = None) -> str:
        """Write one entry; return ``"ok"``, ``"capped"`` or ``"error"``; ``update(outcome)`` runs under the lock."""
        line = encode_line(entry)
        if self._fd < 0:
            self.open()
        with self._lock:
            if self._size + len(line) > self._cap:
                self.log_capped += 1
                outcome = "capped"
            else:
                try:
                    written = os.write(self._fd, line)
                except OSError:
                    written = -1
                if written == len(line):
                    self._size += written
                    outcome = "ok"
                else:
                    self._size += max(written, 0)  # a short write leaves a torn line: the reader reports it
                    self.log_errors += 1
                    outcome = "error"
            if update is not None:
                update(outcome)
        return outcome

    def close(self) -> None:
        if self._fd >= 0:
            os.close(self._fd)
            self._fd = -1


@dataclass
class LogRead:
    """What the after-stop reader found. ``unreadable_line`` is the first line that is torn or not JSON (1-based)."""

    lines: int = 0  # complete, parsed lines
    entries: list[dict[str, Any]] = field(default_factory=list)
    torn: bool = False  # the last line has no newline
    unreadable_line: int | None = None
    missing: bool = False

    @property
    def ok(self) -> bool:
        return not self.missing and self.unreadable_line is None


def read_log(path: str) -> LogRead:
    """Read a finished log. A missing file is ``missing``; a torn last line or an unparsable line is ``unreadable_line``."""
    result = LogRead()
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        result.missing = True
        return result
    except OSError:
        result.unreadable_line = 1
        return result
    with os.fdopen(fd, "rb") as handle:
        data = handle.read(READ_LIMIT_BYTES)
    parts = data.split(b"\n")
    tail = parts.pop()  # after the last newline: empty for a clean file
    for number, raw in enumerate(parts, start=1):
        try:
            entry = json.loads(raw.decode("utf-8"))
        except ValueError:
            entry = None
        if not isinstance(entry, dict):
            result.unreadable_line = number  # the entries before it stay; nothing after it is trusted
            return result
        result.entries.append(entry)
        result.lines = number
    if tail:
        result.torn = True
        result.unreadable_line = len(parts) + 1
    return result
