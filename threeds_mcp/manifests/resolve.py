"""Resolve a manifest's symbols to runtime addresses and readable regions.

Truth order: the running build's ``boot.txt`` (its LAST COMPLETE block) names the build id and the runtime
addresses it printed. The ELF fills in the rest (other symbols' addresses, sizes) only when the ELF's own
build id (the string held by the manifest's build-id symbol) equals the one in ``boot.txt``. The manifest's
own ``address`` values are a cross-check: a difference is reported in ``mismatches`` and never used.

``boot.txt`` sits in a folder the assistant may write, so its addresses are checked, not just believed: a
build-id-matched ELF that disagrees with it leaves the symbol without a region (W1-5), and every region must
lie inside :data:`APP_DATA_RANGE`. An ELF symbol makes a region only if it is an OBJECT placed inside an
allocated section (W1-4), and an ELF-supplied size is capped like a manifest size (W1-3).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from threeds_mcp.manifests.boot import BootBlock, BootError, parse_boot_text
from threeds_mcp.manifests.elf import ElfError, ElfSymbols
from threeds_mcp.manifests.schema import MAX_SYMBOL_SIZE, ManifestModel

# The virtual range a 3DS application's code, data, bss and heap live in, as a half-open [start, end): code is
# mapped at 0x00100000 (.text .rodata .data .bss follow) and the application heap runs 0x08000000..0x0FFFFFFF
# (3dbrew "Memory layout", user-mode process). The linear heap (0x14000000), VRAM (0x1F000000), the stack/TLS
# and shared memory lie outside it and are never readable. ONE constant on purpose: correct it here after the
# first hardware run if the real maps differ.
APP_DATA_RANGE = (0x00100000, 0x10000000)

# Fixed reasons (no file content is echoed into them).
NO_BOOT = "no usable boot.txt block"
ELF_NONE = "no ELF supplied"
ELF_UNUSABLE = "the ELF cannot be read"
ELF_NO_BUILD_SYMBOL = "the manifest declares no build id symbol, so the ELF cannot be matched to the running build"
ELF_NO_BUILD_ID = "the ELF does not hold a readable build id"
ELF_BUILD_MISMATCH = "the ELF's build id differs from boot.txt's: not used"
BOOT_DISAGREES = "boot.txt and the matching ELF disagree on the address: no region"
ELF_NOT_PLACED = "the ELF does not place this symbol inside an allocated data section: no region"
OUT_OF_RANGE = "the address is outside the application's data range: no region"


@dataclass(frozen=True)
class Resolution:
    """The outcome for one manifest.

    ``ok`` is False when no boot block was usable (then there are no regions). ``symbols`` maps a name to
    ``(address, size, source)`` with source ``boot`` or ``elf``; ``unresolved`` maps a name to why it has no
    address; ``regions`` are the (start, length) pairs reads may touch; ``mismatches`` are cross-check findings.
    """

    ok: bool
    reason: str = ""
    build_id: str = ""
    elf_status: str = ""
    symbols: dict[str, tuple[int, int | None, str]] = field(default_factory=dict)
    unresolved: dict[str, str] = field(default_factory=dict)
    regions: tuple[tuple[int, int], ...] = ()
    mismatches: tuple[str, ...] = ()


def _elf_trust(model: ManifestModel, block: BootBlock, elf: ElfSymbols | None) -> tuple[ElfSymbols | None, str]:
    if elf is None:
        return None, ELF_NONE
    if not model.build_id_symbol:
        return None, ELF_NO_BUILD_SYMBOL
    try:
        elf_id = elf.text(model.build_id_symbol)
    except ElfError:
        return None, ELF_NO_BUILD_ID
    if elf_id != block.build_id:
        return None, ELF_BUILD_MISMATCH
    return elf, "matches boot.txt"


def resolve(model: ManifestModel, boot_text: str | None, elf: ElfSymbols | None) -> Resolution:
    """Resolve ``model`` against ``boot_text`` and ``elf`` (either may be None)."""
    try:
        block = parse_boot_text(boot_text) if boot_text is not None else None
    except BootError as exc:
        return Resolution(False, str(exc))
    if block is None:
        return Resolution(False, NO_BOOT)
    trusted, elf_status = _elf_trust(model, block, elf)
    symbols: dict[str, tuple[int, int | None, str]] = {}
    unresolved: dict[str, str] = {}
    mismatches: list[str] = []
    regions: list[tuple[int, int]] = []
    for spec in model.symbols:
        elf_sym = trusted.symbols.get(spec.name) if trusted else None
        if trusted is not None and spec.name in trusted.ambiguous:
            unresolved[spec.name] = "the ELF has this name more than once with different addresses"
            continue
        boot_addr = block.addresses.get(spec.name)
        if elf_sym is not None and not elf_sym.placed:
            unresolved[spec.name] = ELF_NOT_PLACED
            continue
        if boot_addr is not None:
            address, source = boot_addr, "boot"
            if elf_sym is not None and elf_sym.value != boot_addr:
                mismatches.append(f"{spec.name}: boot.txt says 0x{boot_addr:08x}, the ELF 0x{elf_sym.value:08x} (no region)")
                unresolved[spec.name] = BOOT_DISAGREES
                continue
        elif elf_sym is not None:
            address, source = elf_sym.value, "elf"
        else:
            unresolved[spec.name] = "not in boot.txt" + ("" if trusted is not None else f" and {elf_status}")
            continue
        if elf_sym is not None and spec.address != elf_sym.value:
            mismatches.append(f"{spec.name}: manifest says 0x{spec.address:08x}, the ELF 0x{elf_sym.value:08x}")
        elif elf_sym is None and boot_addr is not None and spec.address != boot_addr:
            mismatches.append(f"{spec.name}: manifest says 0x{spec.address:08x}, boot.txt 0x{boot_addr:08x}")
        size = spec.size
        if elf_sym is not None:
            if size is None:
                size = elf_sym.size
            elif size != elf_sym.size:
                mismatches.append(f"{spec.name}: manifest size {size}, the ELF {elf_sym.size} (the smaller is used)")
                size = min(size, elf_sym.size)
        if size is not None:
            size = min(size, MAX_SYMBOL_SIZE)
        if not APP_DATA_RANGE[0] <= address < APP_DATA_RANGE[1]:
            unresolved[spec.name] = OUT_OF_RANGE
            continue
        symbols[spec.name] = (address, size, source)
        if size and address + size <= APP_DATA_RANGE[1]:
            regions.append((address, size))
    if trusted is not None:  # K7-4 break: a declared break function must be a FUNC in .text of the trusted ELF
        for name in model.break_names:
            found = trusted.symbols.get(name)
            if name in trusted.ambiguous or found is None or found.kind != "func" or found.section != ".text":
                mismatches.append(f"break function {name}: not a FUNC symbol in .text of the ELF")
    return Resolution(True, "", block.build_id, elf_status, symbols, unresolved, tuple(regions), tuple(mismatches))
