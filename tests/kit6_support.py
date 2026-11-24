"""Helpers of the K6 tests: a caught app on the fake stub, an ELF with a clean build record, and the nine debugger tools."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from tests.fakes.elfgen import BSS_ADDR, RODATA_ADDR, Func, Obj, build_elf
from tests.test_catch_tools import _caught, tools as gdb_tools_of
from threeds_mcp.gdb.breaks import WatchBook, build_break_tools
from threeds_mcp.gdb.debugview import DebugSource
from threeds_mcp.gdb.inspect import build_inspect_tools
from threeds_mcp.manifests.registry import CrashSymbols

BUILD_ID = "kit-build-1"
MAIN, WORK = 0x100000, 0x100040
G_COUNTER, G_BIG, G_SPLIT, G_BSS, G_RO = 0x200010, 0x200020, 0x200032, BSS_ADDR, RODATA_ADDR + 8


#: ``main`` is 16 ARM ``mov r0, #1`` (plain instructions), ``work`` is 32 Thumb ``movs r0, #1``; the fake serves these bytes over ``m``
KIT_TEXT = bytes.fromhex("0100a0e3") * 16 + bytes.fromhex("0120") * 32


def kit_elf(build_id: str = BUILD_ID, text: bytes = KIT_TEXT) -> bytes:
    """An ELF: ``main`` and ``work`` (Thumb) in .text; globals in .data and .bss; a .rodata object."""
    return build_elf(
        text=text,
        funcs=[Func("main", MAIN, 0x40), Func("work", WORK, 0x40, thumb=True)],
        objects=[Obj("g_counter", G_COUNTER, 4), Obj("g_big", G_BIG, 16), Obj("g_split", G_SPLIT, 4), Obj("g_bss", G_BSS, 4, ".bss"),
                 Obj("g_ro", G_RO, 4, ".rodata")],
        build_id=build_id, bss_size=16, rodata=b"\x00" * 16,
    )  # fmt: skip


def fake_git(*_args: Any, **_kw: Any) -> subprocess.CompletedProcess[bytes]:
    return subprocess.CompletedProcess([], 0, stdout=b"* main\n")


def make_source(root: Path, *, record: bool = True, dirty: bool = False, record_build_id: str = BUILD_ID, running_build_id: str = BUILD_ID,
                elf_sha: str | None = "", text: bytes = KIT_TEXT) -> DebugSource:
    """A ``DebugSource`` whose manifest has a repo folder under ``root`` with (or without) a build record."""
    repo = root / "proj"
    repo.mkdir(exist_ok=True)
    elf = kit_elf(text=text)
    (repo / "app.elf").write_bytes(elf)
    if record:
        doc = {"commit": "abc1234def", "dirty": dirty, "build_id": record_build_id, "sha256": "0" * 64, "elf": "app.elf"}
        if elf_sha is not None:  # "" (the default): the real hash; None: a record without the field; else a wrong value
            doc["elf_sha256"] = elf_sha or hashlib.sha256(elf).hexdigest()
        (repo / "build-record.json").write_text(json.dumps(doc), encoding="utf-8")
    manifest = SimpleNamespace(title_id="T", repo="proj")
    symbols = CrashSymbols("0MCPTEST", "g_build_id", running_build_id, lambda: elf)
    return DebugSource(lambda _name: manifest, lambda _title: symbols, lambda: root, git=fake_git)


def kit_tools(rig: Any, source: DebugSource | None, book: WatchBook | None = None) -> dict[str, Any]:
    """Every K6 tool's function (plus the launch tool as ``n3ds_launch``), bound to the rig's client."""
    specs, _arming = gdb_tools_of(rig)
    calibration = rig.g.rig.console.calibration
    rig.g.stub.text_blocks[MAIN] = KIT_TEXT  # SO1: n3ds_break reads the original bytes from the text
    for spec in [*build_inspect_tools(rig.g.client, source, calibration), *build_break_tools(rig.g.client, source, calibration, book)]:
        specs[spec.name] = spec.fn
    return specs


async def caught(rig: Any, specs: dict[str, Any]) -> None:
    await _caught(rig, specs)
