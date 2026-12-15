"""B1 lane I3: ``find_inputs`` and ``derive`` of ``3ds-mcp init`` on fake projects built in tmp_path (no binary is committed)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from tests.elf_synth import SHF_ALLOC, SHF_WRITE, Sec, Sym, data_sec, make_elf, probe_sections, rodata, text
from tests.fakes.threedsx import make_3dsx, make_smdh
from tests.test_install_cia import build_cia
from threeds_mcp.initcmd.derive import derive, find_inputs, find_repo
from threeds_mcp.initcmd.model import Derived, InitOptions, InitRefused, Note

KFLAGS = 0x1FE << 23
CORE2 = KFLAGS | 1 << 13
OWN_ID = 0x0004000000123500  # tools/r14_fake_ids.txt (UniqueId-shaped: low byte 00)
OWN_ID_HEX = "0004000000123500"
RSF = """BasicInfo:
  Title: {title}
TitleInfo:
  UniqueId: {uid}
  Category: {category}
SystemControlInfo:
  SaveDataSize: {save}
  CpuSpeed: {cpu}
AccessControlInfo:
  EnableL2Cache: {l2}
  CanAccessCore2: {core2}
"""


def rsf_text(title="MYAPP", uid="0x1235", category="Application", save="0K", cpu="268MHz", l2="false", core2="false") -> str:
    return RSF.format(title=title, uid=uid, category=category, save=save, cpu=cpu, l2=l2, core2=core2)


def cia(title_id: int = OWN_ID, *, name: bytes = b"MYAPP\0\0\0", kflags: int | None = KFLAGS, **kw) -> bytes:
    """A built .cia whose exheader holds a kernel-flags descriptor (core 2 clear unless ``kflags`` says), as every real build does."""
    return build_cia(title_id, name=name, kflags=kflags, **kw)


def make_project(root: Path, *, git: str = "dir", sub: str = "app") -> Path:
    """A project folder ``root/<sub>``; ``git`` puts a ``.git`` folder, a ``.git`` file or nothing at ``root``."""
    project = root / sub
    project.mkdir(parents=True, exist_ok=True)
    if git == "dir":
        (root / ".git").mkdir(exist_ok=True)
    elif git == "file":
        (root / ".git").write_text("gitdir: elsewhere\n")
    return project


def elf_bytes(build_id: bytes = b"0123456789ab\0", *, frame: bool = False, extra: list[Sym] | None = None) -> bytes:
    secs = [text(), rodata(build_id.ljust(16, b"\0")), data_sec(b"\0" * 8)]
    syms = [Sym("g_build_id", ".rodata", 0x200000, len(build_id))]
    if frame:
        syms.append(Sym("g_frame", ".data", 0x300000, 4))
    return make_elf(secs, [*syms, *(extra or [])])


def probe_elf(*, with_g: bool = True) -> bytes:
    secs, syms = probe_sections()
    return make_elf(secs, [s for s in syms if with_g or s.name != "g_build_id"])


def write_record(repo: Path, binary: bytes, elf: bytes, elf_name: str, build_id: str, *, elf_hash: str | None = None, bin_hash: str | None = None) -> None:
    doc = {
        "commit": "abcdef0", "dirty": False, "build_id": build_id, "sha256": bin_hash or hashlib.sha256(binary).hexdigest(),
        "elf": elf_name, "elf_sha256": elf_hash or hashlib.sha256(elf).hexdigest(),
    }
    (repo / "build-record.json").write_text(json.dumps(doc))


def run(project: Path, **kw) -> Derived:
    opts = InitOptions(project=project, **kw)
    return derive(find_inputs(opts), opts)


def notes_of(d: Derived, level: str | None = None) -> list[str]:
    return [f"{n.field}: {n.text}" for n in d.notes if level is None or n.level == level]


def has(d: Derived, level: str, needle: str) -> bool:
    return any(needle in line for line in notes_of(d, level))


def cia_project(tmp_path: Path, *, makefile: str | None = "TARGET := myapp\n", rsf: str | None = None, **ncch) -> Path:
    project = make_project(tmp_path)
    (project / "myapp.cia").write_bytes(cia(**ncch))
    if makefile is not None:
        (project / "Makefile").write_text(makefile)
    if rsf is not None:
        (project / "app.rsf").write_text(rsf)
    return project


# ---- the plain .cia, row by row of plan 2.3 ---------------------------------------------------------------------------------
def test_cia_values_come_from_the_built_file(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text()))
    assert (d.kind, d.title_id, d.process_name, d.save_size, d.name, d.title) == ("cia", OWN_ID_HEX, "MYAPP", 0, "app", "myapp")
    assert d.repo == tmp_path.resolve() and d.install_proof == "title_list" and not d.probe and d.logs == ()
    assert d.binary is not None and d.binary.name == "myapp.cia" and not d.kill_safe
    assert not notes_of(d, "warn")


def test_the_built_name_wins_over_app_title_and_says_so(tmp_path: Path) -> None:  # the N2 case
    d = run(cia_project(tmp_path, makefile='TARGET := myapp\nAPP_TITLE = "My Menu Name"\n', name=b"MYAPP\0\0\0"))
    assert d.process_name == "MYAPP" and d.menu_name == "My Menu Name"
    assert has(d, "warn", "APP_TITLE says 'My Menu'") and has(d, "warn", "'MYAPP'")


def test_a_trailing_blank_in_the_built_name_is_cut(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, makefile='TARGET := myapp\nAPP_TITLE := 3DS-MCP kit\n', name=b"3DS-MCP "))
    assert d.process_name == "3DS-MCP" and not has(d, "warn", "APP_TITLE")


def test_rsf_title_differing_warns_and_the_built_name_wins(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text(title="OTHERAPP")))
    assert d.process_name == "MYAPP" and has(d, "warn", "RSF Title says 'OTHERAPP'")


def test_a_process_name_flag_that_differs_is_refused_and_one_that_matches_passes(tmp_path: Path) -> None:
    project = cia_project(tmp_path)
    with pytest.raises(InitRefused) as err:
        run(project, process_name="OTHER")
    assert err.value.field == "process_name"
    assert run(project, process_name="MYAPP").process_name == "MYAPP"


def test_title_id_flag_and_rsf_unique_id_against_the_tmd(tmp_path: Path) -> None:
    project = cia_project(tmp_path, rsf=rsf_text(uid="0x1235"))
    assert run(project, title_id=OWN_ID_HEX.lower()).title_id == OWN_ID_HEX
    with pytest.raises(InitRefused, match="differs from the built"):
        run(project, title_id="0004000000AABBCC")
    (project / "app.rsf").write_text(rsf_text(uid="0x12345"))
    with pytest.raises(InitRefused, match="was not built from this RSF"):
        run(project)


def test_an_unknown_unique_id_is_info_and_the_tmd_id_wins(tmp_path: Path) -> None:  # B-1
    d = run(cia_project(tmp_path, rsf=rsf_text(uid="$(APP_UID)")))
    assert d.title_id == OWN_ID_HEX and has(d, "info", "UniqueId could not be worked out")


def test_a_makerom_define_resolves_the_rsf_value(tmp_path: Path) -> None:
    mk = "TARGET := myapp\nAPP_UID := 0x99999\nflags := -DAPP_UID=0x1235\n"
    d = run(cia_project(tmp_path, makefile=mk, rsf=rsf_text(uid="$(APP_UID)")))
    assert d.title_id == OWN_ID_HEX and not has(d, "info", "UniqueId")  # the -D define went ahead of the Makefile value


def test_save_size_notes(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text(save="128K"), save_size=0x20000))
    assert d.save_size == 0x20000 and has(d, "warn", "save size 0") and not has(d, "warn", "SaveDataSize differs")
    d = run(cia_project(tmp_path / "two", rsf=rsf_text(save="64K"), save_size=0x20000))
    assert has(d, "warn", "SaveDataSize differs")


@pytest.mark.parametrize("category", ["Application", "SystemApplication"])
def test_category_must_be_application(tmp_path: Path, category: str) -> None:
    project = cia_project(tmp_path, rsf=rsf_text(category=category))
    if category == "Application":
        assert run(project).kind == "cia"
    else:
        with pytest.raises(InitRefused) as err:
            run(project)
        assert err.value.field == "category"


def test_a_missing_category_means_application(tmp_path: Path) -> None:
    text_ = rsf_text().replace("  Category: Application\n", "")
    assert run(cia_project(tmp_path, rsf=text_)).kind == "cia"


def test_identity_refusals(tmp_path: Path) -> None:
    for sub, kw, field in (
        ("b", {"name": b"menu\0\0\0\0"}, "process_name"),  # never-attach
        ("c", {"name": b"0MCPTEST"}, "process_name"),  # the test app's name
        ("d", {"title_id": 0x000400000F3DE700}, "process_name"),  # the test app's id
    ):
        root = tmp_path / sub
        project = make_project(root)
        (project / "x.cia").write_bytes(build_cia(kw.get("title_id", OWN_ID), name=kw.get("name", b"MYAPP\0\0\0")))
        with pytest.raises(InitRefused) as err:
            run(project)
        assert err.value.field == field, sub


def test_a_non_ascii_name_byte_and_an_encrypted_cia_are_refused(tmp_path: Path) -> None:
    with pytest.raises(InitRefused, match="outside printable ASCII"):
        run(cia_project(tmp_path / "a", name=b"MY\xc3APP\0\0"))
    project = make_project(tmp_path / "b")
    (project / "x.cia").write_bytes(cia(encrypted=True))
    with pytest.raises(InitRefused, match="CIA_ENCRYPTED"):
        run(project)


# ---- kinds and the core-2 bit -----------------------------------------------------------------------------------------------
def test_core2_in_the_build_makes_it_two_core(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text(core2="true", cpu="804MHz", l2="true"), kflags=CORE2, flag1=3))
    assert d.kind == "two-core" and not notes_of(d, "warn")


def test_core2_in_the_rsf_but_not_the_build_warns_and_the_build_wins(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text(core2="true"), kflags=KFLAGS))
    assert d.kind == "cia" and has(d, "warn", "RSF and build disagree on core 2")


def test_core2_in_the_build_but_not_the_rsf_warns_and_the_build_wins(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text(core2="false"), kflags=CORE2, flag1=3))
    assert d.kind == "two-core" and has(d, "warn", "RSF and build disagree on core 2")


def test_core2_without_804_or_l2_is_info_and_rsf_speed_disagreement_warns(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text(core2="true", cpu="804MHz"), kflags=CORE2, flag1=0))
    assert d.kind == "two-core" and has(d, "info", "804 MHz or L2 is clear") and has(d, "warn", "CpuSpeed and the build disagree")


def test_an_unreadable_core2_bit_falls_back_to_the_rsf_with_a_warning(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, rsf=rsf_text(core2="true"), kflags=None))  # no kernel-flags descriptor in the build: core2 is None
    assert d.kind == "two-core" and has(d, "warn", "could not be read")


def test_the_kind_flag_overrides_and_warns(tmp_path: Path) -> None:
    assert has(run(cia_project(tmp_path / "a"), kind="two-core"), "warn", "no core-2 bit")
    assert has(run(cia_project(tmp_path / "b", kflags=CORE2, flag1=3), kind="cia"), "info", "writes a plain app")


# ---- finding files ----------------------------------------------------------------------------------------------------------
def test_the_scaffold_target_resolves_to_the_folder_name(tmp_path: Path) -> None:
    project = make_project(tmp_path, sub="sample")
    (project / "Makefile").write_text("TARGET := $(notdir $(CURDIR))\n")
    (project / "sample.cia").write_bytes(cia())
    (project / "other.cia").write_bytes(cia())  # would be a glob clash if TARGET were unread
    d = run(project)
    assert d.binary is not None and d.binary.name == "sample.cia" and d.title == "sample"


def test_an_unknown_target_globs_one_file_and_says_so(tmp_path: Path) -> None:
    d = run(cia_project(tmp_path, makefile="TARGET := $(shell basename x)\n"))
    assert d.binary is not None and d.binary.name == "myapp.cia"
    assert has(d, "info", "TARGET could not be worked out") and has(d, "info", "found by glob")
    assert d.title == "app"  # an unknown TARGET gives the manifest name


def test_two_candidates_of_a_kind_are_refused(tmp_path: Path) -> None:
    project = cia_project(tmp_path, makefile=None)
    (project / "second.cia").write_bytes(cia())
    with pytest.raises(InitRefused, match="2 .*cia files"):
        run(project)
    assert run(project, cia=project / "second.cia").binary == project / "second.cia"


def test_no_built_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InitRefused, match="no built"):
        run(make_project(tmp_path))


def test_a_project_below_a_git_dir_or_file_reads_the_record_and_elf_from_the_repo(tmp_path: Path) -> None:  # M-2
    for git in ("dir", "file"):
        root = tmp_path / git
        project = make_project(root, git=git, sub="deep/er/app")
        built = cia()
        elf = elf_bytes()
        (project / "app.cia").write_bytes(built)
        (project / "Makefile").write_text("TARGET := app\n")
        (root / "out").mkdir()
        (root / "out" / "app.elf").write_bytes(elf)
        write_record(root, built, elf, "out/app.elf", "0123456789ab")
        d = run(project)
        assert d.repo == root.resolve() and has(d, "info", "repo differs from project")
        assert [s.name for s in d.symbols] == ["g_build_id"] and d.build_id == "0123456789ab"
        assert not notes_of(d, "warn")


def test_find_repo_walks_up_to_the_first_git_entry(tmp_path: Path) -> None:
    project = make_project(tmp_path, sub="a/b")
    assert find_repo(project) == tmp_path.resolve()
    (project / ".git").write_text("gitdir: x\n")  # a nearer .git file wins
    assert find_repo(project) == project.resolve()


def test_no_git_tree_makes_the_project_the_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    project = cia_project(tmp_path, makefile=None)
    monkeypatch.setattr("threeds_mcp.initcmd.derive.find_repo", lambda _p: None)
    d = run(project)
    assert d.repo == project.resolve() and has(d, "info", "not in a git tree")


# ---- the record, the ELF and the proof -------------------------------------------------------------------------------------
def test_a_stale_record_and_a_build_id_mismatch_warn(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    built, elf = cia(), elf_bytes()
    (project / "app.cia").write_bytes(built)
    (project / "app.elf").write_bytes(elf)
    write_record(tmp_path, built, elf, "app/app.elf", "ffffffffffff", elf_hash="1" * 64, bin_hash="2" * 64)
    d = run(project)
    assert has(d, "warn", "sha256 differs from the built file") and has(d, "warn", "elf_sha256 differs")
    assert has(d, "warn", "a send would be refused")


def test_a_clean_record_gives_no_warning_and_a_missing_one_is_info(tmp_path: Path) -> None:
    project = cia_project(tmp_path)
    assert has(run(project), "info", "no usable build-record.json")


def test_the_elf_flag_loses_to_the_record_with_a_warning(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    built, elf = cia(), elf_bytes()
    (project / "app.cia").write_bytes(built)
    (project / "a.elf").write_bytes(elf)
    (project / "b.elf").write_bytes(elf_bytes(b"other\0"))
    write_record(tmp_path, built, elf, "app/a.elf", "0123456789ab")
    d = run(project, elf=project / "b.elf")
    assert has(d, "warn", "--elf names another file") and d.build_id == "0123456789ab"


def test_frame_symbol_and_proof_default_to_the_title_list(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia())
    (project / "app.elf").write_bytes(elf_bytes(frame=True))
    d = run(project)
    assert {s.name: s.type for s in d.symbols} == {"g_build_id": "char[13]", "g_frame": "u32"}
    assert d.frame_symbol == "g_frame" and d.build_id_symbol == "" and d.install_proof == "title_list" and d.logs == ()
    assert all(s.address in (0x200000, 0x300000) for s in d.symbols)  # ELF addresses, not runtime ones


def test_a_boot_log_flag_gives_the_build_id_proof(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia())
    (project / "app.elf").write_bytes(elf_bytes())
    d = run(project, boot_log="sdmc:/3ds-mcp/app/boot.txt")
    assert d.install_proof == "build_id" and d.logs == ("sdmc:/3ds-mcp/app/boot.txt",) and d.build_id_symbol == "g_build_id"
    assert has(d, "info", "reads the boot log")


def test_a_boot_log_without_a_build_id_symbol_is_refused(tmp_path: Path) -> None:
    project = cia_project(tmp_path)
    with pytest.raises(InitRefused, match="no build id symbol"):
        run(project, boot_log="sdmc:/3ds-mcp/app/boot.txt")
    with pytest.raises(InitRefused) as err:
        run(project, boot_log="not a path")
    assert err.value.field == "boot_log"


def test_a_probe_without_g_build_id_uses_the_probe_build_id_and_boot_path(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia())
    (project / "app.elf").write_bytes(probe_elf(with_g=False))
    d = run(project)
    assert d.probe and d.probe_boot == "sdmc:/3ds-mcp/probe/MYAPP/boot.txt" and d.install_proof == "build_id"
    assert d.build_id_symbol == "mcpprobe_build_id" and [s.name for s in d.symbols] == ["mcpprobe_build_id"] and d.logs == ()


def test_a_probe_with_g_build_id_keeps_the_title_list_proof(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia())
    (project / "app.elf").write_bytes(probe_elf())
    d = run(project)
    assert d.probe and d.probe_boot == "" and d.install_proof == "title_list" and [s.name for s in d.symbols] == ["g_build_id"]


def test_a_probe_with_a_space_in_the_process_name_is_refused(tmp_path: Path) -> None:  # m-1
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia(name=b"MY APP\0\0"))
    (project / "app.elf").write_bytes(probe_elf())
    with pytest.raises(InitRefused, match="without spaces") as err:
        run(project)
    assert err.value.field == "process_name"
    (project / "app.elf").write_bytes(elf_bytes())  # no probe: the same name is fine
    assert run(project).process_name == "MY APP"


def test_a_stripped_elf_warns_and_gives_no_symbols(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia())
    (project / "app.elf").write_bytes(make_elf([text()], strip_symbols=True))
    d = run(project)
    assert d.symbols == () and has(d, "warn", "no readable symbol table")


def test_an_unplaced_symbol_is_left_out(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia())
    secs = [text(), Sec(".data", b"\0" * 4, 0x300000, flags=SHF_ALLOC | SHF_WRITE)]
    (project / "app.elf").write_bytes(make_elf(secs, [Sym("g_build_id", ".data", 0x300000, 64)]))  # 64 bytes in a 4-byte section
    assert run(project).symbols == ()


def test_duplicate_symbols_warn_once_and_only_for_names_init_reads(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.cia").write_bytes(cia())
    dupes = [Sym("g_frame", ".data", 0x300000, 4), Sym("g_frame", ".data", 0x300004, 4),
             Sym("static_helper", ".data", 0x300000, 4), Sym("static_helper", ".data", 0x300004, 4)]  # fmt: skip
    (project / "app.elf").write_bytes(elf_bytes(extra=dupes))
    d = run(project)
    texts = [n.text for n in d.notes if n.level == "warn" and n.field == "symbols"]
    assert texts == ["symbol g_frame appears twice with different values; left out"]


# ---- plugin target (M-5) ----------------------------------------------------------------------------------------------------
def test_plugin_target_from_a_cia_reads_nothing_of_the_project(tmp_path: Path) -> None:
    project = make_project(tmp_path)
    (project / "app.elf").write_bytes(elf_bytes(frame=True))
    (project / "Makefile").write_text("TARGET := app\n")
    target = tmp_path / "game.cia"
    target.write_bytes(build_cia(0x0004000000123500, name=b"PLGTARGT"))
    d = run(project, kind="plugin-target", target_cia=target)
    assert (d.kind, d.title_id, d.process_name, d.title, d.save_size, d.install_proof) == ("plugin-target", "0004000000123500", "PLGTARGT", "app", 0, "title_list")
    assert d.symbols == () and d.repo is None and d.logs == () and not d.probe and d.binary is None and d.build_id_symbol == ""


def test_plugin_target_from_two_flags_and_its_refusals(tmp_path: Path) -> None:
    project = tmp_path / "plug"
    project.mkdir()
    d = run(project, kind="plugin-target", title_id="0004000000123500", process_name="PLGTARGT")
    assert d.title_id == "0004000000123500" and d.process_name == "PLGTARGT"
    for kw in ({}, {"title_id": "0004000000123500"}, {"process_name": "PLGTARGT"}):
        with pytest.raises(InitRefused, match="plugin target needs"):
            run(project, kind="plugin-target", **kw)
    target = tmp_path / "game.cia"
    target.write_bytes(build_cia(0x0004000000123500, name=b"PLGTARGT"))
    with pytest.raises(InitRefused, match="differs from the --target-cia's title id"):
        run(project, kind="plugin-target", target_cia=target, title_id="0004000000AABBCC")
    with pytest.raises(InitRefused, match="differs from the --target-cia's process name"):
        run(project, kind="plugin-target", target_cia=target, process_name="OTHER")
    with pytest.raises(InitRefused) as err:
        run(project, kind="plugin-target", title_id="0004000000123500", process_name="fs")
    assert err.value.field == "process_name"


# ---- .3dsx ------------------------------------------------------------------------------------------------------------------
def threedsx_project(tmp_path: Path, *, rsf: str | None = None, makefile: str = "TARGET := hello\n", smdh: bytes | None = None) -> Path:
    project = make_project(tmp_path)
    (project / "hello.3dsx").write_bytes(make_3dsx(smdh if smdh is not None else make_smdh("Hello Menu")))
    (project / "Makefile").write_text(makefile)
    if rsf is not None:
        (project / "app.rsf").write_text(rsf)
    return project


def test_a_3dsx_needs_a_title_id_and_names_itself_from_target(tmp_path: Path) -> None:
    project = threedsx_project(tmp_path)
    with pytest.raises(InitRefused, match="--title-id") as err:
        run(project)
    assert err.value.field == "title_id"
    d = run(project, title_id=OWN_ID_HEX)
    assert (d.kind, d.process_name, d.menu_name, d.save_size, d.install_proof, d.logs) == ("3dsx", "hello", "Hello Menu", 0, None, ())
    assert has(d, "info", "a name only") and not has(d, "info", "no recipe step runs a .3dsx")


def test_a_3dsx_takes_its_id_from_the_rsf_and_refuses_a_clash(tmp_path: Path) -> None:
    project = threedsx_project(tmp_path, rsf=rsf_text())
    assert run(project).title_id == OWN_ID_HEX
    with pytest.raises(InitRefused, match="differs from the RSF"):
        run(project, title_id="0004000000AABBCC")


def test_a_3dsx_title_id_must_be_an_ordinary_application(tmp_path: Path) -> None:
    with pytest.raises(InitRefused) as err:
        run(threedsx_project(tmp_path), title_id="0004001000021000")
    assert err.value.field == "title_id"
    with pytest.raises(InitRefused, match="16 hex digits"):
        run(threedsx_project(tmp_path / "b"), title_id="xyz")


def test_a_3dsx_process_name_flag_wins(tmp_path: Path) -> None:
    assert run(threedsx_project(tmp_path), title_id=OWN_ID_HEX, process_name="MYHELLO").process_name == "MYHELLO"


def test_a_probe_in_a_3dsx_elf_is_info_and_writes_no_probe(tmp_path: Path) -> None:
    project = threedsx_project(tmp_path)
    (project / "hello.elf").write_bytes(probe_elf())
    d = run(project, title_id=OWN_ID_HEX)
    assert not d.probe and d.probe_boot == "" and d.install_proof is None and has(d, "info", "host title's")
    assert [s.name for s in d.symbols] == ["g_build_id"]


def test_a_3dsx_with_a_hostile_smdh_title_is_carried_raw_for_render_to_escape(tmp_path: Path) -> None:
    d = run(threedsx_project(tmp_path, smdh=make_smdh('Bad"\nkill_safe = true')), title_id=OWN_ID_HEX)
    assert d.menu_name == 'Bad"\nkill_safe = true'  # render's comment() owns the escaping (m-2)


def test_kind_flag_picks_between_a_cia_and_a_3dsx(tmp_path: Path) -> None:
    project = cia_project(tmp_path)
    (project / "myapp.3dsx").write_bytes(make_3dsx())
    d = run(project)
    assert d.kind == "cia" and has(d, "info", "a .3dsx was also found")
    assert run(project, kind="3dsx", title_id=OWN_ID_HEX).kind == "3dsx"


# ---- names and hygiene ------------------------------------------------------------------------------------------------------
def test_default_name_is_the_slugged_folder_and_a_bad_one_is_refused(tmp_path: Path) -> None:
    project = make_project(tmp_path, sub="My Cool_App")
    (project / "x.cia").write_bytes(cia())
    assert run(project).name == "my-cool_app"
    assert run(project, name="chosen").name == "chosen"
    bad = make_project(tmp_path / "b", sub="_hidden")
    (bad / "x.cia").write_bytes(cia())
    with pytest.raises(InitRefused) as err:
        run(bad)
    assert err.value.field == "name"


def test_kill_safe_and_build_record_target_pass_through(tmp_path: Path) -> None:
    project = cia_project(tmp_path, makefile="TARGET := myapp\nbuild-record: $(TARGET).cia\n\t@true\n")
    d = run(project, kill_safe=True)
    assert d.kill_safe and d.has_build_record_target
    assert not run(cia_project(tmp_path / "n")).has_build_record_target


def test_notes_never_hold_an_absolute_folder_or_curdir(tmp_path: Path) -> None:
    project = make_project(tmp_path / "deep", sub="app")
    built, elf = cia(), elf_bytes()
    (project / "app.cia").write_bytes(built)
    (project / "app.elf").write_bytes(elf)
    (project / "Makefile").write_text("TARGET := $(notdir $(CURDIR))\nAPP_TITLE := $(CURDIR)/x\nRSF := $(shell echo)\n")
    write_record(tmp_path / "deep", built, elf, "app/app.elf", "ffffffffffff", bin_hash="3" * 64)
    d = run(project)
    assert d.notes and all(isinstance(n, Note) for n in d.notes)
    built = "\n".join(notes_of(d))
    assert str(tmp_path) not in built and "/private" not in built and "/Users" not in built


def test_a_project_that_is_not_a_folder_is_refused(tmp_path: Path) -> None:
    with pytest.raises(InitRefused) as err:
        run(tmp_path / "missing")
    assert err.value.field == "project"


def test_a_repo_folder_with_a_non_ascii_letter_is_refused_before_the_manifest(tmp_path: Path) -> None:
    project = make_project(tmp_path / "Projets-é", sub="app")
    (project / "myapp.cia").write_bytes(cia())
    (project / "Makefile").write_text("TARGET := myapp\n")
    with pytest.raises(InitRefused) as err:
        run(project)
    assert err.value.field == "repo" and str(tmp_path) not in err.value.text


def test_a_repo_folder_path_over_256_characters_is_refused(tmp_path: Path) -> None:
    root = tmp_path
    while len(str(root)) <= 260:
        root = root / ("d" * 60)
    project = make_project(root, sub="app")
    (project / "myapp.cia").write_bytes(cia())
    (project / "Makefile").write_text("TARGET := myapp\n")
    with pytest.raises(InitRefused) as err:
        run(project)
    assert err.value.field == "repo"
