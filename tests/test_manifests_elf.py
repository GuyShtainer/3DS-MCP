"""Lane W1: the ELF32 symbol reader (rules: bounded, refuses wrong class/endianness/machine, only ElfError escapes)."""

from __future__ import annotations

import random
import struct

import pytest

from tests.fakes.manifests import make_elf, real_elf_path
from threeds_mcp.manifests.elf import MAX_ELF_BYTES, ElfError, parse_elf

REAL = real_elf_path()
needs_real = pytest.mark.skipif(REAL is None, reason="testapp/0MCPTEST.elf not built here")


def test_synthetic_elf_symbols_and_build_id() -> None:
    elf = parse_elf(make_elf({"g_frame": (0x121000, 4)}, "bid-1"))
    assert elf.symbols["g_frame"].value == 0x121000 and elf.symbols["g_frame"].size == 4
    assert elf.symbols["g_frame"].section == ".bss" and elf.symbols["g_frame"].kind == "object"
    assert elf.text("g_build_id") == "bid-1"


@needs_real
def test_real_testapp_elf_symbols_match_the_manifest_sizes() -> None:
    assert REAL is not None
    elf = parse_elf(REAL.read_bytes())
    sizes = {"g_frame": 4, "g_ms": 4, "g_shot": 44, "g_loss": 20}
    for name, size in sizes.items():
        assert elf.symbols[name].size == size, name
    build_id = elf.text("g_build_id")
    assert build_id and elf.symbols["g_build_id"].size == (64 if build_id.endswith("+probe") else len(build_id) + 1)  # testapp/Makefile


@pytest.mark.parametrize(
    ("kwargs", "text"),
    [({"machine": 3}, "ARM"), ({"ei_class": 2}, "ELF32"), ({"ei_data": 2}, "little-endian")],
)
def test_refuses_wrong_machine_class_endianness(kwargs: dict[str, int], text: str) -> None:
    with pytest.raises(ElfError, match=text):
        parse_elf(make_elf(**kwargs))


def test_refuses_bad_magic_empty_and_short() -> None:
    for blob in (b"", b"\x7fEL", b"MZ" + b"\0" * 100, b"\x7fELF" + b"\0" * 10):
        with pytest.raises(ElfError):
            parse_elf(blob)


def test_refuses_non_bytes_and_oversize(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(ElfError):
        parse_elf("text")  # type: ignore[arg-type]
    monkeypatch.setattr("threeds_mcp.manifests.elf.MAX_ELF_BYTES", 100)
    with pytest.raises(ElfError, match="larger"):
        parse_elf(make_elf())
    assert MAX_ELF_BYTES > 1 << 20


def test_every_truncation_raises_only_elferror() -> None:
    blob = make_elf({"g_frame": (0x121000, 4)})
    for cut in range(len(blob) - 1):
        try:
            parse_elf(blob[:cut])
        except ElfError:
            pass  # a cut inside the section table or a table it points to must be refused, never an IndexError


def test_truncated_before_section_table_is_refused() -> None:
    blob = make_elf({"g_frame": (0x121000, 4)})
    with pytest.raises(ElfError, match="lies outside"):
        parse_elf(blob[: len(blob) - 10])


def test_corrupt_fields_are_refused() -> None:
    blob = bytearray(make_elf({"g_frame": (0x121000, 4)}))
    shoff = struct.unpack_from("<I", blob, 32)[0]
    cases = {
        "shoff past end": (32, struct.pack("<I", 0xFFFFFFF0)),
        "shnum huge": (48, struct.pack("<H", 60000)),
        "shstrndx out of range": (50, struct.pack("<H", 99)),
        "shentsize wrong": (46, struct.pack("<H", 12)),
    }
    for label, (offset, patch) in cases.items():
        bad = bytearray(blob)
        bad[offset : offset + len(patch)] = patch
        with pytest.raises(ElfError):
            parse_elf(bytes(bad))
        assert label
    # a .symtab whose size is not a multiple of 16, and one whose offset is wild
    for field_offset, value in ((20, 17), (16, 0xFFFFFF00)):  # sh_size, sh_offset of section 3
        bad = bytearray(blob)
        struct.pack_into("<I", bad, shoff + 3 * 40 + field_offset, value)
        with pytest.raises(ElfError):
            parse_elf(bytes(bad))


def test_symbol_name_offset_outside_strtab_is_refused() -> None:
    blob = bytearray(make_elf({"g_frame": (0x121000, 4)}))
    shoff = struct.unpack_from("<I", blob, 32)[0]
    symtab_off = struct.unpack_from("<I", blob, shoff + 3 * 40 + 16)[0]
    struct.pack_into("<I", blob, symtab_off + 16, 0x7FFFFFFF)  # first real symbol's st_name
    with pytest.raises(ElfError, match="string table"):
        parse_elf(bytes(blob))


def test_symbol_in_a_missing_section_is_refused() -> None:
    with pytest.raises(ElfError, match="section that does not exist"):
        parse_elf(make_elf(extra=(("g_odd", 1, 1, 77),)))


def test_duplicate_names_with_different_values_are_ambiguous_not_guessed() -> None:
    elf = parse_elf(make_elf({"g_x": (0x300000, 4)}, extra=(("g_x", 0x300010, 4, 2),)))
    assert "g_x" not in elf.symbols and "g_x" in elf.ambiguous
    same = parse_elf(make_elf({"g_x": (0x300000, 4)}, extra=(("g_x", 0x300000, 4, 2),)))
    assert same.symbols["g_x"].value == 0x300000


def test_contents_refuses_bss_and_missing_and_bad_text() -> None:
    elf = parse_elf(make_elf({"g_frame": (0x121000, 4)}, "ok"))
    with pytest.raises(ElfError, match="no initialised bytes"):
        elf.contents("g_frame", 4)
    with pytest.raises(ElfError, match="not in the ELF"):
        elf.contents("nope", 4)
    with pytest.raises(ElfError, match="printable"):
        parse_elf(make_elf(build_id="")).text("g_build_id")
    with pytest.raises(ElfError, match="printable"):
        parse_elf(make_elf(build_id="a\x01b")).text("g_build_id")


def test_random_corruption_never_leaks_other_exceptions() -> None:
    rng = random.Random(1234)
    blobs = [make_elf({"g_frame": (0x121000, 4), "g_ms": (0x121004, 4)})]
    if REAL is not None:
        blobs.append(REAL.read_bytes()[:200_000] + b"")  # a truncated real file
    for blob in blobs:
        for _ in range(300):
            bad = bytearray(blob)
            for _ in range(rng.randint(1, 8)):
                bad[rng.randrange(len(bad))] = rng.randrange(256)
            try:
                parse_elf(bytes(bad))
            except ElfError:
                pass
