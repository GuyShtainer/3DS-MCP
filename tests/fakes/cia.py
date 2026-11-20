"""A generated CIA the console's header check accepts (rosalina-mcp/src/core/cia.c): a real ticket id, a TMD with the same id
and a version, one NCCH content. Made-up title ids only (high word 0x00040000); no game bytes."""

import struct

from tests.test_install_cia import build_ncch

SD_HIGH = 0x00040000_00000000


def sd_title(n: int) -> int:
    """A made-up SD application title id."""
    return SD_HIGH | 0x00F00000 | n


def make_cia(title_id: int, *, version: int = 1, encrypted: bool = False, seed: bool = False, pad: int = 0, save_size: int = 0, code: bytes = b"CODE" * 64,
             nocrypto: bool = True, exheader: bool = True) -> bytes:
    """``pad`` zero bytes after the NCCH make the content (and so the file) larger, e.g. past the 16 KB header window."""
    ncch = bytearray(build_ncch(title_id, code=code, save_size=save_size, nocrypto=nocrypto))
    if not exheader:
        ncch[0x180:0x184] = b"\0\0\0\0"  # extended header size 0: no exheader to read
    if seed:
        ncch[0x18F] |= 0x20
    ncch += b"\0" * pad
    sig_type, sig = 0x010004, 0x100 + 0x3C
    tmd = bytearray(4 + sig + 0xC4 + 0x900 + 0x30)
    struct.pack_into(">I", tmd, 0, sig_type)
    head = 4 + sig
    struct.pack_into(">Q", tmd, head + 0x4C, title_id)
    struct.pack_into(">H", tmd, head + 0x9C, version)
    struct.pack_into(">H", tmd, head + 0x9E, 1)
    struct.pack_into(">IHHQ", tmd, head + 0xC4 + 0x900, 0, 0, 1 if encrypted else 0, len(ncch))
    ticket = bytearray(0x350)
    struct.pack_into(">I", ticket, 0, sig_type)
    struct.pack_into(">Q", ticket, 0x140 + 0x9C, title_id)
    cert = b"\1" * 0x40
    align = lambda n: n + (-n % 0x40)  # noqa: E731
    out = bytearray(0x2020)
    struct.pack_into("<IHHIIII", out, 0, 0x2020, 0, 0, len(cert), len(ticket), len(tmd), 0)
    struct.pack_into("<Q", out, 0x18, len(ncch))
    for part in (cert, ticket, tmd):
        out += b"\0" * (align(len(out)) - len(out))
        out += part
    out += b"\0" * (align(len(out)) - len(out))
    out += ncch
    return bytes(out)
