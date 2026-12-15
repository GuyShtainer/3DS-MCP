"""Read a CIA the way ``n3ds_cia_inspect`` needs (PLAN 5.1, 8.0): facts only, never decrypts.

Layout used (3dbrew "CIA", "TMD", "NCCH", "ExeFS"): CIA header (0x2020 bytes) -> certificate chain ->
ticket -> TMD -> content -> meta, each section starting on a 0x40 boundary. Content 0 is the main NCCH.
A CIA whose content 0 is encrypted, or whose NCCH lacks the NoCrypto flag, is refused (``CIA_ENCRYPTED``).
"""

from __future__ import annotations

import hashlib
import os
import stat
import struct
from dataclasses import dataclass
from pathlib import Path

MAX_CIA_BYTES = 64 << 20
PAGE = 0x1000
CIA_HEADER_SIZE = 0x2020
USER_TITLE_HIGH = 0x00040000

# TMD signature type -> (signature size, padding) (3dbrew "Title metadata")
_SIG_SIZES = {
    0x010000: 0x200 + 0x3C, 0x010001: 0x100 + 0x3C, 0x010002: 0x3C + 0x40,
    0x010003: 0x200 + 0x3C, 0x010004: 0x100 + 0x3C, 0x010005: 0x3C + 0x40,
}  # fmt: skip
_TMD_HEADER = 0xC4
_TMD_INFO_RECORDS = 0x900
_CHUNK_SIZE = 0x30


class CiaError(Exception):
    """The CIA is refused; ``reason`` is ``CIA_INVALID`` or ``CIA_ENCRYPTED``."""

    def __init__(self, reason: str, text: str) -> None:
        super().__init__(f"{reason}: {text}")
        self.reason = reason
        self.text = text


@dataclass(frozen=True)
class Segment:
    """One code-set segment from the exheader: load address, size in pages, size in bytes."""

    address: int
    pages: int
    size: int


@dataclass(frozen=True)
class CiaInfo:
    """The facts of a CIA. ``code`` is the ExeFS ``.code`` AS STORED (see ``code_compressed``)."""

    title_id: int
    save_size: int
    content0_encrypted: bool
    nocrypto: bool
    text: Segment
    ro: Segment
    data: Segment
    code: bytes
    code_sha1: str
    size: int
    sha1: str
    code_compressed: bool = False  # exheader compress bit; BLZ decompression is not implemented (scope change)
    services: tuple[str, ...] = ()  # the exheader's ARM11 service access list (KIT-PLAN R10.2); empty names left out
    fs_access: tuple[str, ...] = ()  # the exheader's file-system access bits by name (KIT-PLAN K10-2a); bits with no name are ``bitN``
    name_raw: bytes = b""  # exheader 0x0-0x7 as stored (B1 init decodes and refuses; ``_parse`` never refuses on it)
    cpu_804: bool = False  # exheader 0x20C bit 1 (New 3DS 804 MHz mode)
    l2: bool = False  # exheader 0x20C bit 0 (New 3DS L2 cache)
    core2: bool | None = None  # kernel-flags descriptor bit 13; None when not exactly one such descriptor


def _align(value: int, to: int = 0x40) -> int:
    return (value + to - 1) // to * to


def _u32(buf: bytes, at: int, big: bool = False) -> int:
    return int(struct.unpack_from(">I" if big else "<I", buf, at)[0])


def _u64(buf: bytes, at: int, big: bool = False) -> int:
    return int(struct.unpack_from(">Q" if big else "<Q", buf, at)[0])


def _need(buf: bytes, at: int, length: int, what: str) -> None:
    if at < 0 or length < 0 or at + length > len(buf):
        raise CiaError("CIA_INVALID", f"{what} lies outside the file")


def read_regular(path: Path, max_bytes: int) -> bytes:
    """Read a regular, non-symlink file of at most ``max_bytes`` (O_NOFOLLOW), else ``CiaError``."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise CiaError("CIA_INVALID", f"cannot open the file safely ({exc.strerror or 'error'})") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise CiaError("CIA_INVALID", "not a regular file")
        if st.st_size > max_bytes:
            raise CiaError("CIA_INVALID", f"larger than {max_bytes} bytes")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(max_bytes + 1)
    finally:
        os.close(fd)
    if len(data) > max_bytes:
        raise CiaError("CIA_INVALID", f"larger than {max_bytes} bytes")
    return data


SERVICE_LIST_AT = 0x250  # exheader offsets of the ARM11 local caps' service access list (3dbrew "NCCH/Extended Header")
SERVICE_LIST_ENTRIES = 32 + 2  # 32 entries at 0x250, then the 2 extended entries at 0x350; 8 bytes each, NUL padded


def _services(exh: bytes) -> tuple[str, ...]:
    """The service names the exheader asks for (printable ASCII only; an entry that is not printable is shown as ``?``-filled)."""
    names = []
    for index in range(SERVICE_LIST_ENTRIES):
        raw = exh[SERVICE_LIST_AT + 8 * index : SERVICE_LIST_AT + 8 * index + 8].split(b"\0", 1)[0]
        if raw:
            names.append("".join(chr(b) if 0x20 <= b < 0x7F else "?" for b in raw))
    return tuple(names)


FS_ACCESS_AT = 0x248  # exheader: the storage info's file-system access word (u64 LE; the top byte is other attributes, not bits)
FS_ACCESS_BITS = (  # 3dbrew "NCCH/Extended Header", filesystem access info, bit 0 first
    "CategorySystemApplication", "CategoryHardwareCheck", "CategoryFileSystemTool", "Debug", "TwlCardBackup", "TwlNandData", "Boss",
    "DirectSdmc", "Core", "CtrNandRo", "CtrNandRw", "CtrNandRoWrite", "CategorySystemSettings", "CardBoard", "ExportImportIvs",
    "DirectSdmcWrite", "SwitchCleanup", "SaveDataMove", "Shop", "Shell", "CategoryHomeMenu", "SeedDB",
)  # fmt: skip


def _fs_access(exh: bytes) -> tuple[str, ...]:
    """The names of the file-system access bits set in the exheader (bits 0 to 55; the top byte is other attributes)."""
    word = _u64(exh, FS_ACCESS_AT) & (1 << 56) - 1
    return tuple(FS_ACCESS_BITS[b] if b < len(FS_ACCESS_BITS) else f"bit{b}" for b in range(56) if word >> b & 1)


KERNEL_CAPS_AT = 0x370  # exheader: the 28 ARM11 kernel-capability descriptors (u32 LE each; 3dbrew "NCCH/Extended Header")
KERNEL_CAPS_COUNT = 28
KERNEL_FLAGS_PREFIX = 0x1FE  # a descriptor whose top 9 bits are 0b111111110 is the kernel-flags one
KERNEL_FLAGS_CORE2_BIT = 13  # CanAccessCore2 (makerom writes it from the RSF)


def _core2(exh: bytes) -> bool | None:
    """Bit 13 of the one kernel-flags descriptor; None when there is not exactly one such descriptor."""
    words = [_u32(exh, KERNEL_CAPS_AT + 4 * i) for i in range(KERNEL_CAPS_COUNT)]
    flags = [w for w in words if w >> 23 == KERNEL_FLAGS_PREFIX]
    if len(flags) != 1:
        return None
    return bool(flags[0] >> KERNEL_FLAGS_CORE2_BIT & 1)


def _segment(exh: bytes, at: int) -> Segment:
    return Segment(_u32(exh, at), _u32(exh, at + 4), _u32(exh, at + 8))


def parse_cia(data: bytes) -> CiaInfo:
    """Parse the bytes of a CIA (see module doc); raises only ``CiaError``."""
    try:
        return _parse(data)
    except CiaError:
        raise
    except (struct.error, IndexError, ValueError, OverflowError) as exc:  # belt: every read is also bounds-checked
        raise CiaError("CIA_INVALID", "malformed header") from exc


@dataclass(frozen=True)
class _Located:
    """Where the walk of the CIA ended: the TMD's facts and where content 0 starts."""

    title_id: int
    version: int
    c_type: int
    c_size: int
    content_at: int
    content_size: int


def _locate(data: bytes) -> _Located:
    """The CIA header, section sizes, TMD and content chunk 0 (everything before content 0 is read)."""
    _need(data, 0, 0x20, "CIA header")
    header_size = _u32(data, 0)
    if header_size != CIA_HEADER_SIZE:
        raise CiaError("CIA_INVALID", f"CIA header size {header_size:#x} is not {CIA_HEADER_SIZE:#x}")
    cert_size, ticket_size, tmd_size, meta_size = (_u32(data, 8 + 4 * i) for i in range(4))
    content_size = _u64(data, 0x18)
    cert_at = _align(header_size)
    ticket_at = _align(cert_at + cert_size)
    tmd_at = _align(ticket_at + ticket_size)
    content_at = _align(tmd_at + tmd_size)
    _need(data, tmd_at, tmd_size, "TMD")
    if content_at + content_size > len(data):
        raise CiaError("CIA_INVALID", "content size is larger than the file")
    if content_at + content_size + meta_size > len(data):
        raise CiaError("CIA_INVALID", "meta size is larger than the file")
    tmd = data[tmd_at : tmd_at + tmd_size]
    _need(tmd, 0, 4, "TMD signature type")
    sig_type = _u32(tmd, 0, big=True)
    if sig_type not in _SIG_SIZES:
        raise CiaError("CIA_INVALID", f"unknown TMD signature type {sig_type:#x}")
    head = 4 + _SIG_SIZES[sig_type]
    _need(tmd, head, _TMD_HEADER + _TMD_INFO_RECORDS, "TMD header")
    title_id = _u64(tmd, head + 0x4C, big=True)
    version = struct.unpack_from(">H", tmd, head + 0x9C)[0]
    count = struct.unpack_from(">H", tmd, head + 0x9E)[0]
    if count < 1:
        raise CiaError("CIA_INVALID", "TMD lists no content")
    chunk_at = head + _TMD_HEADER + _TMD_INFO_RECORDS
    _need(tmd, chunk_at, _CHUNK_SIZE, "TMD content chunk 0")
    c_index, c_type = struct.unpack_from(">HH", tmd, chunk_at + 4)
    c_size = _u64(tmd, chunk_at + 8, big=True)
    if c_index != 0:
        raise CiaError("CIA_INVALID", "first content chunk is not index 0")
    if title_id >> 32 != USER_TITLE_HIGH:
        raise CiaError("CIA_INVALID", f"title ID high {title_id >> 32:#010x} is not an application (0x00040000)")
    return _Located(title_id, version, c_type, c_size, content_at, content_size)


def _parse(data: bytes) -> CiaInfo:
    where = _locate(data)
    title_id, c_type, c_size, content_at, content_size = where.title_id, where.c_type, where.c_size, where.content_at, where.content_size
    if c_type & 0x0001:
        raise CiaError("CIA_ENCRYPTED", "content 0 is encrypted; 3DS-MCP never decrypts")
    if c_size > content_size:
        raise CiaError("CIA_INVALID", "content 0 is larger than the content section")
    ncch = data[content_at : content_at + c_size]
    _need(ncch, 0, 0x200, "NCCH header")
    if ncch[0x100:0x104] != b"NCCH":
        raise CiaError("CIA_INVALID", "content 0 is not an NCCH")
    if not ncch[0x18F] & 0x04:
        raise CiaError("CIA_ENCRYPTED", "NCCH is not marked NoCrypto; 3DS-MCP never decrypts")
    program_id = _u64(ncch, 0x118)
    if program_id != title_id:
        raise CiaError("CIA_INVALID", "NCCH program ID differs from the TMD title ID")
    exh_len = _u32(ncch, 0x180)
    if exh_len < 0x400:
        raise CiaError("CIA_INVALID", "NCCH has no extended header")
    _need(ncch, 0x200, 0x400, "exheader")
    exh = ncch[0x200:0x600]
    compressed = bool(exh[0x0D] & 1)
    text, ro, dat = _segment(exh, 0x10), _segment(exh, 0x20), _segment(exh, 0x30)
    save_size = _u64(exh, 0x1C0)
    exefs_at, exefs_len = _u32(ncch, 0x1A0) * 0x200, _u32(ncch, 0x1A4) * 0x200
    if exefs_len == 0:
        raise CiaError("CIA_INVALID", "NCCH has no ExeFS")
    _need(ncch, exefs_at, exefs_len, "ExeFS")
    exefs = ncch[exefs_at : exefs_at + exefs_len]
    code = None
    for i in range(10):
        name = exefs[16 * i : 16 * i + 8].rstrip(b"\0")
        off, size = struct.unpack_from("<II", exefs, 16 * i + 8)
        if name == b".code":
            _need(exefs, 0x200 + off, size, ".code")
            code = exefs[0x200 + off : 0x200 + off + size]
            break
    if code is None:
        raise CiaError("CIA_INVALID", "ExeFS has no .code")
    return CiaInfo(
        title_id=title_id, save_size=save_size, content0_encrypted=False, nocrypto=True, text=text, ro=ro, data=dat,
        code=code, code_sha1=hashlib.sha1(code).hexdigest(), size=len(data), sha1=hashlib.sha1(data).hexdigest(),
        code_compressed=compressed, services=_services(exh), fs_access=_fs_access(exh),
        name_raw=bytes(exh[0:8]), cpu_804=bool(exh[0x20C] & 2), l2=bool(exh[0x20C] & 1), core2=_core2(exh),
    )  # fmt: skip


def inspect_cia(path: Path, *, max_bytes: int = MAX_CIA_BYTES) -> CiaInfo:
    """Read ``path`` (regular file, no symlink, <= ``max_bytes``) and parse it."""
    return parse_cia(read_regular(Path(path), max_bytes))


# ---- what the link install needs (PLAN 7.2 step 1) -----------------------------------------------------------------------
NCCH_SEED_FLAG = 0x20  # NCCH flags byte 7 (header offset 0x18F): "using a new keyY generator" (3dbrew NCCH); the title needs a seed


@dataclass(frozen=True)
class InstallFacts:
    """The facts ``n3ds_title_install`` needs. ``needs_seed`` is None when content 0 is encrypted (the flags cannot be read); the link
    install then refuses the CIA as ``CIA_ENCRYPTED``, as it does when the NCCH lacks NoCrypto. A CIA that needs no decrypting by this tool is not required: AM installs it."""

    title_id: int
    version: int
    size: int
    sha256: str
    content0_encrypted: bool
    needs_seed: bool | None
    nocrypto: bool = False  # NCCH flag 0x18F bit 0x04; False when content 0 is encrypted (not read)
    save_size: int | None = None  # exheader SaveDataSize; None when content 0 is encrypted, the NCCH is not NoCrypto or it has no exheader to read


def install_facts(data: bytes) -> InstallFacts:
    """Parse the bytes of a CIA for an install over the link. Raises only ``CiaError`` (``CIA_INVALID``). The seed flag at
    0x18F, bit 0x20, is read only when content 0 is not encrypted."""
    try:
        where = _locate(data)
        encrypted = bool(where.c_type & 0x0001)
        needs_seed: bool | None = None
        save_size: int | None = None
        nocrypto = False
        if not encrypted:
            if where.c_size > where.content_size:
                raise CiaError("CIA_INVALID", "content 0 is larger than the content section")
            ncch = data[where.content_at : where.content_at + where.c_size]
            _need(ncch, 0, 0x200, "NCCH header")
            if ncch[0x100:0x104] != b"NCCH":
                raise CiaError("CIA_INVALID", "content 0 is not an NCCH")
            needs_seed = bool(ncch[0x18F] & NCCH_SEED_FLAG)
            nocrypto = bool(ncch[0x18F] & 0x04)
            # the exheader is plain only when the NCCH says NoCrypto (0x18F bit 0x04); otherwise its bytes are ciphertext
            if ncch[0x18F] & 0x04 and _u32(ncch, 0x180) >= 0x400 and len(ncch) >= 0x200 + 0x400:
                save_size = _u64(ncch, 0x200 + 0x1C0)
    except CiaError:
        raise
    except (struct.error, IndexError, ValueError, OverflowError) as exc:
        raise CiaError("CIA_INVALID", "malformed header") from exc
    return InstallFacts(where.title_id, where.version, len(data), hashlib.sha256(data).hexdigest(), encrypted, needs_seed, nocrypto, save_size)


def inspect_install(path: Path, *, max_bytes: int = MAX_CIA_BYTES) -> tuple[InstallFacts, bytes]:
    """Read ``path`` (regular file, no symlink, <= ``max_bytes``) and return its install facts and its bytes."""
    data = read_regular(Path(path), max_bytes)
    return install_facts(data), data
