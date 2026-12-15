"""Lane W1: boot.txt's last complete block, build-id matching, address truth order and readable regions."""

from __future__ import annotations

import pytest

from tests.fakes.manifests import boot_text, make_elf
from threeds_mcp.manifests import BootError, parse_boot_text, parse_elf, parse_manifest, resolve
from threeds_mcp.manifests.resolve import ELF_BUILD_MISMATCH, ELF_NO_BUILD_SYMBOL, ELF_NONE, NO_BOOT

MANIFEST = """
title_id = "000400000F3DE701"
process_name = "MYAPP"
symbols = ["g_frame", "g_ms", "g_build_id"]
[symbol.g_frame]
address = "0x00121000"
size = 4
[symbol.g_ms]
address = "0x00121004"
[symbol.g_build_id]
address = "0x00100000"
"""
MODEL = parse_manifest("myapp", MANIFEST)
ELF = parse_elf(make_elf({"g_frame": (0x121000, 4), "g_ms": (0x121004, 4)}, "bid-A"))


# ---------------------------------------------------------------- boot.txt
def test_last_complete_block_wins() -> None:
    text = boot_text("old", g_frame=0x1) + boot_text("new", g_frame=0x2, g_ms=0x3)
    block = parse_boot_text(text)
    assert block.build_id == "new" and block.addresses == {"g_frame": 2, "g_ms": 3} and block.start_ms == 1234


def test_a_torn_newest_block_is_no_block_never_an_older_one() -> None:
    # Changed with W1-14: the old behaviour fell back to the previous complete block, pairing an older build's
    # addresses with a newer binary. A torn tail now means no block at all (lane G's G21 rule).
    whole = boot_text("old", g_frame=0x1)
    assert parse_boot_text(whole).build_id == "old"
    for tail in ("build_id=new\nstart_ms=5\ng_frame_a", "build_id=new\nstart_ms=5\n", "build_id=new", "bui"):
        with pytest.raises(BootError, match="no complete block"):
            parse_boot_text(whole + tail)
    assert parse_boot_text(whole + boot_text("new")).build_id == "new"  # a finished newer block is the answer


def test_only_a_torn_block_is_no_block() -> None:
    for text in ("", "\n\n", "build_id=x\nstart_ms=1\n", "build_id=x"):
        with pytest.raises(BootError, match="no complete block"):
            parse_boot_text(text)


def test_malformed_last_block_does_not_fall_back_to_an_older_one() -> None:
    for bad in ("garbage line\n\n", "build_id=a\nbuild_id=b\n\n", "g_frame_addr=0x1\n\n", "build_id=a\ng_x_addr=zz\n\n",
                "build_id=" + "a" * 70 + "\n\n", "build_id=a b\n\n", "build_id=a\nstart_ms=-1\n\n", "build_id=a\n" + "k=" + "v" * 300 + "\n\n"):  # fmt: skip
        with pytest.raises(BootError):
            parse_boot_text(boot_text("old") + bad)


def test_crlf_and_huge_input_are_bounded() -> None:
    assert parse_boot_text("build_id=x\r\ng_frame_addr=0x10\r\n\r\n").addresses == {"g_frame": 16}
    assert parse_boot_text(("junk line without newline " * 5000) + "\n" + boot_text("tail")).build_id == "tail"


# ---------------------------------------------------------------- resolution
def test_no_boot_block_refuses_everything() -> None:
    assert resolve(MODEL, None, ELF).reason == NO_BOOT
    result = resolve(MODEL, "build_id=x\n", ELF)
    assert not result.ok and result.regions == () and "no complete block" in result.reason


def test_boot_address_is_runtime_truth_and_elf_fills_the_rest() -> None:
    result = resolve(MODEL, boot_text("bid-A", g_frame=0x121000), ELF)
    assert result.ok and result.elf_status == "matches boot.txt" and result.build_id == "bid-A"
    assert result.symbols["g_frame"] == (0x121000, 4, "boot")
    assert result.symbols["g_ms"] == (0x121004, 4, "elf")  # size from the ELF: the manifest omits it
    assert result.symbols["g_build_id"] == (0x100000, 6, "elf")
    assert set(result.regions) == {(0x121000, 4), (0x121004, 4), (0x100000, 6)}
    assert result.mismatches == ()


def test_elf_not_used_when_build_id_differs() -> None:
    result = resolve(MODEL, boot_text("bid-B", g_frame=0x121000), ELF)
    assert result.ok and result.elf_status == ELF_BUILD_MISMATCH
    assert result.symbols == {"g_frame": (0x121000, 4, "boot")}  # only what boot.txt printed, size from the manifest
    assert "g_ms" in result.unresolved and ELF_BUILD_MISMATCH in result.unresolved["g_ms"]
    assert result.regions == ((0x121000, 4),)


def test_no_elf_and_no_build_symbol_give_boot_addresses_only() -> None:
    assert resolve(MODEL, boot_text("bid-A", g_ms=0x121004), None).unresolved["g_frame"].endswith(ELF_NONE)
    no_id = parse_manifest("myapp", MANIFEST.replace('"g_ms", "g_build_id"', '"g_ms"').replace("[symbol.g_build_id]\naddress = \"0x00100000\"", ""))
    result = resolve(no_id, boot_text("bid-A", g_frame=0x121000), ELF)
    assert result.elf_status == ELF_NO_BUILD_SYMBOL and set(result.symbols) == {"g_frame"}


def test_manifest_address_is_a_cross_check_never_the_source() -> None:
    moved = parse_elf(make_elf({"g_frame": (0x130000, 4), "g_ms": (0x130004, 4)}, "bid-A"))
    result = resolve(MODEL, boot_text("bid-A"), moved)
    assert result.symbols["g_frame"][0] == 0x130000  # the ELF's, not the manifest's 0x121000
    assert any("g_frame: manifest says 0x00121000, the ELF 0x00130000" in m for m in result.mismatches)
    # boot.txt vs ELF disagreement (changed with W1-5): reported, and the symbol gets no region
    result = resolve(MODEL, boot_text("bid-A", g_frame=0x140000), ELF)
    assert "g_frame" not in result.symbols and "disagree" in result.unresolved["g_frame"]
    assert any("boot.txt says" in m for m in result.mismatches) and (0x140000, 4) not in result.regions


def test_size_rules_and_size_zero_gives_no_region() -> None:
    small = parse_manifest("myapp", MANIFEST.replace("size = 4", "size = 2"))
    result = resolve(small, boot_text("bid-A"), ELF)
    assert result.symbols["g_frame"][1] == 2 and any("the smaller is used" in m for m in result.mismatches)
    zero = parse_manifest("myapp", MANIFEST.replace("size = 4", "size = 0"))
    result = resolve(zero, boot_text("bid-A", g_frame=0x121000), None)
    assert "g_frame" in result.symbols and (0x121000, 0) not in result.regions and result.regions == ()
    unknown = resolve(MODEL, boot_text("bid-A", g_ms=0x121004), None)
    assert unknown.regions == ()  # g_frame is unresolved and g_ms has no size anywhere
    assert (0x121004, 0) not in unknown.regions


def test_region_past_the_address_space_is_dropped() -> None:
    result = resolve(MODEL, boot_text("bid-A", g_frame=0xFFFFFFFE), ELF)
    assert (0xFFFFFFFE, 4) not in result.regions


def test_ambiguous_elf_symbol_is_unresolved() -> None:
    elf = parse_elf(make_elf({"g_frame": (0x121000, 4)}, "bid-A", extra=(("g_frame", 0x1, 4, 2),)))
    result = resolve(MODEL, boot_text("bid-A"), elf)
    assert "g_frame" in result.unresolved and "more than once" in result.unresolved["g_frame"]


# ---------------------------------------------------------------- K7-4 break: [break_at] names are FUNC symbols in .text
def test_a_declared_break_function_must_be_a_func_in_text_of_the_trusted_elf() -> None:
    import dataclasses

    from threeds_mcp.manifests.elf import ElfSymbol

    model = parse_manifest("myapp", MANIFEST + '[break_at]\nnames = ["mcp_break_target"]\n')
    boot = boot_text("bid-A", g_frame=0x121000)
    assert resolve(model, boot, ELF).mismatches == ("break function mcp_break_target: not a FUNC symbol in .text of the ELF",)  # absent
    func = ElfSymbol("mcp_break_target", 0x100100, 8, "func", ".text", 3)
    good = dataclasses.replace(ELF, symbols={**ELF.symbols, "mcp_break_target": func})
    assert resolve(model, boot, good).mismatches == ()
    for bad in (dataclasses.replace(func, kind="object"), dataclasses.replace(func, section=".data")):  # data, or a function outside .text
        elf = dataclasses.replace(ELF, symbols={**ELF.symbols, "mcp_break_target": bad})
        assert resolve(model, boot, elf).mismatches, bad


def test_an_ambiguous_break_function_is_a_mismatch_line() -> None:  # N2: the ``name in trusted.ambiguous`` branch
    import dataclasses

    from threeds_mcp.manifests.elf import ElfSymbol

    model = parse_manifest("myapp", MANIFEST + '[break_at]\nnames = ["mcp_break_target"]\n')
    func = ElfSymbol("mcp_break_target", 0x100100, 8, "func", ".text", 3)
    elf = dataclasses.replace(ELF, symbols={**ELF.symbols, "mcp_break_target": func}, ambiguous=ELF.ambiguous | {"mcp_break_target"})
    result = resolve(model, boot_text("bid-A", g_frame=0x121000), elf)
    assert result.mismatches == ("break function mcp_break_target: not a FUNC symbol in .text of the ELF",)


def test_n2_process_key_ends_with_no_blank_after_the_cut():
    """K16-FIXN2: the menu name "3DS-MCP kit" cuts to 8 characters with a trailing blank; it must equal the listed name."""
    from threeds_mcp.manifests.boot import process_key

    assert process_key("3DS-MCP kit") == process_key("3DS-MCP") == process_key("3DS-MCP\0") == "3ds-mcp"
