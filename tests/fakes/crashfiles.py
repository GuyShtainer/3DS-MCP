"""Writes Luma-format crash files and ``errdisp.txt`` text from parameters (KIT-PLAN K2's fakes).

The layout constants are written here from Luma's writers (``fatalExceptionHandlersMain.c``, ``arm9_exception_handlers.c``)
independently of ``threeds_mcp/files/crashfile.py``, so the parser test is not circular. Nothing here is a real game's file.
"""

from __future__ import annotations

import struct

ARM11_REGS = 23
ARM9_REGS = 17


def luma_crash(*, processor: int = 11, etype: int = 3, regs: dict[int, int] | None = None, code: bytes = b"", stack: bytes = b"",
               process: str | None = "kittest", title_id: int = 0x0004000000FF3500, extra: bytes | None = None, core: int = 0) -> bytes:
    """One dump. ``regs`` maps register index (0-16 core, 17 DFSR, 18 IFSR, 19 FAR, 20 FPEXC) to a value."""
    count = ARM11_REGS if processor == 11 else ARM9_REGS
    words = [0] * count
    for index, value in (regs or {}).items():
        words[index] = value
    reg_bytes = struct.pack(f"<{count}I", *words)
    if extra is None:
        extra = struct.pack("<8sQ", process.encode(), title_id) if processor == 11 and process is not None else b""
    total = 40 + len(reg_bytes) + len(code) + len(stack) + len(extra)
    header = struct.pack("<IIHHHHIIIIII", 0xDEADC0DE, 0xDEADCAFE, 3, 1, processor, core, etype, total, len(reg_bytes), len(code),
                         len(stack), len(extra))
    return header + reg_bytes + code + stack + extra


def errdisp_text(*, kind: str = "exception (data abort)", process: str = "kittest", title: str = "0004000000ff3500", pid: int = 31,
                 pc: int | None = 0x00100abc, code: int | None = None, reason: str | None = None, user: str | None = None,
                 booted: str = "2026-11-24 01:00:00") -> str:
    """One log entry the way ``ERRF_FormatError`` writes it (isLogFile true), ending in the dash line."""
    out = [f"Reported on:      2026-11-24 01:05:00", f"System booted on: {booted}", "", f"Error type:       {kind}", "",
           f"Process ID:       {pid}", f"Process name:     {process}", f"Process title ID: {title}", ""]
    if kind.startswith("exception"):
        names = ["r0", "r1", "r2", "r3", "r4", "r5", "r6", "r7", "r8", "r9", "r10", "r11", "r12", "sp", "lr", "pc", "cpsr"]
        values = {n: (pc if n == "pc" else 0x1000 + i) for i, n in enumerate(names)}
        for i in range(0, 16, 2):
            out.append(f"{names[i]:<9} {values[names[i]]:08x}          {names[i + 1]:<9} {values[names[i + 1]]:08x}")
        out.append(f"{'cpsr':<9} {values['cpsr']:08x}")
        out += [f"          {'far':<9} 00000004", f"{'fsr':<9} 00000005", ""]
    else:
        if pc is not None:
            out.append(f"Address:          0x{pc:08x}")
        if code is not None:
            out.append(f"Error code:       0x{code:08x}")
        if reason is not None:
            out.append(f"Reason:           {reason}")
    if user:
        out += ["", user]
    return "\n".join(out) + "\n\n" + "-" * 37 + "\n\n"
