"""Pairing by code (PROTOCOL.md section 3.2, PLAN 8.3): the Mac makes the 32-byte key and sends it to the console wrapped
under the code that is on the console's screen.

    Pairing key PK = HMAC-SHA256(code, "M3-pair-v1" || Nm || Np)        code = the 8 base32 characters, upper case ASCII
    W = K xor HMAC(PK, "wrap")          T = HMAC(PK, "tag" || W)
    PAIR_OK = HMAC(K, "paired" || Nm)

A wrong code fails ``T`` on the console: ERR BAD_AUTH, connection closed, one of three attempts. The code and the key are
secrets: nothing here prints or logs either, and no function returns the key except ``pair`` (to its caller, to be stored).
"""

from __future__ import annotations

import hashlib
import hmac
import os
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.auth import NONCE_LEN

CODE_LEN = 8
ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZ234567")
LABEL_PAIR = b"M3-pair-v1"
HELLO_FLAG_CODE_SHOWN = 0x0008  # HELLO_R state flag bit 3


class PairingError(link.LinkError):
    """Pairing did not finish. Nothing was stored on the Mac (the console may hold the key: see ``PairingMaybeStored``)."""


class PairingMaybeStored(PairingError):
    """The PAIR frame went out and no valid PAIR_OK came back: the console may now hold the new key."""


class PairingNotOpen(PairingError):
    """The console shows no pairing code (it is not on the MCP page, or the five minutes are up)."""


class PairingWrongCode(PairingError):
    """The console refused the code (wrong, expired, or the third wrong try). Read the new code off the screen."""


def normalize_code(text: str) -> str:
    """The code as the console shows it, with a dash or spaces allowed: 8 base32 characters, upper case.
    Raises ``ValueError`` (without echoing the text) for anything else."""
    code = "".join(text.replace("-", " ").split()).upper()
    if len(code) != CODE_LEN or not set(code) <= ALPHABET:
        raise ValueError(f"a pairing code is {CODE_LEN} letters A-Z and digits 2-7")
    return code


def _hmac(key: bytes, *parts: bytes) -> bytes:
    return hmac.new(key, b"".join(parts), hashlib.sha256).digest()


def pairing_key(code: str, nm: bytes, np: bytes) -> bytes:
    """PK = HMAC(code, "M3-pair-v1" || Nm || Np)."""
    return _hmac(code.encode("ascii"), LABEL_PAIR, nm, np)


def wrap_key(code: str, key: bytes, nm: bytes, np: bytes) -> tuple[bytes, bytes]:
    """``(W, T)`` for PAIR_FINISH."""
    if len(key) != frames.KEY_LEN:
        raise ValueError(f"the link key is {frames.KEY_LEN} bytes")
    pk = pairing_key(code, nm, np)
    mask = _hmac(pk, b"wrap")
    wrapped = bytes(a ^ b for a, b in zip(key, mask, strict=True))
    return wrapped, _hmac(pk, b"tag", wrapped)


def paired_proof(key: bytes, nm: bytes) -> bytes:
    """HMAC(K, "paired" || Nm): what the console answers in PAIR_OK once it has stored the key."""
    return _hmac(key, b"paired", nm)


def pair(
    host: str,
    port: int,
    code: str,
    *,
    random_bytes: Callable[[int], bytes] = os.urandom,
    clock: link.Clock = link.SYSTEM_CLOCK,
    io_timeout: float = link.IO_TIMEOUT_S,
) -> bytes:
    """Make a key, pair it with the console under ``code`` and return it for the caller to store. Raises ``PairingNotOpen``
    (no code on the console's screen), ``PairingWrongCode``, ``PairingError``, or the usual ``LinkError`` kinds
    (``LinkUnreachable``, ``LinkInert``, ``LinkLost``, ``LinkProtocolError``). On any error the console holds the key only if
    ``PAIR_OK`` was seen, and this function returned it."""
    code = normalize_code(code)
    key = random_bytes(frames.KEY_LEN)
    nm = random_bytes(NONCE_LEN)
    # the client is given a throwaway key: this connection never authenticates
    client = link.LinkClient(host, port, bytes(frames.KEY_LEN), io_timeout=io_timeout, random_bytes=random_bytes, clock=clock)
    sent = False
    try:
        hello = client.open_hello()
        if hello.inert:
            raise link.LinkInert("the fork reports that it does not match this Luma or console")
        if not hello.state_flags & HELLO_FLAG_CODE_SHOWN:
            raise PairingNotOpen("the console shows no pairing code")
        begin = client.exchange(frames.T_PAIR_BEGIN, nm)
        if begin.type == frames.T_ERR:
            error = client.error_of(begin)
            if error.code == frames.ErrorCode.UNSUPPORTED:
                raise PairingNotOpen("the console is not taking a pairing code")
            raise PairingWrongCode(str(error)) if error.code == frames.ErrorCode.BAD_AUTH else error
        if begin.type != frames.T_PAIR_R or len(begin.payload) != NONCE_LEN:
            raise link.LinkProtocolError("expected PAIR_R")
        wrapped, tag = wrap_key(code, key, nm, begin.payload)
        sent = True  # from here the console may hold the key even when no answer comes back
        finish = client.exchange(frames.T_PAIR_FINISH, wrapped + tag)
        if finish.type == frames.T_ERR:
            error = client.error_of(finish)
            raise PairingWrongCode(str(error)) if error.code == frames.ErrorCode.BAD_AUTH else error
        if finish.type != frames.T_PAIR_OK or not hmac.compare_digest(finish.payload, paired_proof(key, nm)):
            raise PairingError("the console did not prove it stored the key")
        return key
    except (PairingWrongCode, link.ConsoleError):
        raise  # the console answered with a refusal: it did not store the key
    except link.LinkError as exc:
        if sent:
            raise PairingMaybeStored(str(exc)) from exc
        raise
    finally:
        client.close()


def write_key_atomic(path: Path, key: bytes) -> None:
    """Write ``key`` to ``path`` through a temp file in the same folder (mode 0600, fsync) and rename it over the old file:
    a crash leaves the old key or the new one. Like ``store_rosalina_key``: exactly 32 bytes, read back after the rename,
    the folder fsynced."""
    if len(key) != frames.KEY_LEN:
        raise ValueError(f"the link key must be {frames.KEY_LEN} bytes")
    path.parent.mkdir(parents=True, exist_ok=True)
    part = path.with_name(path.name + ".new")
    part.unlink(missing_ok=True)
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(key)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(part, path)
    except BaseException:
        part.unlink(missing_ok=True)
        raise
    dir_fd = os.open(path.parent, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    if path.read_bytes() != key:
        raise OSError(f"{path.name} read back differently from what was written")


# ---------------------------------------------------------------- the `3ds-mcp pair` command
def run_pair(
    host: str,
    code: str,
    out: TextIO,
    err: TextIO,
    *,
    port: int = link.DEFAULT_PORT,
    replace: bool = False,
    read_key: Callable[[], bytes | None],
    store_key: Callable[[bytes], object],
    save_host: Callable[[str], object],
    replace_key: Callable[[bytes], object],
    random_bytes: Callable[[int], bytes] = os.urandom,
    clock: link.Clock = link.SYSTEM_CLOCK,
) -> int:
    """Pair this Mac with the console at ``host`` and store the key and the address. Exit code: 0 paired (and checked with a
    real connection), 1 pairing or storing failed, 2 a local problem (bad code, a key already stored). Neither the code
    nor the key is printed. The storing functions are passed in so a test never touches the user's config folder."""
    try:
        code = normalize_code(code)
    except ValueError as exc:
        print(f"3ds-mcp pair: {exc}", file=err)
        return 2
    try:
        existing = read_key()
    except Exception as exc:  # the stored key is unreadable: stop before the console is touched
        print(f"3ds-mcp pair: the stored link key is unusable ({type(exc).__name__}); nothing was changed", file=err)
        return 2
    if existing is not None and not replace:
        print("3ds-mcp pair: this Mac already holds a link key. Pair again only to replace it: add --replace "
              "(the console must show a code; press X on its MCP page).", file=err)
        return 2
    try:
        key = pair(host, port, code, random_bytes=random_bytes, clock=clock)
    except PairingNotOpen as exc:
        print(f"3ds-mcp pair: {exc}. Open the MCP page on the console (and press X for a new code).", file=err)
        return 1
    except PairingWrongCode:
        print("3ds-mcp pair: the console refused that code. Read the code on the console again (it changes after three "
              "wrong tries and after five minutes).", file=err)
        return 1
    except PairingMaybeStored as exc:
        print(f"3ds-mcp pair: pairing failed after the key was sent: {exc}. The console may now hold the new key and this Mac "
              "does not. Press Y on the console's MCP page to forget this Mac, then pair again.", file=err)
        return 1
    except link.LinkError as exc:
        print(f"3ds-mcp pair: pairing failed: {exc}", file=err)
        return 1
    try:
        if existing is not None:
            replace_key(key)  # one atomic step: a crash leaves the old key or the new one, never none
        else:
            store_key(key)
        save_host(host)
    except Exception as exc:
        print(f"3ds-mcp pair: the console accepted the key but this Mac could not save it ({type(exc).__name__}). Press Y "
              "on the console's MCP page to forget this Mac, then pair again.", file=err)
        return 1
    try:
        client = link.LinkClient(host, port, key, clock=clock, random_bytes=random_bytes)
        with client:
            client.ping()
    except link.LinkError as exc:
        print(f"3ds-mcp pair: paired and saved, but the first connection failed: {exc}", file=err)
        return 1
    print("paired; the key is stored in the server's config folder", file=out)
    return 0
