"""The host digest of guard protocol 3 (MULTI-CONSOLE 2.6, B1).

The first 16 bytes of SHA-256 over the console id, a zero byte and the host, as hex. The server and the guard each compute it
from their own copy of the config; the guard refuses a play whose digest differs. It is derived from a private host and is easy
to reverse over a home network, so it travels only on the guard's local socket: never into a transcript, a log, a repr or a
tracked file.
"""

from __future__ import annotations

import hashlib
import hmac

DIGEST_BYTES = 16


def host_digest(console_id: str, host: str) -> str:
    """Return the digest (32 hex characters) of ``console_id`` and ``host``."""
    material = console_id.encode("utf-8") + b"\x00" + host.encode("utf-8")
    return hashlib.sha256(material).digest()[:DIGEST_BYTES].hex()


def digests_equal(left: object, right: object) -> bool:
    """Constant-time comparison; anything that is not a string is unequal."""
    if not (isinstance(left, str) and isinstance(right, str)):
        return False
    return hmac.compare_digest(left.encode("utf-8"), right.encode("utf-8"))
