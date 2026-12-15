"""B1 lane I1: the init readers (Makefile, RSF, SMDH and .3dsx, the exheader name) on small fake inputs."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.threedsx import make_3dsx, make_smdh
from threeds_mcp.initcmd.binfiles import decode_name, parse_smdh, read_3dsx
from threeds_mcp.initcmd.makefile import expand, parse_makefile, read_makefile
from threeds_mcp.initcmd.model import UNKNOWN_VALUE, InitRefused
from threeds_mcp.initcmd.rsf import parse_rsf, read_rsf, title_id_from_unique

HERE = Path("/proj/my-app")


def mk(text: str):
    return parse_makefile(text, HERE)


# ---- Makefile -------------------------------------------------------------------------------------------------------------
def test_assignments_first_one_wins_and_question_mark() -> None:
    v = mk("TARGET := first\nTARGET := second\nNAME ?= base\nOTHER = a b\n").values
    assert v["TARGET"] == "first" and v["NAME"] == "base" and v["OTHER"] == "a b"


def test_target_notdir_curdir_is_the_folder_name() -> None:
    v = mk("TARGET := $(notdir $(CURDIR))\n").values
    assert expand(v["TARGET"], v) == "my-app"


def test_strip_and_nested_vars() -> None:
    v = mk("A := $(strip   x   y )\nB := $(A)-$(A)\n").values
    assert expand(v["B"], v) == "x y-x y"


def test_unsupported_function_is_unknown_not_a_guess() -> None:
    m = mk("SRC := $(wildcard src/*.c)\nOK := fine\n")
    assert expand(m.values["SRC"], m.values) is UNKNOWN_VALUE
    assert m.unknown == frozenset({"SRC"})


def test_undefined_name_and_cycle_are_unknown() -> None:
    m = mk("A := $(B)\nB := $(A)\nC := $(NOPE)\n")
    assert {"A", "B", "C"} <= m.unknown


def test_depth_cap_is_eight_hops() -> None:
    chain = "".join(f"V{i} := $(V{i + 1})\n" for i in range(1, 8)) + "V8 := x\n"
    v = mk(chain).values
    assert expand("$(V1)", v) == "x"
    v9 = mk("".join(f"V{i} := $(V{i + 1})\n" for i in range(1, 9)) + "V9 := x\n").values
    assert expand("$(V1)", v9) is UNKNOWN_VALUE


def test_conditional_assignment_is_not_used() -> None:
    m = mk("ifeq ($(X),1)\nTARGET := inside\nendif\nOTHER := out\n")
    assert "TARGET" not in m.values and "TARGET" in m.conditional and m.values["OTHER"] == "out"


def test_targets_and_probe_mention_and_defines() -> None:
    m = mk("all: $(TARGET).cia\nbuild-record:\n\t@echo hi\n.PHONY: all\nCFLAGS += -DMCPPROBE\nmakerom -DAPP_NAME=\"My App\" -DUID=0xF3DE8 -o x\n")
    assert "build-record" in m.targets and "all" in m.targets and ".PHONY" not in m.targets
    assert m.mentions_mcpprobe is True
    assert m.defines == {"APP_NAME": "My App", "UID": "0xF3DE8"}


def test_continuation_lines_join() -> None:
    assert mk("LIST := a \\\n  b\n").values["LIST"].split() == ["a", "b"]


def test_read_makefile_refuses_a_directory(tmp_path: Path) -> None:
    with pytest.raises(InitRefused):
        read_makefile(tmp_path, tmp_path)
    (tmp_path / "Makefile").write_text("TARGET := t\n")
    assert read_makefile(tmp_path / "Makefile", tmp_path).values["TARGET"] == "t"


# ---- RSF ------------------------------------------------------------------------------------------------------------------
RSF = """\
BasicInfo:
  Title                   : "My Menu Name"
TitleInfo:
  Category                : Application
  UniqueId                : 0xF3DE7
SystemControlInfo:
  SaveDataSize            : 128K
  CpuSpeed                : 804MHz
AccessControlInfo:
  EnableL2Cache           : true
  CanAccessCore2          : true
"""


def test_rsf_fields() -> None:
    f = parse_rsf(RSF, {})
    assert (f.title, f.category, f.unique_id, f.save_size) == ("My Menu Name", "Application", 0xF3DE7, 128 << 10)
    assert (f.cpu_804, f.l2, f.core2) == (True, True, True) and f.unknown == frozenset()


def test_rsf_absent_category_is_application_and_flags_false() -> None:
    f = parse_rsf("BasicInfo:\n  Title : x\n", {})
    assert f.category == "Application" and (f.cpu_804, f.l2, f.core2) == (False, False, False) and f.unique_id is None


def test_rsf_var_from_a_define_and_unresolved_is_unknown() -> None:
    text = "BasicInfo:\n  Title : $(APP_NAME)\nTitleInfo:\n  UniqueId : $(UID)\n"
    f = parse_rsf(text, {"APP_NAME": "From Define"})
    assert f.title == "From Define" and f.unique_id is None and f.unknown == frozenset({"UniqueId"})
    assert parse_rsf(text, {"UID": "0xF3DE8"}).unique_id == 0xF3DE8


def test_rsf_save_size_units_and_comments() -> None:
    assert parse_rsf("SystemControlInfo:\n  SaveDataSize : 1M # a comment\n", {}).save_size == 1 << 20
    assert parse_rsf("SystemControlInfo:\n  SaveDataSize : 0\n", {}).save_size == 0


def test_title_id_from_unique() -> None:
    assert title_id_from_unique(0xF3DE7) == "000400000F3DE700"
    assert title_id_from_unique(0xF3DE8) == "000400000F3DE800"


def test_read_rsf_refuses_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(InitRefused):
        read_rsf(tmp_path / "nope.rsf", {})


# ---- SMDH and .3dsx ---------------------------------------------------------------------------------------------------------
def test_smdh_parse_and_language_fallback() -> None:
    s = parse_smdh(make_smdh("Short", "Long name", "Pub"))
    assert (s.short_title, s.long_title, s.publisher) == ("Short", "Long name", "Pub")
    assert parse_smdh(make_smdh("Only Jp", lang=0)).short_title == "Only Jp"


def test_smdh_refused_when_bad_or_truncated() -> None:
    with pytest.raises(InitRefused):
        parse_smdh(b"XXXX" + bytes(0x3000))
    with pytest.raises(InitRefused):
        parse_smdh(make_smdh()[:0x1000])


def test_3dsx_with_and_without_smdh(tmp_path: Path) -> None:
    (tmp_path / "a.3dsx").write_bytes(make_3dsx(make_smdh("In Box")))
    assert read_3dsx(tmp_path / "a.3dsx").short_title == "In Box"  # type: ignore[union-attr]
    (tmp_path / "b.3dsx").write_bytes(make_3dsx(None))
    assert read_3dsx(tmp_path / "b.3dsx") is None
    (tmp_path / "c.3dsx").write_bytes(make_3dsx(None, header_size=0x20))
    assert read_3dsx(tmp_path / "c.3dsx") is None


def test_3dsx_truncated_or_not_a_3dsx_refused(tmp_path: Path) -> None:
    good = make_3dsx(make_smdh())
    (tmp_path / "t.3dsx").write_bytes(good[: len(good) - 100])
    with pytest.raises(InitRefused):
        read_3dsx(tmp_path / "t.3dsx")
    (tmp_path / "s.3dsx").write_bytes(good[:0x28])
    with pytest.raises(InitRefused):
        read_3dsx(tmp_path / "s.3dsx")
    (tmp_path / "m.3dsx").write_bytes(b"NOPE" + bytes(0x40))
    with pytest.raises(InitRefused):
        read_3dsx(tmp_path / "m.3dsx")


# ---- the exheader name ----------------------------------------------------------------------------------------------------
def test_decode_name() -> None:
    assert decode_name(b"3DS-MCP ") == "3DS-MCP"
    assert decode_name(b"TESTAPP\0") == "TESTAPP"
    assert decode_name(b"AB\0CD\xc3\0\0") == "AB"  # bytes after the first NUL are not read


@pytest.mark.parametrize("raw", [b"AB\xc3\xa9\0\0\0\0", b"A\x01B\0\0\0\0\0", b"\0\0\0\0\0\0\0\0", b"        "])
def test_decode_name_refuses_non_printable_and_empty(raw: bytes) -> None:
    with pytest.raises(InitRefused):
        decode_name(raw)


KIT_MAKEROM = (
    "APP_TITLE := Kit app\nAPP_UNIQUE_ID := 0xF3DE8\nAPP_SYSTEM_MODE := 64MB\n\n"
    "$(OUTPUT).cia: $(BUILD)\n"
    "\t@$(MAKEROM) -f cia -o $(OUTPUT).cia -target t -exefslogo \\\n"
    "\t\t-elf $(OUTPUT).elf -rsf $(RSF) \\\n"
    "\t\t-DAPP_TITLE=\"$(APP_TITLE)\" \\\n"
    "\t\t-DAPP_UNIQUE_ID=$(APP_UNIQUE_ID) \\\n"
    "\t\t-DAPP_SYSTEM_MODE=$(APP_SYSTEM_MODE) \\\n"
    "\t\t-DAPP_UNKNOWN=$(NOT_DEFINED)\n"
    "\t@echo built\n"
)


def test_tab_indented_makerom_defines_are_read_and_resolved_not_self_referential() -> None:
    m = mk(KIT_MAKEROM)
    assert m.defines == {"APP_TITLE": "Kit app", "APP_UNIQUE_ID": "0xF3DE8", "APP_SYSTEM_MODE": "64MB"}  # the unknown one is left out
    merged = {**m.values, **m.defines}  # what derive.py does
    assert expand("$(APP_UNIQUE_ID)", merged) == "0xF3DE8"
