"""Decoder for Luma3DS exception dumps (``/luma/dumps/arm11`` and ``/luma/dumps/arm9``), KIT-PLAN K2.

Written from Luma's own writer by reading it: the ``ExceptionDumpHeader`` (``arm9/source/types.h``), the ARM11 writer
(``k11_extension/source/fatalExceptionHandlersMain.c``) and the ARM9 writer (``arm9/source/arm9_exception_handlers.c``),
and the screen text that reads the dump back (``arm9/source/exceptions.c``, ``detectAndProcessExceptionDumps``).
LumaTeam's ``luma3ds_exception_dump_parser`` is a reference only; no code is taken from it.

File layout (all little-endian)::

    header  40 bytes: magic u32[2] (0xDEADC0DE, 0xDEADCAFE), versionMinor u16, versionMajor u16, processor u16 (9 or
            11), core u16, type u32, totalSize, registerDumpSize, codeDumpSize, stackDumpSize, additionalDataSize
    regs    registerDumpSize bytes of u32: r0-r12, sp, lr, pc, cpsr; ARM11 adds [17] DFSR, [18] IFSR, [19] FAR,
            [20] FPEXC, [21] FPINST, [22] FPINST2
    code    codeDumpSize bytes that end just after the faulting instruction
    stack   stackDumpSize bytes from ``sp`` upward (to the end of its 4 KiB page)
    extra   ARM11: 8 bytes process name and the u64 title id; ARM9: a memory dump (kept as its size only)

Any magic, length or size mismatch raises :class:`CrashUndecodable`; the caller keeps the raw file.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

MAGIC = (0xDEADC0DE, 0xDEADCAFE)
_HEADER_FIELDS = struct.Struct("<IIHHHHIIIIII")
HEADER_SIZE = 40
MAX_FILE_BYTES = 4 * 1024 * 1024  # ARM9 dumps hold up to 1.5 MiB of memory; anything bigger is not a Luma dump

# The header is 2 u32 + 4 u16 + 6 u32 = 8 + 8 + 24 = 40 bytes (``type`` is a u32).
assert _HEADER_FIELDS.size == HEADER_SIZE

REG_NAMES = ("r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11", "r12", "sp", "lr", "pc", "cpsr")
EXCEPTION_NAMES = ("FIQ", "undefined instruction", "prefetch abort", "data abort")  # exceptions.c, handledExceptionNames
# exceptions.c faultStatusNames/faultStatusValues, paired
FAULT_STATUS = {
    0b1: "Alignment", 0b100: "Instr.cache maintenance op.", 0b1100: "Ext.Abort on translation - Lv1",
    0b1110: "Ext.Abort on translation - Lv2", 0b101: "Translation - Section", 0b111: "Translation - Page",
    0b11: "Access bit - Section", 0b110: "Access bit - Page", 0b1001: "Domain - Section", 0b1011: "Domain - Page",
    0b1101: "Permission - Section", 0b1111: "Permission - Page", 0b1000: "Precise External Abort",
    0b10110: "Imprecise External Abort", 0b10: "Debug event",
}  # fmt: skip
ARM11_REG_WORDS = 23
ARM9_REG_WORDS = 17
KERNEL_PANIC_ARM = 0xE12FFF7E  # bkpt 0xFFFE
SVC_BREAK_ARM = 0xEF00003C  # svc 0x3C
KERNEL_PANIC_THUMB = 0xDF3C  # svc 0x3C (exceptions.c checks this one as the panic marker)


class CrashUndecodable(ValueError):
    """The file is not a Luma exception dump this decoder knows; the text says why."""


@dataclass(frozen=True)
class CrashReport:
    """One decoded dump. ``registers`` maps ``r0``..``cpsr``; ``far``, ``fsr`` and ``fpexc`` are None where Luma saved none."""

    processor: int  # 9 or 11
    core: int
    version: tuple[int, int]
    exception: str  # a name from EXCEPTION_NAMES, with " (kernel panic)" or " (svcBreak)" where the code dump says so
    exception_type: int
    registers: dict[str, int]
    thumb: bool
    far: int | None
    fsr: int | None
    fault_status: str | None
    write_access: bool | None
    fpexc: int | None
    code: bytes
    stack: bytes
    stack_base: int  # the address the first stack byte came from (``sp``)
    process: str | None
    title_id: str | None  # 16 upper-case hex digits
    incomplete_dump: bool  # a data abort in abort or undefined mode: Luma failed to dump code and/or stack (exceptions.c "Incorrect dump")
    extra_size: int  # ARM9: the size of the memory dump that follows (not kept)


def _take(data: bytes, pos: int, size: int, what: str) -> tuple[bytes, int]:
    if size < 0 or pos + size > len(data):
        raise CrashUndecodable(f"{what} runs past the end of the file")
    return data[pos : pos + size], pos + size


def _marker(code: bytes, thumb: bool) -> str:
    """" (kernel panic)" or " (svcBreak)" where the last instruction of the code dump is one of them (exceptions.c)."""
    if not thumb and len(code) >= 4:
        word = struct.unpack("<I", code[-4:])[0]
        if word == KERNEL_PANIC_ARM:
            return " (kernel panic)"
        if word == SVC_BREAK_ARM:
            return " (svcBreak)"
    elif thumb and len(code) >= 2 and struct.unpack("<H", code[-2:])[0] == KERNEL_PANIC_THUMB:
        return " (kernel panic)"
    return ""


def parse_luma_crash(data: bytes) -> CrashReport:
    """Decode a Luma exception dump file; raise :class:`CrashUndecodable` on any magic, length or size mismatch."""
    if not isinstance(data, (bytes, bytearray)):
        raise CrashUndecodable("crash input must be bytes")
    data = bytes(data)
    if len(data) > MAX_FILE_BYTES:
        raise CrashUndecodable("file is larger than any Luma dump")
    if len(data) < HEADER_SIZE:
        raise CrashUndecodable("file is shorter than the 40-byte dump header")
    m0, m1, v_minor, v_major, processor, core, etype, total, reg_size, code_size, stack_size, extra_size = _HEADER_FIELDS.unpack_from(data)
    if (m0, m1) != MAGIC:
        raise CrashUndecodable("bad magic (not a Luma exception dump)")
    if processor not in (9, 11):
        raise CrashUndecodable(f"processor {processor} is neither 9 nor 11")
    if etype >= len(EXCEPTION_NAMES):
        raise CrashUndecodable(f"exception type {etype} is unknown")
    if reg_size != 4 * (ARM11_REG_WORDS if processor == 11 else ARM9_REG_WORDS):
        raise CrashUndecodable(f"register dump size {reg_size} does not fit ARM{processor}")
    if HEADER_SIZE + reg_size + code_size + stack_size + extra_size != total:
        raise CrashUndecodable("the header's total size is not the sum of its parts")
    if total != len(data):
        raise CrashUndecodable(f"the header says {total} bytes, the file has {len(data)}")
    pos = HEADER_SIZE
    raw_regs, pos = _take(data, pos, reg_size, "register dump")
    code, pos = _take(data, pos, code_size, "code dump")
    stack, pos = _take(data, pos, stack_size, "stack dump")
    extra, pos = _take(data, pos, extra_size, "additional data")
    words = struct.unpack(f"<{reg_size // 4}I", raw_regs)
    registers = dict(zip(REG_NAMES, words[:17], strict=True))
    thumb = bool(registers["cpsr"] & 0x20)
    far = fsr = fpexc = None
    write: bool | None = None
    status: str | None = None
    if processor == 11:
        if etype >= 2:
            fsr = words[18] if etype == 2 else words[17]  # IFSR for a prefetch abort, DFSR for a data abort
            status = FAULT_STATUS.get(fsr & 0xF)
        if etype == 3:
            far = words[19]
            write = bool(words[17] & (1 << 11))
        fpexc = words[20]
    process = title = None
    if processor == 11 and extra_size >= 16:
        process = extra[:8].split(b"\0", 1)[0].decode("ascii", "replace")
        title = f"{struct.unpack('<Q', extra[8:16])[0]:016X}"
    name = EXCEPTION_NAMES[etype] + (_marker(code, thumb) if etype == 2 else "")
    return CrashReport(processor, core, (v_major, v_minor), name, etype, registers, thumb, far, fsr, status, write, fpexc, code,
                       stack, registers["sp"], process, title,
                       etype == 3 and (registers["cpsr"] & 0xF) in (7, 11), extra_size if processor == 9 else 0)
