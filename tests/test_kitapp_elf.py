"""K10-2b: the kit app's built ELF and ``.cia`` (both git-ignored, built on the PC worker and copied to ``kitapp/``).

The tests on the built files SKIP with a visible reason while ``kitapp/*.elf`` or ``kitapp/*.cia`` is absent (a plain checkout has no
build), and FAIL when ``MCP_REQUIRE_KIT_BUILD=1`` (the pre-sitting check, the K10-0 hash review and the release gate set it): the
kit app's rules are a claim about the binary, so no binary means nothing is proven. The planted-ELF tests always run. With the
files they check, on the real ELF:

* the C10 scan (``install/scan.py``, R10.2a) finds only am:u and libctru's ptm:sysm string: no other service name of its list, no
  secure-value header word or symbol, no refused svc, no NAND archive id; and a raw search of the whole file for every refused name, ``cfg:i`` included (the scan does not
  list it) and ``am:sys`` (the scan lists it);
* every svc number the ELF's code uses is in ``kitapp/app.rsf`` and the other way round (the RSF lists what the ELF uses, no more);
* the ``.cia``'s exheader asks for nothing ``kitapp/RSF-ALLOWED.txt`` does not name (2a's check, on the real exheader).

Planted ELFs prove each check can fail (R13), so a scan that passes everything cannot stay green."""

from __future__ import annotations

import os
import struct
import sys
from pathlib import Path

import pytest

from tests.elf_synth import STT_NOTYPE, Sym, base_sections, data_sec, make_elf, rodata, text
from tests.fakes.elfgen import ARM_SVC_BACKDOOR, THUMB_SVC_BACKDOOR, elf
from tests.test_kitapp_rsf import ALLOWED, RSF, exheader_problems, parse_allowed, parse_rsf
from threeds_mcp.install import scan
from threeds_mcp.install.cia import parse_cia
from threeds_mcp.manifests.elf import SHF_EXECINSTR, SHT_PROGBITS, _read_header, _read_sections  # noqa: PLC2701

ROOT = Path(__file__).resolve().parent.parent
KITAPP = ROOT / "kitapp"
# The scan's hits a kit ELF may carry: am:u (planned, two commands, KIT-PLAN IP-e 4) and ptm:sysm (a string of libctru's own resume hook,
# apt.c -> os.c __ctru_speedup_config; the RSF lists no ptm service, so the call fails closed). Any other name is a failure.
KIT_SERVICE_HITS = {"am:u", "ptm:sysm"}
RAW_REFUSED = (b"cfg:s", b"cfg:i", b"cfg:nor", b"am:net", b"am:sys", b"fs:LDR", b"ps:ps", b"pxi:")


def built(pattern: str) -> list[Path]:
    """The built files of a pattern; none skips with a reason, or fails when MCP_REQUIRE_KIT_BUILD=1 (ruling 4)."""
    found = sorted(KITAPP.glob(pattern))
    if not found:
        reason = f"kit ELF/.cia not built (no kitapp/{pattern}); run make -C kitapp on the PC"
        if os.environ.get("MCP_REQUIRE_KIT_BUILD") == "1":
            pytest.fail(reason)
        pytest.skip(reason)
    return found


def raw_hits(image: bytes) -> list[str]:
    """Refused names found anywhere in the file, as whole NUL-delimited strings or as a prefix of one."""
    return [name.decode() for name in RAW_REFUSED if name in image]


def svc_numbers(image: bytes) -> set[int]:
    """The svc numbers of the ARM ``svc #n`` words (any condition but 1111, n below 0x100) in the executable sections."""
    shoff, shnum, shstrndx = _read_header(image)
    _raw, sections = _read_sections(image, shoff, shnum, shstrndx)
    found: set[int] = set()
    for sec in sections:
        if sec.kind != SHT_PROGBITS or not sec.flags & SHF_EXECINSTR:
            continue
        body = image[sec.offset : sec.offset + sec.size]
        for at in range(0, len(body) - 3, 4):
            (word,) = struct.unpack_from("<I", body, at)
            if word & 0x0FFFFF00 == 0x0F000000 and word >> 28 != 0xF:
                found.add(word & 0xFF)
    return found


def rsf_svc_ids() -> set[int]:
    return set(parse_rsf(RSF.read_text(encoding="utf-8"))["svcs"].values())  # type: ignore[union-attr]


def svc_problems(image: bytes, listed: set[int]) -> list[str]:
    used = svc_numbers(image)
    return [f"used, not in the RSF: {n}" for n in sorted(used - listed)] + [f"in the RSF, not used: {n}" for n in sorted(listed - used)]


# ------------------------------------------------------------------------------------------------------ the built files
def test_the_kit_elf_is_built() -> None:
    assert built("*.elf")


def test_the_kit_cia_is_built() -> None:
    assert built("*.cia")


def test_the_kit_elf_has_a_clean_c10_scan() -> None:
    images = [p.read_bytes() for p in built("*.elf")]
    assert images, "no kit ELF"
    for image in images:
        hits = scan.scan_kit_elf(image)
        assert scan.refusal(hits) != "c10_secure_value"  # no secure-value header word, symbol or archive id: no yes path closes
        assert {h.name for h in hits} <= KIT_SERVICE_HITS, hits  # the planned am:u string, libctru's resume hook string, nothing else
        assert {h.name for h in hits if h.kind == "service"} >= {"am:u"}
        assert "ptm:sysm" not in parse_rsf(RSF.read_text(encoding="utf-8"))["lists"]["ServiceAccessControl"]  # type: ignore[index]  # the string is libctru's, never a service of ours
        assert raw_hits(image) == []


def test_the_kit_elf_uses_exactly_the_svcs_of_the_rsf() -> None:
    images = [p.read_bytes() for p in built("*.elf")]
    assert images, "no kit ELF"
    for image in images:
        assert svc_problems(image, rsf_svc_ids()) == []


def test_the_kit_cia_exheader_matches_the_allowed_list() -> None:
    allowed, problems = parse_allowed(ALLOWED.read_text(encoding="utf-8"))
    assert problems == []
    cias = built("*.cia")
    assert cias, "no kit cia"
    for cia in cias:
        info = parse_cia(cia.read_bytes())
        assert exheader_problems(list(info.services), list(info.fs_access), allowed) == [], cia.name
        rsf_services = set(parse_rsf(RSF.read_text(encoding="utf-8"))["lists"]["ServiceAccessControl"])  # type: ignore[index]
        assert set(info.services) == rsf_services, cia.name


# --------------------------------------------------------------------------------------------- the checks can fail (R13)
def test_the_scan_fails_a_planted_service_name_secure_word_and_svc() -> None:
    assert scan.scan_kit_elf(elf()) == []
    assert [h.name for h in scan.scan_kit_elf(elf(services=("am:net",)))] == ["am:net"]
    assert [h.name for h in scan.scan_kit_elf(elf(services=("cfg:s",)))] == ["cfg:s"]
    assert scan.refusal(scan.scan_kit_elf(elf(words=(0x08650140,)))) == "c10_secure_value"
    assert any(h.kind == "svc" for h in scan.scan_kit_elf(elf(code=ARM_SVC_BACKDOOR)))


def test_the_raw_search_fails_the_names_the_scan_does_not_list() -> None:
    assert raw_hits(elf()) == []
    for name in ("cfg:i", "am:sys", "cfg:s", "am:net", "pxi:dev", "ps:ps", "fs:LDR", "cfg:nor"):
        assert raw_hits(elf(services=(name,))), name


def test_the_kit_elf_is_arm_only_by_its_mapping_symbols() -> None:
    """The fact the scan's Thumb filter rests on: the kit ELF has ``$a`` mapping symbols and no ``$t``."""
    for path in built("*.elf"):
        image = path.read_bytes()
        shoff, shnum, _shstrndx = _read_header(image)
        kinds = [kind for marks in scan._mapping_symbols(image, shoff, shnum).values() for _addr, kind in marks]  # noqa: SLF001
        assert "a" in kinds, "no $a mapping symbol: the Thumb filter has nothing to rest on"
        assert "t" not in kinds, "a $t range exists: the kit ELF is no longer ARM-only"


def _thumb_svc_elf(marks: list[tuple[str, int]], *, build_id: bool = False) -> bytes:
    """An ELF whose ``.text`` holds a Thumb ``svc`` word at offset 4 (0x100004), with the given mapping symbols (name, address) or none."""
    code = b"\x00" * 4 + THUMB_SVC_BACKDOOR
    syms = [Sym(name, ".text", addr, 0, STT_NOTYPE) for name, addr in marks]
    if build_id:  # a ``g_build_id`` string in .rodata, so ``vet`` can match the record's build id
        return make_elf([text(code), rodata(b"k10fix8-build\0\0\0", 0x200000), data_sec()], [Sym("g_build_id", ".rodata", 0x200000, 14), *syms])
    return make_elf([text(code), *base_sections()[1:]], syms)


def _svc_hits(image: bytes) -> list[str]:
    return [h.name for h in scan.scan_kit_elf(image) if h.kind == "svc"]


def test_a_thumb_pattern_in_a_t_range_or_with_no_symbol_still_hits_and_in_a_or_d_does_not() -> None:
    assert _svc_hits(_thumb_svc_elf([("$t", 0x100000)])) == ["svcBackdoor"]  # a $t range: Thumb code, a hit
    assert _svc_hits(_thumb_svc_elf([("$a", 0x100000), ("$t", 0x100004)])) == ["svcBackdoor"]  # a $t range that starts at the match
    assert _svc_hits(_thumb_svc_elf([])) == ["svcBackdoor"]  # a symbol table with no mapping symbol covering it: as today
    assert _svc_hits(_thumb_svc_elf([("$a", 0x100000)])) == []  # inside an $a range: ARM code, not Thumb
    assert _svc_hits(_thumb_svc_elf([("$t", 0x100000), ("$d", 0x100002)])) == []  # inside a $d range: data
    assert _svc_hits(_thumb_svc_elf([("$a.3", 0x100000)])) == []  # a suffixed mapping symbol counts too
    assert _svc_hits(_thumb_svc_elf([("$x", 0x100000)])) == ["svcBackdoor"]  # not a mapping symbol


def test_the_thumb_filter_is_the_kit_path_only_and_vet_keeps_every_thumb_svc(tmp_path) -> None:
    """K10-FIX8: a Thumb svc inside a ``$d`` or ``$a`` range is flagged by ``scan_elf`` and ``vet`` (agent-built homebrew), skipped only by ``scan_kit_elf``."""
    from tests.test_c10_scan import git_ok, make_repo  # noqa: PLC0415

    for mark in ("$d", "$a"):
        image = _thumb_svc_elf([(mark, 0x100000)], build_id=True)
        assert [h.name for h in scan.scan_elf(image) if h.kind == "svc"] == ["svcBackdoor"], mark
        assert _svc_hits(image) == [], mark  # the kit path alone applies the filter
        repo = tmp_path / mark[1]
        repo.mkdir()
        binary = make_repo(repo, image=image, build_id=scan.elf_build_id(image))
        vetted = scan.vet(binary, repo, git=git_ok)
        assert [h.name for h in vetted.hits if h.kind == "svc"] == ["svcBackdoor"], mark


def test_an_elf_with_no_symbol_table_keeps_the_thumb_hit_and_the_arm_pattern_is_untouched() -> None:
    bare = make_elf([text(b"\x00" * 4 + THUMB_SVC_BACKDOOR), *base_sections()[1:]], strip_symbols=True)
    assert _svc_hits(bare) == ["svcBackdoor"]
    arm = make_elf([text(ARM_SVC_BACKDOOR), *base_sections()[1:]], [Sym("$d", ".text", 0x100000, 0, STT_NOTYPE)])
    assert _svc_hits(arm) == ["svcBackdoor"]  # the ARM word is a hit even inside a $d range


def test_the_svc_check_fails_a_missing_and_an_extra_number() -> None:
    code = struct.pack("<II", 0xEF000001, 0xEF00002A)  # svc 1 and svc 0x2A
    image = elf(code=code)
    assert svc_numbers(image) == {1, 0x2A}
    assert svc_problems(image, {1, 0x2A}) == []
    assert svc_problems(image, {1}) == ["used, not in the RSF: 42"]
    assert svc_problems(image, {1, 0x2A, 0x65}) == ["in the RSF, not used: 101"]


def test_a_missing_build_skips_visibly_and_the_flag_makes_it_a_failure(monkeypatch, tmp_path) -> None:
    """K10-FIX ruling 4: no artefact is a skip with a reason; MCP_REQUIRE_KIT_BUILD=1 turns it into a failure."""
    monkeypatch.setattr(sys.modules[__name__], "KITAPP", tmp_path)
    monkeypatch.delenv("MCP_REQUIRE_KIT_BUILD", raising=False)
    with pytest.raises(pytest.skip.Exception, match="not built"):
        built("*.elf")
    monkeypatch.setenv("MCP_REQUIRE_KIT_BUILD", "1")
    with pytest.raises(pytest.fail.Exception, match="not built"):
        built("*.cia")
