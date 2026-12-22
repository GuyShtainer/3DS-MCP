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
    assert "--close-refuse-build 777" in second.stdout and "651" not in second.stdout and first.returncode == 0


def test_cref_without_a_number_or_with_a_bad_one_exits_2(tmp_path):
    for build in (None, "", "64x", "-1"):
        out = dry(tmp_path, "CREF", build=build)
        assert out.returncode == 2 and "SLF2_CLOSE_BUILD" in out.stderr, (build, out)


def test_the_script_names_only_the_launch_build():
    text = SCRIPT.read_text()
    assert "LAUNCH build" in text and "release build has no launch" in text and "645" not in text
