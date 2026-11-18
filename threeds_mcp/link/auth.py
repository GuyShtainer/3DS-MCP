"""The auth exchange of PROTOCOL.md section 3.3: the three HMACs and the check of the console's proof.

``K`` is the 32-byte key (``/luma/mcp/key.bin`` on the console). It is a secret: nothing here prints or logs it.
"""

from __future__ import annotations

import hashlib
import hmac

from threeds_mcp.link.frames import KEY_LEN

NONCE_LEN = 16
LABEL_AUTH = b"M3-auth-v1"
LABEL_OK = b"M3-ok-v1"
LABEL_SESSION = b"M3-sess-v1"


def _mac(key: bytes, *parts: bytes) -> bytes:
    if len(key) != KEY_LEN:
        raise ValueError(f"the link key is {KEY_LEN} bytes")
    return hmac.new(key, b"".join(parts), hashlib.sha256).digest()


def auth_mac(key: bytes, console_nonce: bytes, mac_nonce: bytes, role: int) -> bytes:
    """HMAC(K, "M3-auth-v1" || Nc || Nm || role): the Mac's proof in the AUTH frame."""
    return _mac(key, LABEL_AUTH, console_nonce, mac_nonce, bytes([role]))


def expected_auth_r(key: bytes, mac_nonce: bytes, console_nonce: bytes) -> bytes:
    """HMAC(K, "M3-ok-v1" || Nm || Nc): the console's proof in the AUTH_R frame."""
    return _mac(key, LABEL_OK, mac_nonce, console_nonce)


def session_key(key: bytes, console_nonce: bytes, mac_nonce: bytes) -> bytes:
    """HMAC(K, "M3-sess-v1" || Nc || Nm): the key that tags the frames of this connection."""
    return _mac(key, LABEL_SESSION, console_nonce, mac_nonce)


def auth_payload(key: bytes, console_nonce: bytes, mac_nonce: bytes, role: int) -> bytes:
    """The AUTH payload: role (u8), Nm (16), the HMAC (32)."""
    return bytes([role]) + mac_nonce + auth_mac(key, console_nonce, mac_nonce, role)


def check_auth_r(key: bytes, mac_nonce: bytes, console_nonce: bytes, payload: bytes) -> bool:
    """True when the AUTH_R payload proves the console holds the key (constant-time compare)."""
    return hmac.compare_digest(expected_auth_r(key, mac_nonce, console_nonce), payload)
