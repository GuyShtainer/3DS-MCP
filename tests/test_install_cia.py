"""Lane A: the CIA inspector on synthetic CIAs built in memory (no .cia is ever committed)."""

from __future__ import annotations

import hashlib
import os
import struct
from pathlib import Path

import pytest

from threeds_mcp.install.cia import CiaError, inspect_cia, parse_cia

TEST_TITLE = 0x000400000F3DE700


def build_ncch(title_id: int = TEST_TITLE, *, nocrypto: bool = True, save_size: int = 0, compress: bool = True,
               code: bytes = b"CODE" * 64, text=(0x100000, 1, 0x100), ro=(0x101000, 1, 0x80), data=(0x102000, 1, 0x40),
               with_code: bool = True, services: tuple[str, ...] = (), name: bytes = b"TESTAPP\0", flag1: int = 0,
               kflags: int | None = None) -> bytes:  # fmt: skip
    exh = bytearray(0x400)
    exh[0:8] = name
    exh[0x20C] = flag1
    if kflags is not None:  # the kernel-flags descriptor goes in slot 0 of the 28 at 0x370
        exh[0x370:0x374] = struct.pack("<I", kflags)
    for index, name in enumerate(services):  # the ARM11 service access list (R10.2): 8 bytes each from 0x250
        exh[0x250 + 8 * index : 0x250 + 8 * index + 8] = name.encode().ljust(8, b"\0")
    exh[0x0D] = 1 if compress else 0
    for at, seg in ((0x10, text), (0x20, ro), (0x30, data)):
        exh[at : at + 12] = struct.pack("<III", *seg)
    exh[0x1C0:0x1C8] = struct.pack("<Q", save_size)
    exefs = bytearray(0x200)
    if with_code:
        exefs[0:16] = b".code\0\0\0" + struct.pack("<II", 0, len(code))
        exefs += code + b"\0" * (-len(code) % 0x200)
    hdr = bytearray(0x200)
    hdr[0x100:0x104] = b"NCCH"
    hdr[0x118:0x120] = struct.pack("<Q", title_id)
    hdr[0x180:0x184] = struct.pack("<I", 0x400)
    hdr[0x18F] = 0x04 if nocrypto else 0
    exefs_at = 0x600
    hdr[0x1A0:0x1A8] = struct.pack("<II", exefs_at // 0x200, len(exefs) // 0x200)
    return bytes(hdr) + bytes(exh) + b"\0" * (0x600 - 0x200 - 0x400) + bytes(exefs)


def build_cia(title_id: int = TEST_TITLE, *, encrypted: bool = False, sig_type: int = 0x010004, **ncch_args) -> bytes:
    ncch = build_ncch(title_id, **ncch_args)
    sig = {0x010004: 0x100 + 0x3C, 0x010000: 0x200 + 0x3C, 0x010002: 0x3C + 0x40}[sig_type]
    tmd = bytearray(4 + sig + 0xC4 + 0x900 + 0x30)
    struct.pack_into(">I", tmd, 0, sig_type)
    head = 4 + sig
    struct.pack_into(">Q", tmd, head + 0x4C, title_id)
    struct.pack_into(">H", tmd, head + 0x9E, 1)
    chunk = head + 0xC4 + 0x900
    struct.pack_into(">IHHQ", tmd, chunk, 0, 0, 1 if encrypted else 0, len(ncch))
    cert, ticket = b"\1" * 0x100, b"\2" * 0x80
    align = lambda n: n + (-n % 0x40)  # noqa: E731
    out = bytearray(0x2020)
    struct.pack_into("<IHHIIII", out, 0, 0x2020, 0, 0, len(cert), len(ticket), len(tmd), 0)
    struct.pack_into("<Q", out, 0x18, len(ncch))
    out += b"\0" * (align(len(out)) - len(out))
    out += cert + b"\0" * (align(len(cert)) - len(cert))
    out += ticket + b"\0" * (align(len(ticket)) - len(ticket))
    out += bytes(tmd) + b"\0" * (align(len(tmd)) - len(tmd))
    out += ncch
    return bytes(out)


def test_parses_title_id_and_hashes() -> None:
    raw = build_cia()
    info = parse_cia(raw)
    assert info.title_id == TEST_TITLE
    assert info.sha1 == hashlib.sha1(raw).hexdigest()
    assert info.size == len(raw)


def test_code_set_info_and_code_bytes() -> None:
    info = parse_cia(build_cia(code=b"ABCD" * 10))
    assert (info.text.address, info.text.pages, info.text.size) == (0x100000, 1, 0x100)
    assert (info.ro.address, info.ro.pages, info.ro.size) == (0x101000, 1, 0x80)
    assert (info.data.address, info.data.pages, info.data.size) == (0x102000, 1, 0x40)
    assert info.code == b"ABCD" * 10
    assert info.code_sha1 == hashlib.sha1(b"ABCD" * 10).hexdigest()


def test_compress_bit_reported() -> None:
    assert parse_cia(build_cia(compress=True)).code_compressed is True
    assert parse_cia(build_cia(compress=False)).code_compressed is False


def test_save_size_read() -> None:
    assert parse_cia(build_cia(save_size=0x20000)).save_size == 0x20000
    assert parse_cia(build_cia()).save_size == 0


@pytest.mark.parametrize("sig", [0x010000, 0x010002, 0x010004])
def test_signature_types(sig: int) -> None:
    assert parse_cia(build_cia(sig_type=sig)).title_id == TEST_TITLE


def test_flags_unencrypted() -> None:
    info = parse_cia(build_cia())
    assert info.nocrypto is True and info.content0_encrypted is False


def test_encrypted_content_refused() -> None:
    with pytest.raises(CiaError) as exc:
        parse_cia(build_cia(encrypted=True))
    assert exc.value.reason == "CIA_ENCRYPTED"


def test_not_nocrypto_refused() -> None:
    with pytest.raises(CiaError) as exc:
        parse_cia(build_cia(nocrypto=False))
    assert exc.value.reason == "CIA_ENCRYPTED"


def test_title_high_must_be_application() -> None:
    with pytest.raises(CiaError) as exc:
        parse_cia(build_cia(0x0004001000021000))
    assert exc.value.reason == "CIA_INVALID"
    with pytest.raises(CiaError):
        parse_cia(build_cia(0x0004000E0F3DE700))  # update title high


def test_truncated_file_refused() -> None:
    raw = build_cia()
    for cut in (10, 0x2020, len(raw) - 10):
        with pytest.raises(CiaError) as exc:
            parse_cia(raw[:cut])
        assert exc.value.reason == "CIA_INVALID"


def test_bad_header_size_refused() -> None:
    raw = bytearray(build_cia())
    raw[0] = 0x21
    with pytest.raises(CiaError):
        parse_cia(bytes(raw))


def test_missing_code_refused() -> None:
    with pytest.raises(CiaError, match="no .code"):
        parse_cia(build_cia(with_code=False))


def test_ncch_title_must_match_tmd() -> None:
    raw = bytearray(build_cia())
    at = raw.find(b"NCCH") - 0x100 + 0x118
    raw[at : at + 8] = struct.pack("<Q", TEST_TITLE + 1)
    with pytest.raises(CiaError, match="program ID"):
        parse_cia(bytes(raw))


def test_unknown_tmd_signature_refused() -> None:
    raw = bytearray(build_cia())
    at = 0x2040 + 0x100 + 0x80  # cert 0x100, ticket 0x80 (all 0x40 aligned)
    raw[at : at + 4] = b"\0\0\0\x07"
    with pytest.raises(CiaError, match="signature"):
        parse_cia(bytes(raw))


def test_inspect_cia_reads_file(tmp_path: Path) -> None:
    path = tmp_path / "x.cia"
    path.write_bytes(build_cia())
    assert inspect_cia(path).title_id == TEST_TITLE


def test_symlink_refused(tmp_path: Path) -> None:
    real = tmp_path / "real.cia"
    real.write_bytes(build_cia())
    link = tmp_path / "link.cia"
    os.symlink(real, link)
    with pytest.raises(CiaError) as exc:
        inspect_cia(link)
    assert exc.value.reason == "CIA_INVALID"


def test_directory_and_missing_refused(tmp_path: Path) -> None:
    with pytest.raises(CiaError):
        inspect_cia(tmp_path)
    with pytest.raises(CiaError):
        inspect_cia(tmp_path / "none.cia")


def test_oversize_refused(tmp_path: Path) -> None:
    path = tmp_path / "big.cia"
    path.write_bytes(b"\0" * 5000)
    with pytest.raises(CiaError, match="larger"):
        inspect_cia(path, max_bytes=4096)


@pytest.mark.skipif(not Path(__file__).parents[1].joinpath("testapp/0MCPTEST.cia").exists(), reason="no local build")
def test_local_testapp_cia_is_unencrypted_nocrypto() -> None:  # A18, opt-in
    info = inspect_cia(Path(__file__).parents[1] / "testapp/0MCPTEST.cia")
    assert info.title_id == TEST_TITLE and info.save_size == 0 and info.nocrypto


# ---- the tool -------------------------------------------------------------------------------------------------

from threeds_mcp.install.tools import build_install_tools  # noqa: E402
from threeds_mcp.server.results import ResultClass  # noqa: E402


def _tool(known: dict[str, int] | None = None):  # type: ignore[no-untyped-def]
    specs = build_install_tools((known or {"testapp": TEST_TITLE}).get)
    return specs[0]


@pytest.mark.anyio
async def test_tool_ok_reports_facts(tmp_path: Path) -> None:
    path = tmp_path / "t.cia"
    path.write_bytes(build_cia(save_size=0))
    spec = _tool()
    result = await spec.fn(str(path))
    assert result.cls is ResultClass.OK
    assert result.data["title_id"] == f"{TEST_TITLE:016X}" and result.data["save_size"] == 0
    assert result.data["text_segment"]["address"] == "0x00100000"


@pytest.mark.anyio
async def test_tool_app_match_and_mismatch(tmp_path: Path) -> None:
    path = tmp_path / "t.cia"
    path.write_bytes(build_cia())
    assert (await _tool().fn(str(path), "testapp")).cls is ResultClass.OK
    assert (await _tool({"testapp": TEST_TITLE + 1}).fn(str(path), "testapp")).cls is ResultClass.REFUSED
    assert (await _tool({}).fn(str(path), "nope")).cls is ResultClass.REFUSED


@pytest.mark.anyio
async def test_tool_refuses_bad_files(tmp_path: Path) -> None:
    enc = tmp_path / "e.cia"
    enc.write_bytes(build_cia(encrypted=True))
    result = await _tool().fn(str(enc))
    assert result.cls is ResultClass.REFUSED and "decrypt" in result.text
    assert (await _tool().fn(str(tmp_path / "missing.cia"))).cls is ResultClass.REFUSED


def test_tool_spec_is_local_with_five_second_budget() -> None:
    spec = _tool()
    assert spec.name == "n3ds_cia_inspect" and spec.kind.value == "local"
    assert spec.budget.deadline_s == 5.0 and spec.is_read_only


def test_a4_zero_size_tmd_is_ciaerror() -> None:
    raw = bytearray(build_cia())
    raw[0x10:0x14] = b"\0\0\0\0"  # TMD size 0
    with pytest.raises(CiaError):
        parse_cia(bytes(raw))


def test_a4_every_prefix_raises_only_ciaerror() -> None:
    raw = build_cia()
    for cut in list(range(0, 0x2300, 7)) + list(range(0x2300, len(raw), 61)):
        with pytest.raises(CiaError):
            parse_cia(raw[:cut])


def test_a4_garbage_headers_raise_only_ciaerror() -> None:
    import random

    rng = random.Random(1234)
    raw = build_cia()
    for _ in range(600):
        data = bytearray(raw)
        for _ in range(rng.randint(1, 6)):
            lo = rng.choice([0, 0x2040, 0x2040 + 0x180, 0x2040 + 0x180 + 0x500])
            data[min(len(data) - 1, lo + rng.randint(0, 0x700))] = rng.randint(0, 255)
        try:
            parse_cia(bytes(data))
        except CiaError:
            pass
    for size in (0, 1, 0x20, 0x2020, 0x2060):
        try:
            parse_cia(bytes(rng.randrange(256) for _ in range(size)))
        except CiaError:
            pass


def test_a5_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    fifo = tmp_path / "f.cia"
    os.mkfifo(fifo)
    with pytest.raises(CiaError):
        inspect_cia(fifo)


# ---- B1 init (lane I1): the exheader facts init reads -----------------------------------------------------------------------
KFLAGS = 0x1FE << 23  # a kernel-flags descriptor: its top 9 bits are 0b111111110; bit 13 is CanAccessCore2


def test_i1_name_raw_is_the_eight_stored_bytes() -> None:
    assert parse_cia(build_cia()).name_raw == b"TESTAPP\0"
    assert parse_cia(build_cia(name=b"3DS-MCP ")).name_raw == b"3DS-MCP "


def test_i1_a_non_ascii_name_byte_still_parses() -> None:  # M-1: cia.py never refuses on the name; init decodes and refuses
    info = parse_cia(build_cia(name=b"AB\xc3\xa9\0\0\0\0"))
    assert info.name_raw == b"AB\xc3\xa9\0\0\0\0"


@pytest.mark.parametrize(("flag1", "cpu_804", "l2"), [(0x00, False, False), (0x01, False, True), (0x02, True, False), (0x03, True, True)])
def test_i1_flag1_bits(flag1: int, cpu_804: bool, l2: bool) -> None:
    info = parse_cia(build_cia(flag1=flag1))
    assert (info.cpu_804, info.l2) == (cpu_804, l2)


def test_i1_core2_bit_of_the_kernel_flags_descriptor() -> None:
    assert parse_cia(build_cia(kflags=KFLAGS | 1 << 13)).core2 is True
    assert parse_cia(build_cia(kflags=KFLAGS)).core2 is False
    assert parse_cia(build_cia(kflags=KFLAGS | 1 << 12)).core2 is False  # a neighbouring bit is not core 2


def test_i1_core2_unknown_without_exactly_one_kernel_flags_descriptor() -> None:
    from threeds_mcp.install.cia import _core2

    assert parse_cia(build_cia()).core2 is None  # no such descriptor
    exh = bytearray(0x400)
    exh[0x370:0x374] = struct.pack("<I", KFLAGS | 1 << 13)
    exh[0x374:0x378] = struct.pack("<I", KFLAGS)
    assert _core2(bytes(exh)) is None  # two of them
    exh[0x374:0x378] = struct.pack("<I", 0x1FF << 23)  # a different prefix is not a kernel-flags descriptor
    assert _core2(bytes(exh)) is True
