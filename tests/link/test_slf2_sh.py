"""LF-CLOSE-FIX2 F: the sitting script starts row CREF (C1) with the build number the caller gives."""
from __future__ import annotations

import os
import subprocess
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "probe" / "scripts" / "slf2.sh"


def dry(tmp_path, *args, build=None):
    env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(tmp_path), "SLF2_ELF": str(tmp_path / "none.elf")}
    env.pop("SLF2_CLOSE_BUILD", None)
    if build is not None:
        env["SLF2_CLOSE_BUILD"] = build
    return subprocess.run(["sh", str(SCRIPT), "--dry-run", *args], env=env, capture_output=True, text=True, check=False)


def test_cref_is_a_known_row_and_passes_the_callers_build_number(tmp_path):
    out = dry(tmp_path, "CREF", build="651")
    assert out.returncode == 0 and "--row CREF" in out.stdout and "--close-refuse-build 651" in out.stdout, out
    assert "--sym" not in out.stdout   # CREF reads no console symbol


def test_the_build_number_is_never_a_constant_in_the_script(tmp_path):
    first, second = dry(tmp_path, "CREF", build="651"), dry(tmp_path, "CREF", build="777")
    assert "--close-refuse-build 777" in second.stdout and "--close-refuse-build 651" not in second.stdout and first.returncode == 0


def test_cref_without_a_number_or_with_a_bad_one_exits_2(tmp_path):
    for build in (None, "", "64x", "-1"):
        out = dry(tmp_path, "CREF", build=build)
        assert out.returncode == 2 and "SLF2_CLOSE_BUILD" in out.stderr, (build, out)


def test_the_script_names_only_the_launch_build():
    text = SCRIPT.read_text()
    assert "LAUNCH build" in text and "release build has no launch" in text and "645" not in text


import pytest  # noqa: E402


def dry_without_elf(tmp_path, row, *more):
    env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(tmp_path), "SLF2_CLOSE_BUILD": "651"}
    env.pop("SLF2_ELF", None)
    return subprocess.run(["sh", str(SCRIPT), "--dry-run", row, *more], env=env, capture_output=True, text=True, check=False)


@pytest.mark.parametrize("row", ["R2", "R2b", "R4", "R5", "R6", "R8", "R9", "R10"])
def test_a_row_that_needs_a_symbol_has_no_default_elf_and_exits_2_naming_the_variable(tmp_path, row):
    """m3/e: a wrong default gives an address of another app, which is worse than none. A dry run refuses too."""
    out = dry_without_elf(tmp_path, row)
    assert out.returncode == 2 and "SLF2_ELF" in out.stderr and row in out.stderr, out
    assert "--sym" not in out.stdout and "sit-combo" not in out.stderr + out.stdout


@pytest.mark.parametrize("row", ["CREF", "R3b", "R7", "DBGFAIL", "T0"])
def test_a_row_without_a_symbol_never_needs_the_variable(tmp_path, row):
    assert dry_without_elf(tmp_path, row).returncode == 0


def test_a_path_that_does_not_exist_behaves_as_before(tmp_path):
    out = dry(tmp_path, "R2")  # SLF2_ELF is a path with no file: a dry run prints the placeholder
    assert out.returncode == 0 and "g_frame=<from" in out.stdout
    env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(tmp_path), "SLF2_ELF": str(tmp_path / "none.elf")}
    real = subprocess.run(["sh", str(SCRIPT), "R2"], env=env, capture_output=True, text=True, check=False)
    assert real.returncode == 1 and "set SLF2_ELF" in real.stderr
