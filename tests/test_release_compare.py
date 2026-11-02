"""debugprobe/tools/release_compare.py: the ELF reader, the section compare, the positive control, the source lint and the
one-directory build driver (Phase 3 plan v3, section 6). Synthetic ELFs and a fake `make`; no toolchain."""

from __future__ import annotations

import importlib.util
import os
import random
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from tests import elf_synth as es

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("release_compare", ROOT / "debugprobe" / "tools" / "release_compare.py")
assert _spec is not None and _spec.loader is not None
rc = importlib.util.module_from_spec(_spec)
sys.modules["release_compare"] = rc
_spec.loader.exec_module(rc)


def elf(sections=None, symbols=None, **kw) -> "rc.Elf":
    return rc.Elf(es.make_elf(sections if sections is not None else es.base_sections(), symbols, **kw))


def write(path: Path, blob: bytes) -> str:
    path.write_bytes(blob)
    return str(path)


# ---- the reader --------------------------------------------------------------------------------------------------


def test_the_reader_finds_sections_segments_and_symbols() -> None:
    e = elf(symbols=[es.Sym("g_frame", ".data", 0x300000, 4)])
    assert [s.name for s in e.sections][:5] == ["", ".text", ".rodata", ".data", ".bss"]
    assert e.entry == 0x100000 and len(e.segments) == 1 and e.segments[0].type == 1
    sym = next(s for s in e.symbols() if s.name == "g_frame")
    assert sym.value == 0x300000 and e.section_of(sym).name == ".data"
    bss = next(s for s in e.sections if s.name == ".bss")
    assert bss.type == rc.SHT_NOBITS and bss.size == 64 and e.section_bytes(bss) == b""


@pytest.mark.parametrize(
    "blob",
    [b"", b"not an elf", b"\x7fELF", b"\x7fELF\x02\x01\x01" + b"\0" * 60, b"\x7fELF\x01\x02\x01" + b"\0" * 60],
)
def test_garbage_is_an_elf_error(blob: bytes) -> None:
    with pytest.raises(rc.ElfError):
        rc.Elf(blob)


def test_a_section_running_past_the_end_is_an_elf_error() -> None:
    blob = es.make_elf(es.base_sections())
    with pytest.raises(rc.ElfError):
        rc.Elf(blob[:-80])  # the section header table is cut off


def test_bit_flips_only_ever_raise_elf_error() -> None:
    good = bytearray(es.make_elf(*[(es.base_sections()), [es.Sym("x", ".data", 0x300000)]]))
    rng = random.Random(7)
    for _ in range(3000):
        blob = bytearray(good)
        for _ in range(rng.randint(1, 6)):
            blob[rng.randrange(len(blob))] = rng.randrange(256)
        try:
            e = rc.Elf(bytes(blob))
            e.symbols()
            rc.compare_elfs(e, e)
            rc.check_release_head(e)
            rc.positive_control(e, e)
        except rc.ElfError:
            pass


# ---- the compare ---------------------------------------------------------------------------------------------------


def test_identical_elfs_are_identical() -> None:
    res = rc.compare_elfs(elf(), elf())
    assert res.identical and res.differences == []


def test_one_byte_in_text_names_the_section_the_offset_and_the_context() -> None:
    changed = es.base_sections()
    changed[0] = es.text(b"\x01\x02\x03\x04\x05\xff\x07\x08")
    res = rc.compare_elfs(elf(), elf(changed))
    assert not res.identical
    first = res.differences[0]
    assert first.startswith("section .text:") and "section offset 0x5" in first
    assert "01 02 03 04 05 06 07 08" in first and "01 02 03 04 05 ff 07 08" in first  # +-16 bytes of both


def test_the_first_difference_is_the_first_section_not_the_layout() -> None:
    changed = es.base_sections()
    changed[1] = es.rodata(b"HELLO\0\0\0")
    res = rc.compare_elfs(elf(), elf(changed, entry=0x100004))
    assert res.differences[0].startswith("section .rodata:") and any("entry point" in d for d in res.differences)


def test_a_section_added_or_removed_counts() -> None:
    plus = [*es.base_sections(), es.Sec(".mcpprobe", b"\x00" * 16, 0x500000)]
    assert any("added in head" in d for d in rc.compare_elfs(elf(), elf(plus)).differences)
    assert any("missing from head" in d for d in rc.compare_elfs(elf(plus), elf()).differences)


def test_alignment_flags_and_address_count() -> None:
    for tweak in (
        lambda s: setattr(s[2], "align", 8),
        lambda s: setattr(s[1], "flags", es.SHF_ALLOC | es.SHF_WRITE),
        lambda s: setattr(s[0], "addr", 0x100100),
    ):
        changed = es.base_sections()
        tweak(changed)
        assert not rc.compare_elfs(elf(), elf(changed)).identical


def test_bss_is_compared_by_size_only() -> None:
    bigger = es.base_sections()
    bigger[3] = es.bss(128)
    res = rc.compare_elfs(elf(), elf(bigger))
    assert not res.identical and "size: base 0x40, head 0x80" in res.differences[0]
    same = es.base_sections()
    same[3] = es.bss(64)  # nothing else to compare: a NOBITS section has no bytes
    assert rc.compare_elfs(elf(), elf(same)).identical


def test_the_build_id_note_is_listed_but_not_counted() -> None:
    note = lambda b: es.Sec(".note.gnu.build-id", b, 0x1000, type=es.SHT_NOTE)  # noqa: E731
    a = [note(b"A" * 20), *es.base_sections()]
    b = [note(b"B" * 20), *es.base_sections()]
    res = rc.compare_elfs(elf(a), elf(b))
    assert res.identical and any("build-id" in n and "not counted" in n for n in res.notes)
    seg = [(0x100000, 0x100000, 0x20, 0x300000, 5, 0x1000)]  # one segment shape for both: only the note differs
    only_head = rc.compare_elfs(elf(segments=seg), elf(b, segments=seg))
    assert only_head.identical and any("added in head" in n for n in only_head.notes)


def test_non_allocated_sections_are_listed_not_counted() -> None:
    a = [*es.base_sections(), es.Sec(".debug_line", b"\x01" * 8, 0, flags=0)]
    b = [*es.base_sections(), es.Sec(".debug_line", b"\x02" * 8, 0, flags=0)]
    res = rc.compare_elfs(elf(a), elf(b))
    assert res.identical and any(".debug_line" in n for n in res.notes)


def test_entry_point_and_pt_load_count() -> None:
    assert any("entry point" in d for d in rc.compare_elfs(elf(), elf(entry=0x100004)).differences)
    seg = [(0x100000, 0x100000, 0x20, 0x300000, 5, 0x1000)]
    assert any("PT_LOAD" in d for d in rc.compare_elfs(elf(), elf(segments=seg)).differences)


# ---- the release head and the positive control ---------------------------------------------------------------------


def test_a_probe_symbol_in_a_release_symbol_table_fails() -> None:
    clean = elf(symbols=[es.Sym("g_build_id", ".rodata", 0x200000, 6)])
    assert rc.check_release_head(clean) == []
    for name in ("mcpprobe_log", "MCPPROBE_x", "testapp_probe_init", "fsmatrix_run_if_armed"):
        dirty = elf(symbols=[es.Sym("g_build_id", ".rodata", 0x200000, 6), es.Sym(name, ".text", 0x100000, 4, es.STT_FUNC)])
        assert any(name in p for p in rc.check_release_head(dirty)), name


def test_a_release_id_ending_in_plus_probe_fails() -> None:
    secs = [es.text(), es.rodata(b"0123456789ab+probe\0".ljust(24, b"\0")), es.data_sec(), es.bss()]
    e = elf(secs, [es.Sym("g_build_id", ".rodata", 0x200000, 19)])
    assert any("+probe" in p for p in rc.check_release_head(e))
    assert any("no such OBJECT" in p for p in rc.check_release_head(elf()))  # the id symbol must exist


def _probe(**kw):
    secs, syms = es.probe_sections()
    return secs, syms


def test_a_good_probe_build_passes_the_positive_control() -> None:
    secs, syms = es.probe_sections()
    assert rc.positive_control(elf(), elf(secs, syms), "") == []


def _control_problems(mutate) -> list[str]:
    secs, syms = es.probe_sections()
    mutate(secs, syms)
    return rc.positive_control(elf(), elf(secs, syms), "g_build_id")


@pytest.mark.parametrize(
    ("mutate", "needle"),
    [
        (lambda secs, syms: syms.__setitem__(0, es.Sym("mcpprobe_mailbox", ".bss", 0x400004, 4000)), "not 0 mod 8"),
        (lambda secs, syms: syms.__setitem__(0, es.Sym("mcpprobe_mailbox", ".bss", 0x400000, 4000, es.STT_FUNC)), "mcpprobe_mailbox: no such OBJECT"),
        (lambda secs, syms: syms.pop(0), "mcpprobe_mailbox: no such OBJECT"),
        (lambda secs, syms: syms.__setitem__(0, es.Sym("mcpprobe_mailbox", "", 0x400000, 4000)), "not in an allocated section"),
        (lambda secs, syms: syms.pop(1), "mcpprobe_build_id: no such OBJECT"),
        (lambda secs, syms: syms.__setitem__(1, es.Sym("mcpprobe_build_id", ".data", 0x300000, 8)), "not in .rodata"),
        (lambda secs, syms: secs.__setitem__(1, es.rodata(b"0123456789ab\0".ljust(24, b"\0"))), "must end in +probe"),
    ],
)
def test_each_way_the_positive_control_fails(mutate, needle: str) -> None:
    assert any(needle in p for p in _control_problems(mutate)), _control_problems(mutate)


def test_a_probe_build_identical_to_the_base_fails_the_control() -> None:
    secs, syms = es.probe_sections()
    same = rc.positive_control(elf(secs, syms), elf(secs, syms), "")
    assert any("section-identical" in p for p in same)


# ---- the lint ------------------------------------------------------------------------------------------------------


def _rules(code: str) -> list[str]:
    return [h.rule for h in rc.lint_source("x.c", textwrap.dedent(code))]


def test_hooks_at_the_end_of_existing_lines_are_clean() -> None:
    code = """\
        int main(void) {
            init(); MCPPROBE(mcpprobe_start();)
            if (x) { run(); MCPPROBE(mcpprobe_log("a, b");) }
            for (;;) { step(); MCPPROBE(for (int i = 0; i < 3; i++) { f(i, 2); }) }
            return 0;
        }
        """
    assert _rules(code) == []


@pytest.mark.parametrize(
    ("code", "rule"),
    [
        ("void f(void) {\n    MCPPROBE(a();)\n}\n", "alone on a line"),
        ("void f(void) {\n    MCPPROBE_DECL(int a;)\n}\n", "alone on a line"),
        ("void f(void) {\n    if (x) MCPPROBE(a();)\n}\n", "only body of if"),
        ("void f(void) {\n    if (x)\n        y(); else MCPPROBE(a();)\n}\n", "only body of else"),
        ("void f(void) {\n    for (i = 0; i < n; i++) MCPPROBE(a();)\n}\n", "only body of for"),
        ("void f(void) {\n    while (g(1, (2))) MCPPROBE(a();)\n}\n", "only body of while"),
        ("void f(void) {\n    do MCPPROBE(a();) while (x);\n}\n", "only body of else/do"),
        ('#include "mcpprobe.h"\nint x;\n', "probe header"),
        ('#include <debugprobe/include/mcpprobe.h>\n', "probe header"),
        ('#  include "fsmatrix.h"\n', "probe header"),
        ('const char *d = __DATE__;\n', "__DATE__"),
        ("int t = __TIME__[0] + __TIMESTAMP__[0];\n", "__TIME__"),
    ],
)
def test_each_forbidden_form_is_caught(code: str, rule: str) -> None:
    assert any(rule in r for r in _rules(code)), _rules(code)


def test_comments_and_strings_never_trigger_the_lint() -> None:
    code = """\
        // MCPPROBE(a();) alone, and __DATE__
        /* if (x) MCPPROBE(a();) */
        const char *s = "MCPPROBE(a();) __TIME__ #include \\"mcpprobe.h\\"";
        int x; /* #include "mcpprobe.h" */
        """
    assert _rules(code) == []


def test_the_line_numbers_are_right() -> None:
    hits = rc.lint_source("x.c", "int a;\n\nint b;\n    MCPPROBE(a();)\n")
    assert [h.line for h in hits] == [4]


def test_the_real_main_c_is_lint_clean() -> None:
    path = ROOT / "testapp" / "source" / "main.c"
    assert rc.lint_source(str(path), path.read_text()) == []
    hooks = [ln for ln in path.read_text().splitlines() if "MCPPROBE(" in ln]
    assert len(hooks) == 9 and all(not ln.lstrip().startswith("MCPPROBE") for ln in hooks)


def test_the_real_release_sources_are_lint_clean() -> None:
    for path in rc.source_lint_targets(ROOT / "testapp"):
        assert rc.lint_source(str(path), path.read_text()) == [], path


# ---- the command line ----------------------------------------------------------------------------------------------


def test_cli_compare_exit_codes(tmp_path: Path, capsys) -> None:
    a, b = write(tmp_path / "a.elf", es.make_elf(es.base_sections())), write(tmp_path / "b.elf", es.make_elf(es.base_sections()))
    assert rc.main(["compare", a, b]) == 0 and "IDENTICAL" in capsys.readouterr().out
    changed = es.base_sections()
    changed[0] = es.text(b"\xff" * 8)
    c = write(tmp_path / "c.elf", es.make_elf(changed))
    assert rc.main(["compare", a, c]) == 1 and "section .text" in capsys.readouterr().out
    leak = write(tmp_path / "d.elf", es.make_elf(es.base_sections(), [es.Sym("mcpprobe_x", ".text", 0x100000, 4, es.STT_FUNC)]))
    assert rc.main(["compare", a, leak]) == 1 and "mcpprobe_x" in capsys.readouterr().out
    assert rc.main(["compare", a, str(tmp_path / "missing.elf")]) == 2
    bad = tmp_path / "bad.elf"
    bad.write_bytes(b"garbage")
    assert rc.main(["compare", a, str(bad)]) == 2


def test_cli_control_and_lint(tmp_path: Path, capsys) -> None:
    secs, syms = es.probe_sections()
    base = write(tmp_path / "base.elf", es.make_elf(es.base_sections()))
    probe = write(tmp_path / "probe.elf", es.make_elf(secs, syms))
    assert rc.main(["control", base, probe, "--id-symbol", ""]) == 0 and "control passed" in capsys.readouterr().out
    assert rc.main(["control", base, base]) == 1
    good = tmp_path / "ok.c"
    good.write_text("int a; MCPPROBE(b();)\n")
    bad = tmp_path / "bad.c"
    bad.write_text("int a;\n  MCPPROBE(b();)\n")
    assert rc.main(["lint", str(good)]) == 0 and "clean" in capsys.readouterr().out
    assert rc.main(["lint", str(good), str(bad)]) == 1 and "bad.c:2" in capsys.readouterr().out


# ---- the driver, with a fake make and a real git repo ---------------------------------------------------------------

FAKE_MAKE = '''\
#!{python}
"""A fake `make`: logs every call, writes a synthetic ELF whose .text is a hash of testapp/payload.txt."""
import hashlib, os, sys
sys.path.insert(0, {root!r})
from tests import elf_synth as es

args = sys.argv[1:]
if "--version" in args:
    print("fake make 1.0")
    sys.exit(0)
cdir = args[args.index("-C") + 1] if "-C" in args else os.getcwd()
kind = "vars" if "-pn" in args else ("clean" if "clean" in args else "build")
with open(os.environ["FAKE_MAKE_LOG"], "a") as log:
    log.write("%s|%s|%s\\n" % (kind, cdir, " ".join(a for a in args if a not in ("-C", cdir))))
if kind == "vars":
    print("SOURCES := " + os.environ.get("FAKE_SOURCES", "source"))
    print("INCLUDES := include")
    sys.exit(0)
if "clean" in args:
    sys.exit(0)
if os.environ.get("FAKE_FAIL_BUILD"):
    sys.stderr.write("fake compiler exploded\\n")
    sys.exit(2)
probe = "MCPPROBE=1" in args and not os.environ.get("FAKE_PROBE_SAME")
fsm = "FSMATRIX=1" in args and not os.environ.get("FAKE_FSM_SAME")
bid = next(a.split("=", 1)[1] for a in args if a.startswith("BUILD_ID=")).encode()
payload = open(os.path.join(cdir, "payload.txt"), "rb").read()
text = hashlib.sha256(payload + (b"probe" if probe else b"") + (b"fsm" if fsm and not os.environ.get("FAKE_FSM_SAME") else b"")).digest()
if os.environ.get("FAKE_NONDET") and not probe:
    text = text[:-8] + os.urandom(8)
if fsm:
    suffix = b"" if os.environ.get("FAKE_FSM_NOSUFFIX") else b"+fsmatrix"
    secs = [es.text(text), es.rodata((bid + suffix).ljust(24, b"\\0")), es.data_sec(), es.bss()]
    syms = [es.Sym("g_build_id", ".rodata", 0x200000, len(bid) + len(suffix) + 1)]
    if not os.environ.get("FAKE_FSM_NOMATRIX"):
        syms.append(es.Sym("fsmatrix_run_if_armed", ".text", 0x100000, 4, es.STT_FUNC))
    if os.environ.get("FAKE_FSM_LEAK"):
        syms.append(es.Sym("mcpprobe_init", ".text", 0x100004, 4, es.STT_FUNC))
elif probe:
    secs, syms = es.probe_sections(bid + b"+probe\\0")
    secs[0] = es.text(text)
else:
    secs = [es.text(text), es.rodata(bid.ljust(16, b"\\0")), es.data_sec(), es.bss()]
    syms = [es.Sym("g_build_id", ".rodata", 0x200000, len(bid) + 1)]
open(os.path.join(cdir, "0MCPTEST.elf"), "wb").write(es.make_elf(secs, syms))
'''

MAIN_BASE = "int main(void) {\n    init();\n    run();\n    return 0;\n}\n"
MAIN_HOOKED = "int main(void) {\n    init(); MCPPROBE(mcpprobe_start();)\n    run();\n    return 0;\n}\n"
MAIN_BAD = "int main(void) {\n    init();\n    MCPPROBE(mcpprobe_start();)\n    run();\n    return 0;\n}\n"
BID = "0123456789ab"


def _git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
    return subprocess.run(["git", "-C", str(repo), "-c", "commit.gpgsign=false", *args], check=True, capture_output=True, text=True, env=env).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> dict[str, object]:
    if subprocess.run(["git", "--version"], capture_output=True).returncode != 0:
        pytest.skip("needs git")
    r = tmp_path / "repo"
    (r / "testapp" / "source").mkdir(parents=True)
    _git(r, "init", "-q")

    def commit(payload: str, main: str, tag: str) -> None:
        (r / "testapp" / "payload.txt").write_text(payload)
        (r / "testapp" / "source" / "main.c").write_text(main)
        _git(r, "add", "-A")
        _git(r, "commit", "-q", "-m", tag)
        _git(r, "tag", tag)

    commit("A", MAIN_BASE, "base")
    commit("A", MAIN_HOOKED, "hooked")      # release-identical: only a hook was added
    commit("B", MAIN_HOOKED, "changed")     # a real code change
    commit("A", MAIN_BAD, "badlint")        # a hook alone on its line
    fake = tmp_path / "fake_make"
    fake.write_text(FAKE_MAKE.format(python=sys.executable, root=str(ROOT)))
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    return {"repo": r, "make": str(fake), "scratch": tmp_path / "scratch", "log": tmp_path / "make.log"}


def _drive(env: dict[str, object], monkeypatch, head: str, **kw):
    monkeypatch.setenv("FAKE_MAKE_LOG", str(env["log"]))
    return rc.run_driver(
        env["repo"], "base", head, "testapp", env["scratch"], BID, make=str(env["make"]), id_symbol="g_build_id", **kw
    )


def test_the_driver_builds_everything_in_one_directory_after_a_clean(repo, monkeypatch) -> None:
    rep = _drive(repo, monkeypatch, "hooked")
    assert rep.ok and not rep.void, "\n".join(rep.lines)
    assert rep.lines[-1] == "RESULT: IDENTICAL, control passed"
    every = [ln.split("|") for ln in Path(repo["log"]).read_text().splitlines()]
    calls = [c for c in every if c[0] != "vars"]
    assert [c[0] for c in calls] == ["clean", "build"] * 4  # a clean before every one of base, base, head, probe
    assert len({c[1] for c in every}) == 1 and calls[0][1] == str(Path(repo["scratch"]) / "wt" / "testapp")
    assert [c[2] for c in calls if c[0] == "build"] == [f"BUILD_ID={BID}"] * 3 + [f"BUILD_ID={BID} MCPPROBE=1"]
    assert [c[0] for c in every].count("vars") == 1  # the lint scope comes from the project's own SOURCES / INCLUDES
    assert "lint scope: source include  (the project's SOURCES and INCLUDES)" in "\n".join(rep.lines)
    assert not (Path(repo["scratch"]) / "wt").exists()  # the worktree is removed unless --keep
    assert (Path(repo["scratch"]) / "out" / "probe.elf").is_file()


def test_the_driver_can_keep_the_worktree(repo, monkeypatch) -> None:
    rep = _drive(repo, monkeypatch, "hooked", keep=True)
    assert rep.ok and (Path(repo["scratch"]) / "wt" / "testapp" / "payload.txt").is_file()


def test_the_driver_runs_twice_into_the_same_scratch(repo, monkeypatch) -> None:
    assert _drive(repo, monkeypatch, "hooked", keep=True).ok
    assert _drive(repo, monkeypatch, "hooked").ok


def test_a_non_reproducible_base_voids_the_comparison(repo, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_NONDET", "1")
    rep = _drive(repo, monkeypatch, "hooked")
    assert rep.void and not rep.ok
    text = "\n".join(rep.lines)
    assert "COMPARISON VOID" in text and "section .text" in text and "RESULT: IDENTICAL" not in text


def test_a_changed_release_head_fails_and_names_the_section(repo, monkeypatch) -> None:
    rep = _drive(repo, monkeypatch, "changed")
    assert not rep.ok and not rep.void
    text = "\n".join(rep.lines)
    assert "release head differs from base" in text and "section .text:" in text and "RESULT: FAILED" in text


def test_a_forbidden_hook_form_in_the_head_sources_fails(repo, monkeypatch) -> None:
    rep = _drive(repo, monkeypatch, "badlint")
    assert not rep.ok
    assert any("alone on a line" in ln and "testapp/source/main.c:3" in ln for ln in rep.lines)


def test_a_probe_build_that_changes_nothing_fails_the_positive_control(repo, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_PROBE_SAME", "1")
    rep = _drive(repo, monkeypatch, "hooked")
    assert not rep.ok and any("positive control" in ln for ln in rep.lines)


def test_a_failing_build_is_a_failed_report_not_a_crash(repo, monkeypatch) -> None:
    monkeypatch.setenv("FAKE_FAIL_BUILD", "1")
    rep = _drive(repo, monkeypatch, "hooked")
    assert not rep.ok and any("fake compiler exploded" in ln for ln in rep.lines)
    assert not (Path(repo["scratch"]) / "wt").exists()


@pytest.mark.parametrize("bad", ["", "abc", "0123456789AB", "0123456789abc", "git"])
def test_the_driver_wants_a_pinned_build_id(repo, monkeypatch, bad: str) -> None:
    monkeypatch.setenv("FAKE_MAKE_LOG", str(repo["log"]))
    with pytest.raises(rc.DriverError):
        rc.run_driver(repo["repo"], "base", "hooked", "testapp", repo["scratch"], bad, make=str(repo["make"]))


def test_cli_run_exit_codes(repo, monkeypatch, capsys) -> None:
    monkeypatch.setenv("FAKE_MAKE_LOG", str(repo["log"]))
    common = ["run", "--repo", str(repo["repo"]), "--base", "base", "--scratch", str(repo["scratch"]), "--build-id", BID, "--make", str(repo["make"])]
    assert rc.main([*common, "--head", "hooked"]) == 0 and "RESULT: IDENTICAL" in capsys.readouterr().out
    assert rc.main([*common, "--head", "changed"]) == 1
    assert rc.main([*common, "--head", "no-such-ref"]) == 1  # a build step failed: a failed report, no comparison
    assert "build step failed" in capsys.readouterr().out
    bad_base = [a if a != "base" else "no-such-ref" for a in common]
    assert rc.main([*bad_base, "--head", "hooked"]) == 2  # the worktree could not even be made: a usage-level error
    assert "release_compare:" in capsys.readouterr().err


# ---- review M6: a compare must not pass vacuously ---------------------------------------------------------------------


def _two_text_variants(**kw) -> tuple[bytes, bytes]:
    changed = es.base_sections()
    changed[0] = es.text(b"\xff" * 8)
    return es.make_elf(es.base_sections(), **kw), es.make_elf(changed, **kw)


def test_elfs_without_section_headers_are_refused_not_called_identical(tmp_path: Path, capsys) -> None:
    a, b = _two_text_variants(no_section_headers=True)  # the review's case: e_shoff / e_shnum zeroed, .text differs
    with pytest.raises(rc.ElfError, match="no SHF_ALLOC PROGBITS"):
        rc.compare_elfs(rc.Elf(a), rc.Elf(b))
    assert rc.main(["compare", write(tmp_path / "a.elf", a), write(tmp_path / "b.elf", b)]) == 2
    assert "no SHF_ALLOC PROGBITS" in capsys.readouterr().err


def test_elfs_without_a_symbol_table_are_refused(tmp_path: Path, capsys) -> None:
    a, b = _two_text_variants(strip_symbols=True)  # sections are there, differing; the symbol checks could not fail
    with pytest.raises(rc.ElfError, match="no symbol table"):
        rc.compare_elfs(rc.Elf(a), rc.Elf(b))
    same = es.make_elf(es.base_sections(), strip_symbols=True)
    assert rc.main(["compare", write(tmp_path / "a.elf", same), write(tmp_path / "b.elf", same)]) == 2
    assert "no symbol table" in capsys.readouterr().err


def test_a_difference_hidden_in_a_pt_load_but_in_no_section_counts() -> None:
    a = es.make_elf(es.base_sections(), extra_load=b"A" * 32)
    b = es.make_elf(es.base_sections(), extra_load=b"A" * 31 + b"B")
    res = rc.compare_elfs(rc.Elf(a), rc.Elf(b))
    assert not res.identical and any("PT_LOAD #1 file bytes differ" in d and "0x1f" in d for d in res.differences)
    assert rc.compare_elfs(rc.Elf(a), rc.Elf(a)).identical


def test_section_bytes_and_pt_load_bytes_both_count_when_the_segment_covers_the_sections() -> None:
    a, b = _two_text_variants(cover_sections=True)
    diffs = rc.compare_elfs(rc.Elf(a), rc.Elf(b)).differences
    assert diffs[0].startswith("section .text:") and any(d.startswith("PT_LOAD #0 file bytes differ") for d in diffs)


def test_the_build_id_note_inside_a_segment_does_not_count_either() -> None:
    note = lambda b: es.Sec(".note.gnu.build-id", b, 0x1000, type=es.SHT_NOTE)  # noqa: E731
    a = es.make_elf([note(b"A" * 20), *es.base_sections()], cover_sections=True)
    b = es.make_elf([note(b"B" * 20), *es.base_sections()], cover_sections=True)
    res = rc.compare_elfs(rc.Elf(a), rc.Elf(b))
    assert res.identical and any("build-id" in n for n in res.notes)  # masked in the segment hash, listed as a note


def test_e_machine_and_e_flags_count() -> None:
    base = rc.Elf(es.make_elf(es.base_sections()))
    assert any("e_machine" in d for d in rc.compare_elfs(base, rc.Elf(es.make_elf(es.base_sections(), machine=3))).differences)
    assert any("e_flags" in d for d in rc.compare_elfs(base, rc.Elf(es.make_elf(es.base_sections(), flags=0x5000400))).differences)


# ---- the driver: guards, toolchain, lint scope, warnings, the FSMATRIX control ------------------------------------------


def test_the_toolchain_lines_name_the_devkitarm_compiler_and_libctru(tmp_path: Path) -> None:
    arm = tmp_path / "devkitARM" / "bin"
    arm.mkdir(parents=True)
    gcc = arm / "arm-none-eabi-gcc"
    gcc.write_text("#!/bin/sh\necho 'arm-none-eabi-gcc (devkitARM release 65) 14.2.0'\n")
    gcc.chmod(0o755)
    pro = tmp_path / "devkitPro" / "pacman" / "bin"
    pro.mkdir(parents=True)
    pm = pro / "dkp-pacman"
    pm.write_text("#!/bin/sh\necho 'libctru 2.5.1-1'\n")
    pm.chmod(0o755)
    env = dict(os.environ, DEVKITARM=str(tmp_path / "devkitARM"), DEVKITPRO=str(tmp_path / "devkitPro"))
    lines = rc.toolchain_lines("make", env)
    assert any(f"({gcc}): arm-none-eabi-gcc (devkitARM release 65) 14.2.0" in ln for ln in lines)
    assert "libctru: libctru 2.5.1-1" in lines
    plain = rc.toolchain_lines("make", {k: v for k, v in os.environ.items() if k not in ("DEVKITARM", "DEVKITPRO")})
    assert any("DEVKITARM is unset" in ln for ln in plain) and any("libctru: unavailable" in ln for ln in plain)


def test_the_libctru_line_also_finds_a_plain_pacman(tmp_path: Path) -> None:
    pro = tmp_path / "devkitPro" / "pacman" / "bin"         # the macOS installer's name for dkp-pacman
    pro.mkdir(parents=True)
    pm = pro / "pacman"
    pm.write_text("#!/bin/sh\necho 'libctru 2.7.0-1'\n")
    pm.chmod(0o755)
    lines = rc.toolchain_lines("make", dict(os.environ, DEVKITPRO=str(tmp_path / "devkitPro")))
    assert "libctru: libctru 2.7.0-1" in lines


def test_a_project_outside_the_worktree_is_refused(repo) -> None:
    for bad in ("../x", "/etc", "testapp/../..", "a b", "-x", ""):
        with pytest.raises(rc.DriverError, match="--project"):
            rc.run_driver(repo["repo"], "base", "hooked", bad, repo["scratch"], BID, make=str(repo["make"]))
    with pytest.raises(rc.DriverError, match="not a directory"):
        rc.run_driver(repo["repo"], "base", "hooked", "no_such_dir", repo["scratch"], BID, make=str(repo["make"]))
    assert not (Path(repo["scratch"]) / "wt").exists()  # the worktree made for the check is gone again


def test_a_scratch_that_is_not_empty_and_not_ours_is_refused_untouched(repo, tmp_path: Path) -> None:
    mine = tmp_path / "precious"
    (mine / "out").mkdir(parents=True)
    (mine / "out" / "keep.txt").write_text("do not delete")
    with pytest.raises(rc.DriverError, match="not empty"):
        rc.run_driver(repo["repo"], "base", "hooked", "testapp", mine, BID, make=str(repo["make"]))
    assert (mine / "out" / "keep.txt").read_text() == "do not delete"
    for bad in (Path(repo["repo"]), Path(repo["repo"]).parent):  # the repo itself, or a folder that holds it
        with pytest.raises(rc.DriverError, match="repository"):
            rc.run_driver(repo["repo"], "base", "hooked", "testapp", bad, BID, make=str(repo["make"]))
    empty = tmp_path / "empty"
    empty.mkdir()
    assert rc.prepare_scratch(Path(repo["repo"]), empty) is None and (empty / rc.SCRATCH_MARKER).is_file()
    rc.prepare_scratch(Path(repo["repo"]), empty)  # marked now: a second run into it is fine


def test_the_build_environment_is_scrubbed(repo, monkeypatch) -> None:
    for var in ("MAKEFLAGS", "MFLAGS", "GNUMAKEFLAGS", "MAKELEVEL", "DEBUGPROBE", "FSMATRIX", "MCPPROBE", "BUILD_ID"):
        monkeypatch.setenv(var, "poison")
    seen: list[dict[str, str]] = []
    real = rc._run

    def spy(cmd, *, cwd=None, env=None):
        if env is not None:
            seen.append(env)
        return real(cmd, cwd=cwd, env=env)

    monkeypatch.setattr(rc, "_run", spy)
    assert _drive(repo, monkeypatch, "hooked").ok
    assert seen and all(not (set(env) & set(rc._ENV_DROPPED)) for env in seen)
    assert all(env["SOURCE_DATE_EPOCH"] == "1700000000" and env["TZ"] == "UTC" for env in seen)


def test_the_lint_scope_is_the_projects_own_sources_and_includes(repo, monkeypatch) -> None:
    other = Path(repo["repo"]) / "testapp" / "other"
    other.mkdir()
    (other / "x.c").write_text("int a;\n  MCPPROBE(b();)\n")
    (Path(repo["repo"]) / "testapp" / "source" / "main.c").write_text(MAIN_HOOKED)  # the fixture's last commit is the bad one
    _git(Path(repo["repo"]), "add", "-A")
    _git(Path(repo["repo"]), "commit", "-q", "-m", "other")
    _git(Path(repo["repo"]), "tag", "withother")
    monkeypatch.setenv("FAKE_SOURCES", "source")
    assert _drive(repo, monkeypatch, "withother").ok  # other/ is not in this project's SOURCES: not linted
    monkeypatch.setenv("FAKE_SOURCES", "source other")
    rep = _drive(repo, monkeypatch, "withother")
    assert not rep.ok and any("other/x.c:2" in ln and "alone on a line" in ln for ln in rep.lines)
    monkeypatch.setenv("FAKE_SOURCES", "source")
    rep = _drive(repo, monkeypatch, "withother", lint_dirs=["other"])  # an explicit --lint-dir overrides make
    assert not rep.ok and any("lint scope: other  (--lint-dir)" in ln for ln in rep.lines)


def test_a_dir_that_leaves_the_project_is_never_linted(tmp_path: Path) -> None:
    proj = tmp_path / "p"
    (proj / "source").mkdir(parents=True)
    (tmp_path / "outside").mkdir()
    (tmp_path / "outside" / "x.c").write_text("int a;\n")
    (proj / "source" / "a.c").write_text("int b;\n")
    got = rc.source_lint_targets(proj, ["source", "../outside", "/etc"])
    assert [p.name for p in got] == ["a.c"]


def test_the_driver_warns_when_base_and_head_are_the_same_commit_or_nothing_is_hooked(repo, monkeypatch) -> None:
    rep = _drive(repo, monkeypatch, "base")
    assert any(ln.startswith("WARNING: base and head are the same commit") for ln in rep.lines)
    assert any(ln.startswith("WARNING: the head sources hold no MCPPROBE(...) hook") for ln in rep.lines)
    ok = _drive(repo, monkeypatch, "hooked")
    assert not any(ln.startswith("WARNING") for ln in ok.lines)


def test_a_symbolic_head_is_read_in_the_callers_repo_not_the_scratch_worktree(repo, monkeypatch) -> None:
    _git(repo["repo"], "checkout", "-q", "--detach", "hooked")
    rep = _drive(repo, monkeypatch, "HEAD")                 # inside the scratch worktree HEAD would be the base
    assert rep.ok and rep.lines[-1] == "RESULT: IDENTICAL, control passed", "\n".join(rep.lines)
    assert not any(ln.startswith("WARNING") for ln in rep.lines), "\n".join(rep.lines)   # no "head holds no hook"


def test_the_driver_with_fsmatrix_builds_a_fifth_elf_and_its_control_passes(repo, monkeypatch) -> None:
    rep = _drive(repo, monkeypatch, "hooked", with_fsmatrix=True)
    assert rep.ok, "\n".join(rep.lines)
    assert any(ln.startswith("FSMATRIX control:") for ln in rep.lines) and rep.lines[-1] == "RESULT: IDENTICAL, control passed"
    builds = [ln.split("|")[2] for ln in Path(repo["log"]).read_text().splitlines() if ln.startswith("build|")]
    assert builds[-1] == f"BUILD_ID={BID} FSMATRIX=1" and builds.count(f"BUILD_ID={BID}") == 3
    assert (Path(repo["scratch"]) / "out" / "fsmatrix.elf").is_file()


@pytest.mark.parametrize(
    "env_var,needle",
    [
        ("FAKE_FSM_SAME", "section-identical to the base"),
        ("FAKE_FSM_NOMATRIX", "fsmatrix_run_if_armed: no such symbol"),
        ("FAKE_FSM_LEAK", "holds probe-side symbols"),
        ("FAKE_FSM_NOSUFFIX", "must end in +fsmatrix"),
    ],
)
def test_each_way_the_fsmatrix_control_fails(repo, monkeypatch, env_var: str, needle: str) -> None:
    monkeypatch.setenv(env_var, "1")
    rep = _drive(repo, monkeypatch, "hooked", with_fsmatrix=True)
    assert not rep.ok and any("FSMATRIX control:" in ln and needle in ln for ln in rep.lines), "\n".join(rep.lines)


def test_a_release_head_that_still_fails_is_not_rescued_by_the_fsmatrix_build(repo, monkeypatch) -> None:
    rep = _drive(repo, monkeypatch, "changed", with_fsmatrix=True)  # a real code change in the release build
    assert not rep.ok and any("release head differs from base" in ln for ln in rep.lines)


def test_cli_fsmatrix_control_and_the_new_run_flags(repo, monkeypatch, tmp_path: Path, capsys) -> None:
    base = write(tmp_path / "base.elf", es.make_elf(es.base_sections()))
    secs = [es.text(b"\x09" * 8), es.rodata(b"0123456789ab+fsmatrix\0\0\0"), es.data_sec(), es.bss()]
    good = write(
        tmp_path / "fsm.elf",
        es.make_elf(secs, [es.Sym("g_build_id", ".rodata", 0x200000, 22), es.Sym("fsmatrix_run_if_armed", ".text", 0x100000, 4, es.STT_FUNC)]),
    )
    assert rc.main(["control", "--kind", "fsmatrix", base, good]) == 0 and "control passed" in capsys.readouterr().out
    assert rc.main(["control", "--kind", "fsmatrix", base, base]) == 1
    monkeypatch.setenv("FAKE_MAKE_LOG", str(repo["log"]))
    args = ["run", "--repo", str(repo["repo"]), "--base", "base", "--head", "hooked", "--scratch", str(repo["scratch"]), "--build-id", BID, "--make", str(repo["make"])]
    assert rc.main([*args, "--with-fsmatrix", "--lint-dir", "source"]) == 0
    assert "FSMATRIX control:" in capsys.readouterr().out
    assert rc.main([*args, "--project", "../elsewhere"]) == 2 and "--project" in capsys.readouterr().err


def test_the_tool_travels_with_debugprobe_review_m9():
    """the dual-emulator app and the L-app vendor only debugprobe/ at a tag: the release proof must be inside it."""
    assert (ROOT / "debugprobe" / "tools" / "release_compare.py").is_file()
    assert not (ROOT / "tools" / "release_compare.py").exists()
    assert "`debugprobe/tools/release_compare.py`" in (ROOT / "debugprobe" / "INTEGRATION.md").read_text()
    assert "debugprobe/tools/release_compare.py" in (ROOT / "testapp" / "Makefile").read_text()
