"""ELFs for the C10 scan tests: a clean one, and ones with a service name, an svc or a NAND id (wraps ``tests/elf_synth``)."""

from __future__ import annotations

import struct

from tests.elf_synth import Sym, data_sec, make_elf, rodata, text

BUILD_ID = "k4a-test-build"


def elf(*, services: tuple[str, ...] = (), code: bytes = b"\x01\x02\x03\x04\x05\x06\x07\x08", words: tuple[int, ...] = (), build_id: str = BUILD_ID) -> bytes:
    """A small ARM ELF with ``g_build_id`` in .rodata. ``services`` are NUL-separated names in .rodata; ``words`` literal words in .data."""
    text_bytes = build_id.encode() + b"\0"
    names = b"".join(s.encode() + b"\0" for s in services)
    ro = rodata((text_bytes + b"\0" * (-len(text_bytes) % 4) + names + b"\0" * 4), 0x200000)
    data = data_sec(b"".join(struct.pack("<I", w) for w in words) or b"\0" * 8)
    return make_elf([text(code), ro, data], [Sym("g_build_id", ".rodata", 0x200000, len(text_bytes))])


ARM_SVC_BACKDOOR = struct.pack("<I", 0xEF00007B)
THUMB_SVC_BACKDOOR = struct.pack("<H", 0xDF7B) + b"\0\0"
