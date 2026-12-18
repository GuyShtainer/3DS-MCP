"""What a transcript line may contain: JSON-safe cleaning, secret redaction, path scrubbing, the 16 KiB cap.

Redaction is best effort and the transcript is private: do not share one without reading it first.

* A KEY is secret when, split into lower-case tokens (on ``_ - .``, spaces and camelCase), one token is in
  ``SECRET_TOKENS``, two adjacent tokens are in ``SECRET_PAIRS``, or the whole key is in ``SECRET_WHOLE``. So
  ``exit_code``, ``status_code``, ``opcode``, ``barcode``, ``author``, ``auth_ok`` and ``tokens`` stay visible while
  ``passphrase``, ``api-key``, ``apiKey``, ``pwd``, ``cookie``, ``bearer`` and ``pin`` are hidden.
* A string VALUE has URL passwords, ``bearer <token>`` and ``password=...``-style pairs masked, the home directory
  replaced by ``~`` and the login name by ``<user>``.
"""

from __future__ import annotations

import copy
import getpass
import hashlib
import json
import math
import re
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

MAX_LINE_BYTES = 16 * 1024  # one transcript line, newline included; over it the entry is shortened
REDACTED = "[redacted]"
REDACTED_TOP_KEYS = ("args", "params")
# keys this module owns: a caller entry carrying one at its top level is refused (inside ``args`` they are plain data)
RESERVED = ("_v", "_t", "_seq", "_prev", "_hmac", "_truncated", "_original_bytes", "_luma")
CORE_KEYS = ("event", "tool", "class", "reason", "latch", "action", "path", "stem", "call_id", "verdict")
PROTECTED_KEYS = frozenset({"path", "class", "reason", "latch", "tool", "call_id"})  # shortened last
SECRET_TOKENS = frozenset({
    "password", "passwd", "pwd", "passphrase", "secret", "token", "apikey", "cookie", "bearer", "pin",
    "credential", "credentials", "authorization",
})  # fmt: skip
SECRET_PAIRS = frozenset({("api", "key"), ("private", "key"), ("access", "key"), ("session", "id"), ("bind", "code"), ("host", "digest")})  # ("host", "digest"): the guard's host digest (MULTI-CONSOLE 2.7); a bare `digest` is evidence (a plan's digest)
SECRET_WHOLE = frozenset({"auth", "code", "peer", "host", "addr"})  # `code` alone is the guard's bind code; exit_code etc. are evidence; `peer`, `host` and `addr` are a console's address (MULTI-CONSOLE 2.7)
KEEP_LEVELS = (512, 128, 32)  # string lengths a shortening pass cuts down to
_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SPLIT = re.compile(r"[\s_.\-]+")
_URL_PASSWORD = re.compile(r"(?P<head>[A-Za-z][A-Za-z0-9+.\-]*://[^/\s:@]*):(?P<pw>[^/\s@]*)@")
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=\-]+")
_PAIR = re.compile(r"(?i)\b(password|passwd|pwd|token|secret|passphrase)(\s*[:=]\s*)\S+")
USER_MIN_CHARS = 3


def is_secret_key(key: str) -> bool:
    """True when the key name says its value is a secret (token rules in the module text)."""
    text = str(key)
    if text.strip().lower() in SECRET_WHOLE:
        return True
    tokens = [part for part in _SPLIT.split(_CAMEL.sub(" ", text).lower()) if part]
    if any(token in SECRET_TOKENS for token in tokens):
        return True
    return any(pair in SECRET_PAIRS for pair in zip(tokens, tokens[1:], strict=False))


def redact(value: Any) -> Any:
    """Replace the value of every secret-named key, at any depth."""
    if isinstance(value, dict):
        return {key: (REDACTED if is_secret_key(key) else redact(item)) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


class Scrubber:
    """Masks secrets and the user's identity in string values. Built once per store (home and login are read then)."""

    def __init__(self) -> None:
        homes: set[str] = set()
        try:
            home = Path.home()
            homes.update({str(home), str(home.resolve())})
        except (RuntimeError, OSError):
            pass
        self._homes = sorted((h.rstrip("/") for h in homes if len(h.rstrip("/")) > 1), key=len, reverse=True)
        try:
            login = getpass.getuser()
        except (OSError, KeyError, ImportError):
            login = ""
        self._user = re.compile(rf"(?<![A-Za-z0-9_]){re.escape(login)}(?![A-Za-z0-9_])") if len(login) >= USER_MIN_CHARS else None

    def text(self, value: str) -> str:
        """Return ``value`` with URL passwords, bearer tokens, ``password=`` pairs, the home path and the login masked."""
        out = _URL_PASSWORD.sub(r"\g<head>:***@", value)
        out = _BEARER.sub("bearer ***", out)
        out = _PAIR.sub(r"\1\2***", out)
        for home in self._homes:
            out = out.replace(home, "~")
        if self._user is not None:
            out = self._user.sub("<user>", out)
        return out


def canonical(obj: Mapping[str, Any]) -> str:
    """The one JSON spelling a line is signed and written in (sorted keys, ASCII, no NaN)."""
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


def clean(value: Any, scrub: Callable[[str], str], depth: int = 0) -> Any:
    """Make ``value`` strictly JSON-safe: finite floats, str keys, bytes summarised, strings scrubbed."""
    if depth > 12:
        return "[too deep]"
    if isinstance(value, str):
        return scrub(value)
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else repr(value)
    if isinstance(value, (bytes, bytearray, memoryview)):
        raw = bytes(value)
        return {"bytes": len(raw), "sha1": hashlib.sha1(raw).hexdigest()}  # noqa: S324 - a fingerprint, not security
    if isinstance(value, Mapping):
        return {str(key): clean(item, scrub, depth + 1) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [clean(item, scrub, depth + 1) for item in value]
    text = getattr(value, "value", None)
    if isinstance(text, (str, int)):
        return scrub(text) if isinstance(text, str) else text
    return scrub(repr(value)[:200])


def _escaped_len(text: str) -> int:
    return len(json.dumps(text, ensure_ascii=True)) - 2


def _leaves(node: Any, protected: bool, out: list[tuple[int, bool, Any, Any]]) -> None:
    items = node.items() if isinstance(node, dict) else enumerate(node)
    for key, item in list(items):
        guard = protected or (isinstance(key, str) and key in PROTECTED_KEYS)
        if isinstance(item, str):
            out.append((len(item), guard, node, key))
        elif isinstance(item, (dict, list)):
            _leaves(item, guard, out)


def _cut(text: str, keep: int) -> str:
    return text[:keep] + f"...[truncated, {len(text)} chars]"


def fit_line(body: dict[str, Any], render: Callable[[dict[str, Any]], str]) -> str:
    """Return ``render(body)``, shortened until it fits ``MAX_LINE_BYTES`` (newline included).

    Strings are cut longest first, unprotected ones before ``PROTECTED_KEYS`` (each cut value says how long it was,
    the keys all stay). Only when that is not enough does a whole ``args`` / ``params`` value go, and last of all
    only the core keys survive. A shortened line carries ``_truncated: true``.
    """
    line = render(body)
    if len(line) + 1 <= MAX_LINE_BYTES:
        return line
    work = copy.deepcopy(body)
    work["_truncated"] = True
    for keep in KEEP_LEVELS:
        leaves: list[tuple[int, bool, Any, Any]] = []
        _leaves(work, False, leaves)
        leaves.sort(key=lambda leaf: (leaf[1], -leaf[0]))  # unprotected first, longest first
        excess = len(render(work)) + 1 - MAX_LINE_BYTES
        for length, _guard, node, key in leaves:
            if excess <= 0:
                break
            if length <= keep + 32:
                continue
            old = node[key]
            node[key] = _cut(old, keep)
            excess -= _escaped_len(old) - _escaped_len(node[key])
        line = render(work)
        if len(line) + 1 <= MAX_LINE_BYTES:
            return line
    for key in (*REDACTED_TOP_KEYS, *sorted(k for k in work if isinstance(work[k], (dict, list)) and k not in REDACTED_TOP_KEYS)):
        if key in work and isinstance(work[key], (dict, list)):
            size = len(canonical({"v": work[key]}))
            work[key] = f"[truncated {type(work[key]).__name__}, {size} bytes]"
            line = render(work)
            if len(line) + 1 <= MAX_LINE_BYTES:
                return line
    core = {key: work[key] for key in (*CORE_KEYS, "_luma", "_v", "_t", "_seq", "_prev") if key in work}
    core["_truncated"] = True
    core["_original_bytes"] = len(line)
    return render({key: (value[:200] if isinstance(value, str) and key != "_prev" else value) for key, value in core.items()})
