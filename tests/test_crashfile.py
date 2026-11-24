"""KIT-PLAN K2: ``parse_luma_crash`` and ``n3ds_crash_get decode``.

Fails on today's main: ``files/crashfile.py`` does not exist and ``n3ds_crash_get`` has no ``decode`` argument. The files are
written by ``tests/fakes/crashfiles.py`` from Luma's writer, independently of the parser."""

from __future__ import annotations

import json
import struct
from types import SimpleNamespace

import pytest

from tests.fakes.crashfiles import luma_crash
from tests.fakes.elfgen import TEXT_ADDR, Func, build_elf
from tests.fakes.errflink import Rig
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.files.crashfile import CrashUndecodable, parse_luma_crash

pytestmark = pytest.mark.anyio
TITLE = 0x0004000000FF3500
FN = TEXT_ADDR + 0x10


# ---- the parser -----------------------------------------------------------------------------------------------------
def test_arm11_data_abort_fields():
    code = struct.pack("<I", 0xE5900000)
    stack = struct.pack("<4I", FN + 4, 0, 0, 0)
    data = luma_crash(processor=11, etype=3, regs={15: FN, 14: FN + 8, 13: 0x0FFFF000, 16: 0x10, 17: 0x805, 19: 4, 20: 0}, code=code, stack=stack)
    report = parse_luma_crash(data)
    assert (report.processor, report.exception, report.process, report.title_id) == (11, "data abort", "kittest", f"{TITLE:016X}")
    assert report.registers["pc"] == FN and report.far == 4 and report.write_access is True
    assert report.fault_status == "Translation - Section" and report.stack == stack and report.stack_base == 0x0FFFF000


def test_arm9_dump_has_no_process_and_keeps_the_memory_size():
    data = luma_crash(processor=9, etype=1, regs={15: 0x08001000}, extra=b"\xaa" * 64)
    report = parse_luma_crash(data)
    assert (report.processor, report.exception, report.process, report.title_id) == (9, "undefined instruction", None, None)
    assert report.extra_size == 64 and report.registers["pc"] == 0x08001000


def test_kernel_panic_and_svcbreak_markers():
    panic = parse_luma_crash(luma_crash(etype=2, code=struct.pack("<I", 0xE12FFF7E)))
    assert panic.exception == "prefetch abort (kernel panic)"
    brk = parse_luma_crash(luma_crash(etype=2, code=struct.pack("<I", 0xEF00003C)))
    assert brk.exception == "prefetch abort (svcBreak)"


def _flip(data: bytes, offset: int, value: int, size: int = 4) -> bytes:
    return data[:offset] + value.to_bytes(size, "little") + data[offset + size :]


GOOD = luma_crash(regs={15: FN})


@pytest.mark.parametrize("bad", [
    GOOD[:20], GOOD[:-3], GOOD + b"\x00", _flip(GOOD, 0, 0), _flip(GOOD, 12, 7, 2),  # short, truncated, long, magic, processor
    _flip(GOOD, 16, 9), _flip(GOOD, 24, 90), b"",  # type, register size
])
def test_any_mismatch_is_crash_undecodable(bad):
    with pytest.raises(CrashUndecodable):
        parse_luma_crash(bad)


# ---- n3ds_crash_get decode ----------------------------------------------------------------------------------------------
def crash_rig(monkeypatch, tmp_path, elf: bytes | None, build_id: str | None = "kit-build-1", manifests: bool = True):
    run = tmp_path / "state" / "run1"
    run.mkdir(parents=True)
    symbols = SimpleNamespace(name="kit", build_id_symbol="g_build_id", expected_build_id=build_id, read_elf=lambda: elf)
    lookups: list[str] = []

    def crash_symbols(title_id: str):
        lookups.append(title_id)
        return symbols if manifests and elf is not None else None

    rig = Rig(monkeypatch, tmp_path, crash_symbols=crash_symbols, run_folder=run)
    rig.lookups = lookups
    return rig


ELF = build_elf(text=b"\x00" * 64, funcs=[Func("kit_crash_here", FN, 0x20)], lines=[(FN, 42)], line_file="kitmain.c")
DUMP = luma_crash(regs={15: FN + 4, 14: FN + 4, 13: 0x0FFFF000, 19: 4, 17: 0x805}, stack=struct.pack("<4I", 0x1234, FN + 8, 0, FN + 8))
NAME = "crash_dump_00000001.dmp"


async def test_decode_names_the_function_and_line(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, ELF)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = DUMP
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert text.startswith("OK: ARM11 data abort in kittest at pc 0x") and "kit_crash_here+0x4 (kitmain.c:42)" in text
    assert "kit_crash_here+0x8" in text and rig.lookups == [f"{TITLE:016X}"]
    saved = json.loads((rig.run_folder / "files" / f"crash-arm11-{NAME}.json").read_text())
    assert saved["candidate_frames"][0]["function"] == "kit_crash_here" and (rig.run_folder / "files" / f"crash-arm11-{NAME}").read_bytes() == DUMP


async def test_decode_without_a_manifest_gives_raw_registers(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, None)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = DUMP
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert text.startswith("OK:") and "no symbols: no accepted manifest for this title" in text and '"r0": "0x00000000"' in text


async def test_decode_of_a_truncated_file_is_failed_with_the_raw_file_kept(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, ELF)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = DUMP[:-5]
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert text.startswith("FAILED crash_undecodable") and "The raw file is at" in text
    assert (rig.run_folder / "files" / f"crash-arm11-{NAME}").read_bytes() == DUMP[:-5]


async def test_decode_off_still_returns_the_raw_preview(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, ELF)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = DUMP[:-5]  # not decodable, and nobody asked
    text = await rig.text("n3ds_crash_get", name=NAME)
    assert text.startswith("OK: read ") and "crash_undecodable" not in text


async def test_decode_with_the_wrong_build_id_is_ok_with_the_registers_and_the_reason(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, ELF, build_id="another-build")
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = DUMP
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert text.startswith("OK:") and "no symbols: elf_mismatch:" in text and "another-build" in text
    assert '"r0": "0x00000000"' in text and '"symbols": "elf_mismatch:' in text


async def test_decode_with_an_unknown_build_id_says_so_and_keeps_the_registers(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, ELF, build_id=None)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = DUMP
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert text.startswith("OK:") and "build id is not known yet" in text


async def test_decode_reply_holds_no_long_hex_run(monkeypatch, tmp_path):
    import re

    rig = crash_rig(monkeypatch, tmp_path, ELF)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = DUMP
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert not re.search(r"[0-9a-fA-F]{33,}", text)


# ---- review nits (N3, N8) -----------------------------------------------------------------------------------------------
async def test_an_arm11_dump_without_process_data_does_not_say_arm9(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, ELF)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = luma_crash(process=None, regs={15: FN + 4})
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert text.startswith("OK:") and "the dump names no process" in text and "ARM9" not in text


def test_data_abort_in_abort_or_undefined_mode_is_flagged_incomplete():
    for mode in (7, 11):
        assert parse_luma_crash(luma_crash(etype=3, regs={15: FN, 16: 0x10 | mode})).incomplete_dump is True
    assert parse_luma_crash(luma_crash(etype=3, regs={15: FN, 16: 0x10})).incomplete_dump is False  # user mode
    assert parse_luma_crash(luma_crash(etype=2, regs={15: FN, 16: 0x17})).incomplete_dump is False  # not a data abort


async def test_incomplete_dump_is_said_in_the_reply(monkeypatch, tmp_path):
    rig = crash_rig(monkeypatch, tmp_path, ELF)
    rig.world.files[f"/luma/dumps/arm11/{NAME}"] = luma_crash(etype=3, regs={15: FN + 4, 16: 0x17})
    text = await rig.text("n3ds_crash_get", name=NAME, decode=True)
    assert "incorrect dump" in text and '"incomplete_dump": true' in text


def test_the_crash_undecodable_fix_line_does_not_claim_a_save_without_a_run():
    from threeds_mcp.server.fixlines import FIX_LINES
    from threeds_mcp.server.results import Reason

    entry = FIX_LINES[Reason.CRASH_UNDECODABLE]
    assert "when a run is open" in str(entry) and "was saved" not in str(entry)
