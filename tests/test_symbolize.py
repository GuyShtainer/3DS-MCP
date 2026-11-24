"""KIT-PLAN K2: the ``Symbolizer`` (``gdb/symbolize.py``).

Fails on today's main: the module does not exist. ELFs come from ``tests/fakes/elfgen.py``; where ``arm-none-eabi-addr2line`` is
installed the line table is also checked against it (never required)."""

from __future__ import annotations

import os
import shutil
import stat
import subprocess

import pytest

from tests.fakes.elfgen import TEXT_ADDR, Func, build_elf
from threeds_mcp.gdb.symbolize import CACHE_CAP_BYTES, MAX_SYMBOLIZE_ELF_BYTES, Symbolizer
from threeds_mcp.server.results import Reason, Refused

A, B = TEXT_ADDR, TEXT_ADDR + 0x40
ELF = build_elf(text=b"\x00" * 0x80, funcs=[Func("kit_main", A, 0x40), Func("kit_crash_here", B, 0x20, thumb=True)],
                lines=[(A, 10), (A + 0x10, 11), (B, 42), (B + 0x8, 43)], line_file="kitmain.c")


def make(**kw) -> Symbolizer:
    return Symbolizer.from_elf(ELF, build_id_symbol="g_build_id", expected_build_id="kit-build-1", **kw)


def test_hits_a_func_symbol_and_its_line():
    sym = make()
    frame = sym.lookup(B + 0xA)
    assert (frame.function, frame.offset, frame.file, frame.line) == ("kit_crash_here", 0xA, "kitmain.c", 43)
    assert sym.lookup(A + 0x12).line == 11 and sym.lookup(A).function == "kit_main"


def test_a_thumb_return_address_with_bit_zero_hits_the_same_function():
    assert make().lookup(B + 0x9).function == "kit_crash_here"


def test_an_address_outside_every_function_has_none():
    frame = make().lookup(0x00900000)
    assert frame.function is None and frame.offset is None


def test_no_line_table_gives_function_only():
    plain = build_elf(text=b"\x00" * 0x40, funcs=[Func("f", A, 0x40)])
    frame = Symbolizer.from_elf(plain, build_id_symbol="g_build_id", expected_build_id="kit-build-1").lookup(A + 4)
    assert (frame.function, frame.file, frame.line) == ("f", None, None)


def test_a_mismatched_build_id_is_refused():
    with pytest.raises(Refused) as exc:
        Symbolizer.from_elf(ELF, build_id_symbol="g_build_id", expected_build_id="other")
    assert exc.value.reason is Reason.ELF_MISMATCH


def test_an_unknown_expected_build_id_is_refused_not_trusted():
    with pytest.raises(Refused) as exc:
        Symbolizer.from_elf(ELF, build_id_symbol="g_build_id", expected_build_id=None)
    assert exc.value.reason is Reason.ELF_MISMATCH


def test_symbolize_size_cap():
    big = build_elf(funcs=[Func("f", A, 4)], padding=MAX_SYMBOLIZE_ELF_BYTES)
    with pytest.raises(Refused) as exc:
        Symbolizer.from_elf(big, build_id_symbol="g_build_id", expected_build_id="kit-build-1")
    assert exc.value.reason is Reason.ELF_TOO_BIG


def test_symbolize_cache_hit(tmp_path):
    reads: list[int] = []

    def read_elf() -> bytes:
        reads.append(1)
        return ELF

    cache = tmp_path / "symcache"
    first = Symbolizer.load(read_elf, build_id_symbol="g_build_id", expected_build_id="kit-build-1", cache_dir=cache)
    second = Symbolizer.load(read_elf, build_id_symbol="g_build_id", expected_build_id="kit-build-1", cache_dir=cache)
    assert len(reads) == 1  # the second never opens the ELF
    assert second.lookup(B + 0xA) == first.lookup(B + 0xA) and second.lookup(B + 0xA).line == 43
    assert stat.S_IMODE(cache.stat().st_mode) == 0o700 and (cache / "kit-build-1.json").is_file()


def test_the_cache_is_not_written_inside_a_git_tree(tmp_path):
    (tmp_path / ".git").mkdir()
    cache = tmp_path / "symcache"
    Symbolizer.load(lambda: ELF, build_id_symbol="g_build_id", expected_build_id="kit-build-1", cache_dir=cache)
    assert not cache.exists()


def test_the_cache_drops_the_oldest_past_its_cap(tmp_path):
    from threeds_mcp.gdb.symbolize import _prune

    cache = tmp_path / "symcache"
    cache.mkdir(mode=0o700)
    for i, name in enumerate(("a", "b", "c")):
        path = cache / f"{name}.json"
        path.write_text(" " * 1000)
        os.utime(path, (100 + i, 100 + i))
    _prune(cache, cap=2000)
    assert sorted(p.name for p in cache.iterdir()) == ["b.json", "c.json"]  # the oldest went first


def test_the_default_cap_is_256_mib():
    assert CACHE_CAP_BYTES == 256 * 1024 * 1024


@pytest.mark.anyio
async def test_load_async_builds_in_a_worker_thread(tmp_path):
    sym = await Symbolizer.load_async(lambda: ELF, build_id_symbol="g_build_id", expected_build_id="kit-build-1", cache_dir=tmp_path / "c")
    assert sym.lookup(A).function == "kit_main"


@pytest.mark.skipif(shutil.which("arm-none-eabi-addr2line") is None, reason="arm-none-eabi-addr2line is not installed")
def test_ten_addresses_match_addr2line(tmp_path):
    elf = tmp_path / "t.elf"
    elf.write_bytes(ELF)
    sym = make()
    addrs = [A, A + 4, A + 0x10, A + 0x3C, B, B + 2, B + 8, B + 0xC, B + 0x1C, A + 0x20]
    out = subprocess.run(["arm-none-eabi-addr2line", "-e", str(elf), "-f", *[hex(a) for a in addrs]], capture_output=True, text=True, check=True)
    lines = out.stdout.splitlines()
    for i, addr in enumerate(addrs):
        ref_func, ref_loc = lines[2 * i], lines[2 * i + 1]
        frame = sym.lookup(addr)
        assert frame.function == (None if ref_func == "??" else ref_func), hex(addr)
        if ref_loc.startswith("??"):
            continue
        assert ref_loc.rsplit(":", 1)[-1].split()[0] == str(frame.line), hex(addr)


# ---- review S4, N6, N7 --------------------------------------------------------------------------------------------------
def test_odd_dwarf_errors_of_any_kind_mean_no_line_table(monkeypatch):
    import struct

    import elftools.elf.elffile as elffile

    for exc in (struct.error("odd"), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "odd"), TypeError("odd"), RecursionError()):
        def boom(*_a, _e=exc, **_k):
            raise _e

        monkeypatch.setattr(elffile, "ELFFile", boom)
        frame = make().lookup(B + 0xA)  # the function name comes from our own ELF reader; only the line table is lost
        assert (frame.function, frame.file, frame.line) == ("kit_crash_here", None, None)


def test_a_missing_pyelftools_is_no_line_table_not_a_dead_server(monkeypatch):
    import sys

    monkeypatch.setitem(sys.modules, "elftools.elf.elffile", None)  # an import of it now raises ImportError
    frame = make().lookup(B + 0xA)
    assert (frame.function, frame.line) == ("kit_crash_here", None)


def test_importing_the_symbolizer_does_not_import_pyelftools():
    import subprocess
    import sys

    code = "import sys; import threeds_mcp.gdb.symbolize; print('elftools' in sys.modules)"
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, cwd=os.getcwd()).stdout
    assert out.strip() == "False"


def test_an_elf_over_the_cap_is_a_typed_elf_too_big_not_a_message_match(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from threeds_mcp.manifests import registry

    (tmp_path / "kit.elf").write_bytes(b"\x00" * 64)
    monkeypatch.setattr(registry, "_symbolize_cap", lambda: 16)
    holder = SimpleNamespace(_elf_dirs=[str(tmp_path)])
    with pytest.raises(Refused) as exc:
        registry.ManifestRegistry._read_symbolize_elf(holder, SimpleNamespace(title="kit"))  # type: ignore[arg-type]
    assert exc.value.reason is Reason.ELF_TOO_BIG
    assert issubclass(registry.FileTooLarge, registry.ManifestError)
