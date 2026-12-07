"""S4: the catch's ``symbolize`` provider (ELF read and CFI parsed on a worker thread) and a raising hook (KIT-PLAN K1-B)."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import anyio
import pytest

from tests.catch_support import STACK_BASE, catch_rig, run_session
from tests.fakes.elfgen import TEXT_ADDR, Func, build_elf
from threeds_mcp.gdb.symprovider import make_symbolize_provider

pytestmark = pytest.mark.anyio

ELF = build_elf(text=b"\x00" * 0x80, funcs=[Func("kit_main", TEXT_ADDR, 0x40), Func("kit_crash_here", TEXT_ADDR + 0x40, 0x20, thumb=True)],
                lines=[(TEXT_ADDR, 10), (TEXT_ADDR + 0x40, 42)], line_file="kitmain.c")


def symbols(elf: bytes = ELF, build_id: str | None = "kit-build-1") -> SimpleNamespace:
    return SimpleNamespace(read_elf=lambda: elf, build_id_symbol="g_build_id", expected_build_id=build_id)


def provider(sym: object):
    return make_symbolize_provider(lambda name: SimpleNamespace(title_id="0004000000000001"), lambda title: sym)


def stop_threads(pc: int) -> tuple[object, list[dict[str, object]]]:
    return SimpleNamespace(thread="1"), [{"id": "1", "registers": {"pc": pc, "sp": 0x0FFFF000, "cpsr": 0x10}, "stack": ""}]


def test_hook_names_the_function_and_line() -> None:
    """C1-E 3: the load is gated on an event set after the first call, so the load can never finish before the first call looks
    (the old test raced: a fast load made the first call already name frames)."""
    release = threading.Event()
    sym = symbols()
    sym.read_elf = lambda: (release.wait(10), ELF)[1]
    hook = provider(sym)("0MCPTEST")
    assert hook(*stop_threads(TEXT_ADDR)) == []  # the first call starts the load (lazy hook); the load is held
    release.set()
    assert hook.loaded.done.wait(10)  # type: ignore[union-attr]
    lines = hook(*stop_threads(TEXT_ADDR + 0x48))
    assert lines and "kit_crash_here+0x8" in lines[0] and "kitmain.c:42" in lines[0]


def test_no_manifest_gives_no_hook_and_no_symbols_or_build_id_gives_no_frames() -> None:
    assert provider(None)("0MCPTEST")(*stop_threads(TEXT_ADDR)) == []  # lazy hook: asked at each call, nothing to load
    assert provider(symbols(build_id=None))("0MCPTEST")(*stop_threads(TEXT_ADDR)) == []
    assert make_symbolize_provider(lambda name: (_ for _ in ()).throw(ValueError("no manifest")), lambda t: None)("x") is None


def test_a_bad_elf_or_a_wrong_build_id_means_no_frames_never_a_raise() -> None:
    for sym in (symbols(b"not an elf"), symbols(build_id="another-build")):
        hook = provider(sym)("0MCPTEST")
        hook(*stop_threads(TEXT_ADDR))
        assert hook.loaded.done.wait(10) and hook(*stop_threads(TEXT_ADDR)) == []  # type: ignore[union-attr]
        assert hook.loaded.error  # type: ignore[union-attr]


async def test_a_raising_hook_does_not_take_the_session_down(tmp_path) -> None:
    def boom(_stop: object, _threads: object) -> list[str]:
        raise ValueError("hook bug")

    async with catch_rig(tmp_path, symbolize=boom) as rig:
        await run_session(rig)
        await rig.stub.push_fault(0x0B, pc=0x100010, sp=STACK_BASE)
        with anyio.fail_after(3):
            while rig.session.state != "stopped" or rig.session.stops_collected == 0:
                await anyio.sleep(0.02)
        assert rig.session.ended is None and rig.session.last_summary["frames"] == []
        assert any("symbolizing the stop failed" in row["text"] for row in rig.session.log.lines("all", 50, 0))
