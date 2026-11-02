"""Lane T: the PM0 matrix core (testapp/fsmatrix/core) is pure C and is host-tested here: the real table is held to the
no-corruption rule (plan v3 section 11, review 2 B3), the checker is attacked with mutated and random cells, and the CSV
text is pinned. The libctru side (testapp/fsmatrix/ctr) cannot be built in the cloud; its [Mac] gates are in HANDOFF."""

from __future__ import annotations

import csv
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FSM = ROOT / "testapp" / "fsmatrix"
CORE = FSM / "core"
GOLDEN = FSM / "golden"
CSV_MD = FSM / "CSV.md"
STUBS = ROOT / "tests" / "ctr_stubs"
DEBUGPROBE_INCLUDE = ROOT.parent / "3DS-MCP-p3-D" / "debugprobe" / "include"
needs_cc = pytest.mark.skipif(shutil.which("cc") is None or shutil.which("make") is None, reason="needs cc and make")


@needs_cc
def test_the_host_test_passes(tmp_path: Path) -> None:
    out = tmp_path / "bin" / "test_fsmatrix_core"
    result = subprocess.run(
        ["make", "-C", str(CORE), "test", f"OUT={out}"], capture_output=True, text=True, timeout=300
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert " failed" in result.stdout and ", 0 failed" in result.stdout
    assert "golden: 6 files match" in result.stdout  # the formatter and the engine reproduce every golden CSV


@needs_cc
@pytest.mark.parametrize("std", ["c99", "c11"])
def test_the_core_alone_compiles_clean_in_c99_and_c11(std: str, tmp_path: Path) -> None:
    obj = tmp_path / "core.o"
    result = subprocess.run(
        ["cc", f"-std={std}", "-pedantic", "-Wall", "-Wextra", "-Werror", "-c", str(CORE / "fsmatrix_core.c"), "-o", str(obj)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr


def test_the_core_includes_only_stdint_and_stddef() -> None:
    for name in ("fsmatrix_core.c", "fsmatrix_core.h"):
        includes = [ln.strip() for ln in (CORE / name).read_text().splitlines() if ln.lstrip().startswith("#include")]
        assert all(inc in ('#include <stddef.h>', '#include <stdint.h>', '#include "fsmatrix_core.h"') for inc in includes), includes


@needs_cc
@pytest.mark.parametrize("std", ["c99", "c11"])
def test_the_host_test_compiles_clean_in_c99_and_c11_and_passes(std: str, tmp_path: Path) -> None:
    exe = tmp_path / "t"
    build = subprocess.run(
        ["cc", f"-std={std}", "-pedantic", "-Wall", "-Wextra", "-Werror", "-O1", str(CORE / "test_fsmatrix_core.c"),
         str(CORE / "fsmatrix_core.c"), "-I", str(CORE), "-o", str(exe)],
        capture_output=True, text=True,
    )
    assert build.returncode == 0, build.stderr
    run = subprocess.run([str(exe), str(GOLDEN)], capture_output=True, text=True, timeout=300)
    assert run.returncode == 0 and ", 0 failed" in run.stdout and "golden: 6 files match" in run.stdout, run.stdout


@needs_cc
def test_the_ctr_side_compiles_against_the_hand_written_stubs_with_werror(tmp_path: Path) -> None:
    """Not libctru: tests/ctr_stubs/3ds.h is written from memory. It catches typos and unused code; the [Mac] gate (the real
    headers, -Werror) is the proof."""
    result = subprocess.run(
        ["cc", "-std=gnu99", "-O2", "-Wall", "-Wextra", "-Werror", "-c", "-I", str(STUBS), "-I", str(CORE),
         str(FSM / "ctr" / "fsmatrix_ctr.c"), "-o", str(tmp_path / "ctr.o")],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


@needs_cc
def test_the_matrix_only_hooks_header_turns_main_hooks_on_and_compiles_clean(tmp_path: Path) -> None:
    src = tmp_path / "hook.c"
    src.write_text(
        "int main(void) { int n = 2, ev[2] = {0, 1}, g = 3;\n"
        "  MCPPROBE(testapp_probe_matrix();)\n"
        "  MCPPROBE(for (int pi = 0; pi < n; pi++) { testapp_probe_edge(\"x\", ev[pi], g); })\n  return 0; }\n"
    )
    result = subprocess.run(
        ["cc", "-std=gnu99", "-fsyntax-only", "-Wall", "-Wextra", "-Werror", "-D", "MCPPROBE(...)=", "-D", "MCPPROBE_DECL(...)=",
         "-include", str(FSM / "ctr" / "testapp_fsmatrix.h"), "-I", str(FSM / "ctr"), "-I", str(CORE), str(src)],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


@needs_cc
@pytest.mark.skipif(not (DEBUGPROBE_INCLUDE / "mcpprobe.h").is_file(), reason="lane D's debugprobe is not beside this tree")
def test_the_probe_glue_compiles_against_lane_ds_real_header() -> None:
    result = subprocess.run(
        ["cc", "-std=gnu99", "-fsyntax-only", "-Wall", "-Wextra", "-Werror", "-I", str(FSM / "probe"), "-I", str(FSM / "ctr"),
         "-I", str(DEBUGPROBE_INCLUDE), str(FSM / "probe" / "testapp_probe.c")],
        capture_output=True, text=True,
    )
    assert result.returncode == 0, result.stderr


# ---- the CSV contract (CSV.md) and the golden files lane R must parse -------------------------------------------------

HEADER = "cell,mode,step,op,rc,val,outcome"
GOLDENS = {
    "fsmatrix-clean.csv": "pass",
    "fsmatrix-stop.csv": "stop_unexpected",
    "fsmatrix-stop-close.csv": "stop_close",
    "fsmatrix-stop-mode.csv": "stop_mode",
    "fsmatrix-stop-dir.csv": "stop_dir_refused",
    "fsmatrix-stop-size.csv": "stop_size",
}
MODES = {"same", "two_archives", "session2"}
STEP_OUTCOMES = {"ok", "fail", "skip", "unexpected", "close_failed"}
VERIFY_OUTCOMES = {"ok", "missing", "present", "size", "size_unreadable", "read_failed", "content", "close_failed"}
VERDICTS = {"none", "allowed", "refused"}
STOPS = {"stop_unexpected", "stop_size", "stop_dir_refused", "stop_arm", "stop_csv", "stop_close", "stop_mode"}
OPS = {
    "begin", "mode", "setup", "sum", "end", "verify", "final", "svc_close", "stat_dir", "open_r", "open_w", "read", "write",
    "close", "create", "delete", "rename", "dir_open", "dir_read1", "dir_drain", "dir_close", "stat_folder", "stat_missing",
}


def read_rows(path: Path) -> list[dict[str, str]]:
    """What lane R's parser must do: the header, then one dict per line; every field checked against the contract."""
    text = path.read_text()
    assert text.startswith(HEADER + "\n") and text.endswith("\n")
    rows = list(csv.DictReader(text.splitlines()))
    for row in rows:
        assert None not in row and None not in row.values(), row  # no row has too many or too few columns
        assert re.fullmatch(r"[a-z0-9_]+", row["cell"]) and row["op"] in OPS, row
        assert row["mode"] in MODES and re.fullmatch(r"-?\d+", row["step"]), row
        assert re.fullmatch(r"0x[0-9a-f]{8}", row["rc"]) and re.fullmatch(r"\d+", row["val"]), row
    return rows


def verdict_of_run(rows: list[dict[str, str]]) -> str:
    """The end row's outcome, or "hang" when there is none (the reference reading of CSV.md for lane R)."""
    ends = [r for r in rows if r["cell"] == "matrix" and r["op"] == "end"]
    return ends[0]["outcome"] if len(ends) == 1 and rows[-1] is ends[0] else "hang"


@pytest.mark.parametrize("name,end", sorted(GOLDENS.items()))
def test_each_golden_file_follows_the_contract(name: str, end: str) -> None:
    rows = read_rows(GOLDEN / name)
    assert rows[0]["cell"] == "matrix" and rows[0]["op"] == "begin" and rows[0]["outcome"] == "armed" and rows[0]["val"] == "30"
    assert verdict_of_run(rows) == end
    begins: dict[tuple[str, str], int] = {}
    sums: dict[tuple[str, str], str] = {}
    for r in rows:
        key = (r["cell"], r["mode"])
        if r["cell"] == "matrix":
            assert r["step"] == "-1" and r["mode"] == "same" and r["op"] in {"begin", "end", "mode"}
            continue
        step = int(r["step"])
        assert step >= -3
        if r["op"] == "begin":
            assert key not in begins and r["step"] == "-1" and r["outcome"] == "start"
            begins[key] = len(begins)
        elif r["op"] == "sum":
            assert key in begins and key not in sums and r["step"] == "-1"
            assert r["outcome"] in VERDICTS | STOPS
            sums[key] = r["outcome"]
        elif r["op"] in {"verify", "final"}:
            assert step == -2 and r["outcome"] in VERIFY_OUTCOMES
        elif r["op"] in {"mode", "setup"}:
            assert step == -1
        elif r["op"] in {"svc_close", "stat_dir"}:
            assert r["outcome"] in {"ok", "fail"}
        else:
            assert (step >= 0 or step == -3) and r["outcome"] in STEP_OUTCOMES
    assert set(sums) <= set(begins) and len(sums) == len(begins)  # no hang: every begin has its sum
    kinds = {c: ("dir" if c.startswith("d_") else "file") for c, _ in begins}
    assert all(c.startswith(("f_", "d_")) for c in kinds)


def test_the_clean_golden_holds_a_refusal_an_allowed_and_a_stat_with_both_codes() -> None:
    rows = read_rows(GOLDEN / "fsmatrix-clean.csv")
    sums = {(r["cell"], r["mode"]): r["outcome"] for r in rows if r["op"] == "sum"}
    assert len(sums) == 30 and sums[("f_rw_while", "same")] == "allowed" and sums[("f_rw_while", "session2")] == "refused"
    assert sums[("f_del_open_ro", "same")] == "refused" and sums[("d_stat_while_list", "session2")] == "allowed"
    assert any(r["op"] == "stat_dir" and r["outcome"] == "fail" for r in rows)
    assert {r["op"] for r in rows if r["step"] == "-2"} == {"verify", "final"}
    assert sum(1 for r in rows if r["op"] == "final") == sum(1 for r in rows if r["op"] == "verify")


def test_the_close_golden_records_both_codes_and_nothing_after_the_stop() -> None:
    rows = read_rows(GOLDEN / "fsmatrix-stop-close.csv")
    i = next(k for k, r in enumerate(rows) if r["outcome"] == "close_failed")
    assert rows[i]["rc"] == "0xdead0005" and rows[i + 1]["op"] == "svc_close" and rows[i + 1]["rc"] == "0xdead0006"
    assert [r["op"] for r in rows[i + 2 :]] == ["sum", "end"]  # no verify, no final, no later cell
    assert not any(r["op"] == "final" for r in rows)


def test_a_truncated_run_reads_as_a_hang() -> None:
    rows = read_rows(GOLDEN / "fsmatrix-clean.csv")
    cut = next(k for k, r in enumerate(rows) if r["cell"] == "f_ww_second" and r["op"] == "begin")
    assert verdict_of_run(rows[: cut + 1]) == "hang" and rows[cut]["outcome"] == "start"  # the begin row is the last line
    assert verdict_of_run(rows[:-1]) == "hang"  # every begin matched, the end row missing: final pass or clean-up


def test_the_spec_names_every_outcome_the_engine_can_write() -> None:
    spec = CSV_MD.read_text()
    c_source = (CORE / "fsmatrix_core.c").read_text()
    names = re.search(r"names\[FSMATRIX_RESULT__COUNT\] = \{(.*?)\};", c_source, re.S)
    assert names is not None
    results = set(re.findall(r'"([a-z_]+)"', names.group(1)))
    assert results == {"pass"} | STOPS  # a new result needs a line in this test and in CSV.md
    for word in sorted(STOPS | VERDICTS | VERIFY_OUTCOMES | STEP_OUTCOMES | OPS | {"pass", "armed", "start", "open_failed", "create_failed"}):
        assert f"`{word}`" in spec or re.search(rf"\b{word}\b", spec), word
    for path in ("sdmc:/3ds-mcp/testapp/fsmatrix.csv", "fsmatrix.csv.prev", "arm.txt", "stop.txt", HEADER):
        assert path in spec, path
    assert "`f_`" in spec and "`d_`" in spec and "hang" in spec and "session2" in spec
