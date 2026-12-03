"""C1-A2 (bug 3): the symbols follow the boot read. The catch's frame hook starts lazily and never blocks; the debug view reads
the boot file on demand when the build id is not known yet."""

from __future__ import annotations

import threading
from types import SimpleNamespace

import pytest

from tests.fakes.elfgen import TEXT_ADDR
from tests.kit6_support import BUILD_ID, kit_elf
from tests.test_catch_symbols import ELF, stop_threads
from threeds_mcp.gdb.debugview import DebugSource
from threeds_mcp.gdb.symprovider import make_symbolize_provider
from threeds_mcp.manifests.registry import CrashSymbols
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio


class Late:
    """``crash_symbols`` that knows no build id until ``learn`` is called (the boot file was read)."""

    def __init__(self, elf: bytes = ELF, build_id: str = "kit-build-1") -> None:
        self.elf, self.build_id, self.known = elf, build_id, False
        self.calls = 0

    def learn(self) -> None:
        self.known = True

    def __call__(self, _title: str) -> SimpleNamespace | None:
        self.calls += 1
        return SimpleNamespace(read_elf=lambda: self.elf, build_id_symbol="g_build_id",
                               expected_build_id=self.build_id if self.known else None)


def test_the_hook_exists_without_a_build_id_and_names_frames_after_the_boot_read() -> None:
    late = Late()
    hook = make_symbolize_provider(lambda name: SimpleNamespace(title_id="T"), late)("0MCPTEST")
    assert hook is not None and hook(*stop_threads(TEXT_ADDR + 0x48)) == []  # no build id yet: no frames, no raise
    late.learn()
    hook(*stop_threads(TEXT_ADDR + 0x48))  # the first call starts the load (it answers [] until the load is done)
    assert hook.loaded.done.wait(10)  # type: ignore[attr-defined]
    lines = hook(*stop_threads(TEXT_ADDR + 0x48))
    assert lines and "kit_crash_here+0x8" in lines[0]


def test_the_hook_never_blocks_while_the_elf_loads() -> None:
    gate = threading.Event()
    late = Late()
    late.learn()

    def slow_symbols(title: str) -> SimpleNamespace:
        sym = late(title)
        sym.read_elf = lambda: (gate.wait(10), ELF)[1]
        return sym

    hook = make_symbolize_provider(lambda name: SimpleNamespace(title_id="T"), slow_symbols)("0MCPTEST")
    assert hook(*stop_threads(TEXT_ADDR + 0x48)) == []
    assert not hook.loaded.done.is_set()  # type: ignore[attr-defined]
    gate.set()
    assert hook.loaded.done.wait(10)  # type: ignore[attr-defined]


def test_a_changed_build_id_starts_a_new_load() -> None:
    late = Late()
    late.learn()
    hook = make_symbolize_provider(lambda name: SimpleNamespace(title_id="T"), late)("0MCPTEST")
    hook(*stop_threads(TEXT_ADDR))
    first = hook.loaded  # type: ignore[attr-defined]
    assert first.done.wait(10)
    late.build_id = "kit-build-2"
    hook(*stop_threads(TEXT_ADDR))
    assert hook.loaded is not first  # type: ignore[attr-defined]


def late_source(boot) -> tuple[DebugSource, dict]:
    state = {"known": False, "boot_calls": 0}
    elf = kit_elf()

    def crash_symbols(_title: str) -> CrashSymbols:
        return CrashSymbols("0MCPTEST", "g_build_id", BUILD_ID if state["known"] else None, lambda: elf)

    async def load_boot(name: str) -> None:
        state["boot_calls"] += 1
        await boot(state, name)

    return DebugSource(lambda _n: SimpleNamespace(title_id="T"), crash_symbols, lambda: None, load_boot=load_boot), state  # type: ignore[arg-type]


async def test_view_reads_the_boot_file_once_when_the_build_id_is_unknown() -> None:
    async def boot(state: dict, name: str) -> None:
        state["known"] = True

    source, state = late_source(boot)
    view = await source.view("0MCPTEST")
    assert view.build_id == BUILD_ID and state["boot_calls"] == 1
    await source.view("0MCPTEST")
    assert state["boot_calls"] == 1  # known now: no second read


async def test_a_failed_boot_read_refuses_elf_mismatch_with_its_text() -> None:
    async def boot(state: dict, name: str) -> None:
        raise OSError("boom-text")

    source, state = late_source(boot)
    with pytest.raises(Refused) as caught:
        await source.view("0MCPTEST")
    assert caught.value.reason is Reason.ELF_MISMATCH and "the boot file could not be read" in str(caught.value) and "boom-text" in str(caught.value)
    assert state["boot_calls"] == 1


async def test_without_load_boot_the_old_refusal_stays() -> None:
    source = DebugSource(lambda _n: SimpleNamespace(title_id="T"), lambda _t: None, lambda: None)
    with pytest.raises(Refused) as caught:
        await source.view("0MCPTEST")
    assert caught.value.reason is Reason.ELF_MISMATCH


def test_the_inspect_budget_has_one_boot_read_allowance() -> None:
    from threeds_mcp.gdb.inspect import BOOT_READ_S, build_inspect_tools

    cal = SimpleNamespace(param=lambda name: {"rsp_timeout_s": 1.0, "halt_budget_s": 2.0}[name])
    specs = build_inspect_tools(SimpleNamespace(), None, cal)
    for spec in specs:
        assert spec.budget_for({}).deadline_s >= 4 * 1.0 + 2.0 + BOOT_READ_S - 1e-9
    assert BOOT_READ_S == 30.0
