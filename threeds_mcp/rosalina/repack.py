"""PACK-1 step 2: `repack IN OUT` shrinks the packed `.code` of a Rosalina module `.cxi` and rebuilds the file around it.

The console's kernel unpacks `.code` at boot, so one wrong byte means no boot. The rule above all others:
OUT is written only after (1) the input passed every check below, (2) two independent unpackers
(`blz.unpack_in_place`, a port of the Luma3DS routine, and `blz.unpack_reference`, a plain forward decoder) gave back
exactly the original code from the NEW stream, and (3) the rebuilt file passed the same checks again and differed from
the input only in the fields listed under "What changes". On any doubt nothing is written and the exit code is 1.
The packed format and its sources are written at the top of `blz.py`.

What a module `.cxi` is (3dbrew "NCCH", "NCCH/Extended Header", "ExeFS"; makerom `ncch.c`, `exefs.c`; Luma3DS `firm.c`):
    0x000  RSA-2048 signature (PKCS#1 v1.5, SHA-256) over bytes 0x100..0x200
    0x100  header: magic "NCCH", contentSize at 0x104 (0x200-byte units), exheader hash at 0x160, exheader size at 0x180,
           flags at 0x188..0x190 (flags[6] = unit shift, flags[7] bit 2 = NoCrypto), plain region 0x190, logo 0x198,
           ExeFS offset/size/hashed-size at 0x1A0/0x1A4/0x1A8 (0x200-byte units), RomFS 0x1B0/0x1B4/0x1B8,
           ExeFS superblock hash at 0x1C0 (SHA-256 of the first hashed-size units of the ExeFS), RomFS hash at 0x1E0
    0x200  exheader (0x400 bytes) then its access descriptor (0x400 bytes, public key at +0x500 of the exheader);
           SystemControlInfo.flag at exheader+0xD, bit 0 = ".code is packed"; text/ro/data code sizes at exheader+0x18/
           0x28/0x38
    ExeFS  0x200-byte header (ten 16-byte file entries: name, offset, size; 0x20 reserved; ten SHA-256 hashes stored in
           reverse order, so the first file's hash is at +0x1E0), then each file padded to 0x200
A Rosalina module has exactly one ExeFS file, `.code` at offset 0, and the ExeFS is the last thing in the file. The Luma3DS
build (`makerom -nocodepadding`, `EnableCompress: true` in `rosalina.rsf`) writes it that way.

What changes when `.code` gets another size: contentSize (0x104), ExeFS size (0x1A4), ExeFS hash (0x1C0), the `.code`
size and hash in the ExeFS header, the `.code` bytes with their zero padding, and the header signature. Nothing else.
The header signature is re-made with the published makerom test key: the module's own access descriptor carries that
key's public half, and re-signing the unchanged header reproduces the existing signature byte for byte (tested), so the
rebuilt header is as valid as the original. A module whose access descriptor carries any other key is refused. Luma3DS
itself checks only size, magic and title of an external module (`firm.c`), so the signature is a consistency matter.

Usage: python3 -m threeds_mcp.rosalina.repack IN OUT [--cap BYTES] [--json PATH]
Exit 0: OUT written (packed, or a copy of IN when packing does not make the file smaller; the line says which).
Exit 1: refused, OUT untouched. Exit 2: bad arguments. Deterministic; no recursion; about 10 s for the Rosalina module.
Matches never overlap their own output (length <= distance, as makerom writes them); see `blz.pack`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import struct
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.rosalina import blz, cxi

# The makerom "test PKI" key (makerom/src/pki/test.h, MIT licence, published in the makerom source). Public data, not a secret.
TEST_MODULUS = int(
    "cac588c7f12a092b7649c0a835751082c2b5e5b2e9c81888f39889bf9de6e40b"
    "715ddd3f138271f2ed318699d947fec57a7593e1f86dc63d9be11599e1c2e05c"
    "384b35a24d3ee2cefbb308a3dd0c2631849227c88a8ec883a86ca7a339719ef1"
    "349101df114a9cf98bf92f46440a7238f38b6d233389bf6634a786e6adf2def9"
    "ab16a140eed8f76cdc0092cb3149fc266424088fc660ff1ee3f0ddfb6d0d0f49"
    "7cad03ec9f6358fa46dfa2640ecc8557e72c617f59b8627d590ef684969942b0"
    "398380b5522e073f92e39ef547eba7d7d415f1228232be2ad08c01cc30a91196"
    "f6e92bea0ef82d0db191d51a9451b98539b0af9f549e99e146e56fe25f4b4e23",
    16,
)

TEST_PRIVATE_EXPONENT = int(
    "3e2bbeba7f290252bf1bf1e4212fd9761e39234a6dff99f633aa2b62030a0e15"
    "ac16b9856377f5742461b1016eeb72241e5dfa8fa85a101447bd05a07ee5ff60"
    "872a1831c1396cd545bb290504fb7aa268215fed4efe646069bd96d0a7063d53"
    "7b6892885086ee065d72739a39b6723b200139df37281ef53963bc2af25eab1a"
    "99e45bebe636306c40016160cc55896dca7ee064787f7b26ae3ea3124516f6c8"
    "d0b94f91111211bbbb7fabc782dc4a619c14ae29fd3a601393192f5449b24434"
    "5814d72f7025a048667655879b25776d0b75988ba639403c217f2a24c1a5c1dc"
    "5a5754f603f6ad5133406d5c265e299282e529137d7dfe0873bc5dc4e92bd671",
    16,
)

UNIT = 0x200
EXHEADER_SIZE = 0x400
PUBKEY_OFFSET = 0x200 + 0x500  # access descriptor ncchPubKey, 0x100 bytes
SIG_LEN = 0x100
SHA256_PREFIX = bytes.fromhex("3031300d060960864801650304020105000420")  # DigestInfo for SHA-256
CODE_NAME = b".code\0\0\0"
EXEFS_HEADER = 0x200
HASH_SLOTS_AT = 0xC0  # ten hashes, last file first
SCI_FLAG = 0x200 + 0xD  # SystemControlInfo.flag
CODE_SIZE_FIELDS = (0x200 + 0x18, 0x200 + 0x28, 0x200 + 0x38)  # text, ro, data codeSize

# Header bytes that may differ between IN and OUT (offset, length), for the header and the ExeFS header.
HEADER_FREE = ((0x000, SIG_LEN), (0x104, 4), (0x1A4, 4), (0x1C0, 0x20))
EXEFS_HEADER_FREE = ((12, 4), (HASH_SLOTS_AT + 9 * 0x20, 0x20))  # the .code size, the .code hash


class RepackError(ValueError):
    """The input or the result failed a check; nothing is written."""


def sha256(data: bytes) -> bytes:
    return hashlib.sha256(data).digest()


def _u32(data: bytes, offset: int) -> int:
    return struct.unpack_from("<I", data, offset)[0]


def _put32(buffer: bytearray, offset: int, value: int) -> None:
    struct.pack_into("<I", buffer, offset, value)


# ------------------------------------------------------------------ RSA (PKCS#1 v1.5, SHA-256), standard library only

def _encode(message: bytes) -> bytes:
    body = SHA256_PREFIX + sha256(message)
    return b"\x00\x01" + b"\xff" * (SIG_LEN - len(body) - 3) + b"\x00" + body


def sign(message: bytes) -> bytes:
    """The signature of `message` under the makerom test key."""
    return pow(int.from_bytes(_encode(message), "big"), TEST_PRIVATE_EXPONENT, TEST_MODULUS).to_bytes(SIG_LEN, "big")


def verify(message: bytes, signature: bytes, modulus: int) -> bool:
    if len(signature) != SIG_LEN:
        return False
    value = int.from_bytes(signature, "big")
    if value >= modulus:
        return False
    return pow(value, 0x10001, modulus).to_bytes(SIG_LEN, "big") == _encode(message)


# ------------------------------------------------------------------ reading a module

@dataclass(frozen=True)
class Module:
    """The parts of a module `.cxi` that matter here, all checked."""

    data: bytes
    exefs_offset: int
    exefs_size: int  # bytes
    code: bytes  # the .code file exactly as stored (the BLZ stream), without ExeFS padding
    total: int  # unpacked length stated by the exheader

    @property
    def before_exefs(self) -> bytes:
        return self.data[: self.exefs_offset]


def _zero(data: bytes, start: int, length: int, what: str) -> None:
    if any(data[start : start + length]):
        raise RepackError(f"{what} is not all zero (not a Rosalina module layout)")


def read_module(data: bytes, cap: int) -> Module:
    """Check `data` as a Rosalina module with a packed `.code` and return its parts. Raises RepackError on any doubt."""
    found = cxi.problems_bytes(data, cap)
    if found:
        raise RepackError("the file fails the loader checks: " + ", ".join(found))
    if len(data) < 0xA00 + EXEFS_HEADER or len(data) % UNIT:
        raise RepackError("the file is not a whole number of 0x200-byte units or is too short")
    if data[0x188 + 6] != 0:
        raise RepackError("flags[6] (media unit shift) is not 0")
    if not data[0x188 + 7] & 4:
        raise RepackError("the NoCrypto flag is not set: the content is encrypted")
    for offset, what in ((0x190, "plain region"), (0x198, "logo"), (0x1B0, "RomFS"), (0x1E0, "RomFS hash")):
        _zero(data, offset, 8 if what != "RomFS hash" else 0x20, what)
    if _u32(data, 0x1B8):
        raise RepackError("a RomFS hashed size is set")
    if _u32(data, 0x180) != EXHEADER_SIZE:
        raise RepackError("the exheader size is not 0x400")
    if sha256(data[0x200 : 0x200 + EXHEADER_SIZE]) != data[0x160:0x180]:
        raise RepackError("the exheader hash in the header does not match the exheader")
    if not data[SCI_FLAG] & 1:
        raise RepackError("the exheader says .code is NOT packed (compress flag clear): refusing to pack an unpacked file")
    if data[PUBKEY_OFFSET : PUBKEY_OFFSET + SIG_LEN] != TEST_MODULUS.to_bytes(SIG_LEN, "big"):
        raise RepackError("the access descriptor key is not the makerom test key: the header cannot be re-signed")
    if not verify(data[0x100:0x200], data[:SIG_LEN], TEST_MODULUS):
        raise RepackError("the header signature does not verify under the access descriptor key")
    exefs_offset = _u32(data, 0x1A0) * UNIT
    exefs_size = _u32(data, 0x1A4) * UNIT
    if _u32(data, 0x1A8) != 1:
        raise RepackError("the ExeFS hashed size is not one unit")
    if exefs_offset != 0xA00 or exefs_size < 2 * UNIT or exefs_offset + exefs_size != len(data):
        raise RepackError("the ExeFS is not the last thing in the file, right after the exheader and descriptor")
    if _u32(data, 0x104) * UNIT != len(data):
        raise RepackError("contentSize does not match the file length")
    exefs = data[exefs_offset:]
    if exefs[:8] != CODE_NAME or _u32(exefs, 8) != 0:
        raise RepackError("the first ExeFS file is not .code at offset 0")
    code_len = _u32(exefs, 12)
    if code_len == 0 or EXEFS_HEADER + (code_len + UNIT - 1) // UNIT * UNIT != len(exefs):
        raise RepackError("the .code size does not fill the ExeFS")
    _zero(exefs, 16, 0xA0 - 16, "the other ExeFS file entries")
    _zero(exefs, 0xA0, 0x20, "the ExeFS reserved bytes")
    _zero(exefs, HASH_SLOTS_AT, 9 * 0x20, "the other ExeFS hash slots")
    code = exefs[EXEFS_HEADER : EXEFS_HEADER + code_len]
    _zero(exefs, EXEFS_HEADER + code_len, len(exefs) - EXEFS_HEADER - code_len, "the ExeFS padding")
    if sha256(code) != exefs[HASH_SLOTS_AT + 9 * 0x20 : HASH_SLOTS_AT + 10 * 0x20]:
        raise RepackError("the .code hash in the ExeFS header is wrong")
    if sha256(exefs[:EXEFS_HEADER]) != data[0x1C0:0x1E0]:
        raise RepackError("the ExeFS hash in the header is wrong")
    total = sum(_u32(data, offset) for offset in CODE_SIZE_FIELDS)
    return Module(data=data, exefs_offset=exefs_offset, exefs_size=exefs_size, code=code, total=total)


# ------------------------------------------------------------------ rebuilding

def rebuild(module: Module, new_code: bytes) -> bytes:
    """The module file with `new_code` as its `.code`: the sizes, hashes and signature made again, the rest untouched."""
    padded = (len(new_code) + UNIT - 1) // UNIT * UNIT
    exefs = bytearray(EXEFS_HEADER + padded)
    exefs[:EXEFS_HEADER] = module.data[module.exefs_offset : module.exefs_offset + EXEFS_HEADER]
    exefs[EXEFS_HEADER : EXEFS_HEADER + len(new_code)] = new_code
    _put32(exefs, 12, len(new_code))
    exefs[HASH_SLOTS_AT + 9 * 0x20 : HASH_SLOTS_AT + 10 * 0x20] = sha256(new_code)
    out = bytearray(module.before_exefs + bytes(exefs))
    _put32(out, 0x104, len(out) // UNIT)
    _put32(out, 0x1A4, len(exefs) // UNIT)
    out[0x1C0:0x1E0] = sha256(bytes(exefs[:EXEFS_HEADER]))
    out[:SIG_LEN] = sign(bytes(out[0x100:0x200]))
    return bytes(out)


def _only_allowed_differences(before: bytes, after: bytes, free: tuple[tuple[int, int], ...], what: str) -> None:
    if len(before) != len(after):
        raise RepackError(f"{what}: length changed")
    mask = bytearray(len(before))
    for start, length in free:
        mask[start : start + length] = b"\xff" * length
    for index, (a, b) in enumerate(zip(before, after)):
        if a != b and not mask[index]:
            raise RepackError(f"{what}: byte 0x{index:X} changed but is not one of the fields that may change")


def check_result(before: Module, out: bytes, cap: int) -> Module:
    """Everything that must hold of OUT, found again from OUT's own bytes (it shares no state with the rebuild)."""
    after = read_module(out, cap)
    if len(after.before_exefs) != len(before.before_exefs):
        raise RepackError("the part before the ExeFS changed length")
    _only_allowed_differences(before.before_exefs, after.before_exefs, HEADER_FREE, "header")
    head = before.data[before.exefs_offset : before.exefs_offset + EXEFS_HEADER]
    _only_allowed_differences(head, after.data[after.exefs_offset : after.exefs_offset + EXEFS_HEADER], EXEFS_HEADER_FREE, "ExeFS header")
    if after.total != before.total:
        raise RepackError("the unpacked length stated by the exheader changed")
    return after


@dataclass(frozen=True)
class Result:
    packed: bool  # False: OUT is a copy of IN because packing did not make the file smaller
    in_size: int
    out_size: int
    code_in: int  # stored .code size, bytes
    code_out: int
    raw_size: int  # unpacked code
    raw_sha256: str
    unpackers: tuple[str, ...]

    def as_dict(self) -> dict[str, object]:
        return {
            "packed": self.packed,
            "in_size": self.in_size,
            "out_size": self.out_size,
            "code_stored_in": self.code_in,
            "code_stored_out": self.code_out,
            "code_unpacked": self.raw_size,
            "code_unpacked_sha256": self.raw_sha256,
            "unpackers": list(self.unpackers),
        }


def repack_bytes(data: bytes, cap: int | None = None) -> tuple[bytes, Result]:
    """The repacked module for `data`, or RepackError. Never returns a file it has not verified."""
    limit = len(data) if cap is None else cap
    module = read_module(data, max(limit, len(data)))
    try:
        raw = blz.unpack_in_place(module.code)
        reference = blz.unpack_reference(module.code)
    except blz.BlzError as exc:
        raise RepackError(f"the input .code does not unpack: {exc}") from exc
    if raw != reference:
        raise RepackError("the two unpackers disagree about the input .code")
    if len(raw) != module.total:
        raise RepackError("the unpacked .code length is not the exheader's text+ro+data size")
    try:
        stream = blz.pack(raw)
        # pack() verifies already; this is the second, separate look at the very bytes that will be written
        if blz.unpack_in_place(stream) != raw or blz.unpack_reference(stream) != raw:
            raise RepackError("the new stream does not unpack to the original code")
    except blz.BlzError as exc:
        raise RepackError(f"packing failed: {exc}") from exc
    out = rebuild(module, stream)
    after = check_result(module, out, max(limit, len(out)))
    if blz.unpack_in_place(after.code) != raw or blz.unpack_reference(after.code) != raw:
        raise RepackError("the code read back from the rebuilt file is not the original")
    names = ("in-place-luma3ds-port", "reference-makerom-order")  # no spaces: build.sh passes the JSON as one word
    info = dict(
        in_size=len(data), code_in=len(module.code), raw_size=len(raw), raw_sha256=hashlib.sha256(raw).hexdigest(), unpackers=names
    )
    if len(out) >= len(data):
        return data, Result(packed=False, out_size=len(data), code_out=len(module.code), **info)
    if len(out) > limit:
        raise RepackError(f"the result of {len(out)} bytes is over the cap of {limit}")
    return out, Result(packed=True, out_size=len(out), code_out=len(after.code), **info)


def write_atomic(path: Path, content: bytes) -> None:
    """Write beside `path`, then rename over it, so OUT is whole or absent."""
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(content)
        os.replace(temp, path)
    except BaseException:
        if os.path.exists(temp):
            os.unlink(temp)
        raise


def repack(source: Path, target: Path, cap: int | None = None) -> Result:
    if source.resolve() == target.resolve():
        raise RepackError("IN and OUT are the same file")
    out, result = repack_bytes(source.read_bytes(), cap)
    write_atomic(target, out)
    return result


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="repack", description="repack the .code of a Rosalina module .cxi")
    parser.add_argument("source", metavar="IN")
    parser.add_argument("target", metavar="OUT")
    parser.add_argument("--cap", type=lambda v: int(v, 0), default=None, help="size cap in bytes the result must fit")
    parser.add_argument("--json", default=None, metavar="PATH", help="write the sizes and hashes as JSON")
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    json_written = False
    try:
        source, target = Path(args.source), Path(args.target)
        if source.resolve() == target.resolve():
            raise RepackError("IN and OUT are the same file")
        out, result = repack_bytes(source.read_bytes(), args.cap)
        # The JSON goes first: if it cannot be written, OUT has not been touched ("Exit 1: refused, OUT untouched").
        if args.json:
            Path(args.json).write_text(json.dumps(result.as_dict(), indent=2, sort_keys=True) + "\n", encoding="utf-8")
            json_written = True
        write_atomic(target, out)
    except (RepackError, OSError) as exc:
        if json_written:
            Path(args.json).unlink(missing_ok=True)  # OUT failed after the JSON: leave no report for a file that is not there
        print(f"REFUSED {exc}", file=sys.stderr)
        return 1
    if result.packed:
        print(f"packed {args.source} -> {args.target}: file {result.in_size} -> {result.out_size} bytes, "
              f".code {result.code_in} -> {result.code_out} (unpacked {result.raw_size}, sha256 {result.raw_sha256})")
    else:
        print(f"not smaller: {args.target} is a copy of {args.source} ({result.in_size} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
