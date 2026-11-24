"""Fake manifests: the test app's manifest (values from recipes/testapp/app.toml), implementing ``ManifestsFacade``."""

from __future__ import annotations

import pytest

from threeds_mcp.server.facade import Manifest

TESTAPP = Manifest(
    name="testapp",
    title_id="000400000F3DE700",
    process_name="0MCPTEST",
    logs=("sdmc:/3ds-mcp/testapp/boot.txt", "sdmc:/3ds-mcp/testapp/edges.csv", "sdmc:/3ds-mcp/testapp/frames.csv"),
    writable=("sdmc:/3ds-mcp/testapp/",),
    build_id_symbol="g_build_id",
    frame_symbol="g_frame",
    regions=((0x100000, 0x20000),),  # the fake app's .data/.bss: boot.txt addresses 0x100000.. and 0x110000..
)


class FakeManifests:
    """Holds ``TESTAPP`` unless given others."""

    def __init__(self, *manifests: Manifest) -> None:
        self._by_name = {m.name: m for m in (manifests or (TESTAPP,))}

    def names(self) -> list[str]:
        return list(self._by_name)

    def get(self, name: str) -> Manifest | None:
        return self._by_name.get(name)

    def for_process(self, process_name: str) -> Manifest | None:
        return next((m for m in self._by_name.values() if m.process_name == process_name), None)


# ---------------------------------------------------------------- Lane W1 helpers (additive)
import struct  # noqa: E402

from pathlib import Path  # noqa: E402

_REPO = Path(__file__).resolve().parents[2]
RECIPES = _REPO / "recipes"


_ELF_INPUTS = (("source", ("*.c", "*.h", "*.s")), ("core", ("*.c", "*.h", "*.s")), ("include", ("*.h",)), (".", ("Makefile",)))


def _newest_input_mtime(testapp: Path) -> float:
    """Newest mtime among the files that build the ELF (testapp/Makefile: SOURCES ``source core``, INCLUDES ``include core``)."""
    times = [f.stat().st_mtime for sub, pats in _ELF_INPUTS for pat in pats for f in (testapp / sub).glob(pat) if f.is_file()]
    return max(times, default=0.0)


def real_elf_path() -> Path | None:
    """``testapp/0MCPTEST.elf`` (git-ignored): this checkout's, else the main checkout's next to it; None if absent."""
    for root in (_REPO, _REPO.parent / "3DS-MCP"):
        candidate = root / "testapp" / "0MCPTEST.elf"
        if candidate.is_file():
            return candidate
    return None


def fresh_real_elf_path() -> Path | None:
    """Like ``real_elf_path()``, but call it only inside a test: skips when the ELF is older than the newest file that
    builds it (a stale ELF; never rebuilt here)."""
    elf = real_elf_path()
    if elf is not None and elf.stat().st_mtime < _newest_input_mtime(_REPO / "testapp"):
        pytest.skip("testapp/0MCPTEST.elf is older than the testapp sources that build it (stale; rebuild on the PC)")
    return elf


def make_elf(symbols: dict[str, tuple[int, int]] | None = None, build_id: str = "abc123", *, machine: int = 40,
             ei_class: int = 1, ei_data: int = 1, extra: tuple[tuple[str, int, int, int], ...] = (),
             bss_size: int = 0x40000) -> bytes:  # fmt: skip
    """A tiny valid ELF32 ARM: ``.rodata`` holds ``g_build_id``; the other ``symbols`` ({name: (addr, size)}) are in
    ``.bss``. ``extra`` adds raw (name, value, size, shndx) OBJECT symbols (duplicates, odd sections)."""
    rodata_addr, bss_addr = 0x100000, 0x110000  # .bss spans 0x110000 + bss_size (0x40000 by default; holds every test symbol)
    rodata = build_id.encode() + b"\0"
    syms = [("g_build_id", rodata_addr, len(rodata), 1)]
    syms += [(n, a, s, 2) for n, (a, s) in (symbols or {}).items()] + list(extra)
    strtab, name_offsets = b"\0", []
    for name, *_ in syms:
        name_offsets.append(len(strtab))
        strtab += name.encode() + b"\0"
    symtab = b"\0" * 16 + b"".join(
        struct.pack("<IIIBBH", off, v, sz, (1 << 4) | 1, 0, shndx) for off, (_n, v, sz, shndx) in zip(name_offsets, syms)
    )
    names = ["", ".rodata", ".bss", ".symtab", ".strtab", ".shstrtab"]
    shstr, shoffs = b"", []
    for n in names:
        shoffs.append(len(shstr))
        shstr += n.encode() + b"\0"
    body = rodata
    off_rodata = 52
    off_symtab = off_rodata + len(body)
    off_strtab = off_symtab + len(symtab)
    off_shstr = off_strtab + len(strtab)
    off_sh = off_shstr + len(shstr)
    sh = [
        (0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
        (shoffs[1], 1, 2, rodata_addr, off_rodata, len(rodata), 0, 0, 1, 0),
        (shoffs[2], 8, 3, bss_addr, off_shstr, bss_size, 0, 0, 4, 0),
        (shoffs[3], 2, 0, 0, off_symtab, len(symtab), 4, 1, 4, 16),
        (shoffs[4], 3, 0, 0, off_strtab, len(strtab), 0, 0, 1, 0),
        (shoffs[5], 3, 0, 0, off_shstr, len(shstr), 0, 0, 1, 0),
    ]
    ident = b"\x7fELF" + bytes([ei_class, ei_data, 1]) + b"\0" * 9
    header = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, machine, 1, 0, 0, off_sh, 0, 52, 0, 0, 40, len(sh), 5)
    return header + body + symtab + strtab + shstr + b"".join(struct.pack("<10I", *row) for row in sh)


def boot_text(build_id: str = "abc123", **addresses: int) -> str:
    """A ``boot.txt`` block like the test app writes (``%p`` prints ``0x...``), ended by a blank line."""
    lines = [f"build_id={build_id}", "start_ms=1234"] + [f"{n}_addr=0x{a:x}" for n, a in addresses.items()]
    return "\n".join(lines) + "\n\n"

