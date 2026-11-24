"""KIT-PLAN R7: raw evidence lands in the run folder, 0700, never inside a git work tree.

Fails on today's main: ``run/evidence.py`` does not exist. Each lane adds its kind to ``KINDS`` (the catch log, a crash
decode, a stack read, an audio clip, ...).
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from threeds_mcp.run.evidence import EvidenceRefused, evidence_path
from threeds_mcp.server.facade import RunInfo

KINDS = ["catch", "crash", "stack", "audio", "probe", "shot", "files"]


def info(folder: Path) -> RunInfo:
    return RunInfo(folder=str(folder), label="t", started_utc="2026-11-24T00:00:00Z")


@pytest.mark.parametrize("kind", KINDS)
def test_evidence_lands_under_the_run_folder_with_mode_0700(tmp_path, kind):
    run = tmp_path / "run1"
    run.mkdir()
    path = evidence_path(info(run), kind, "out.bin")
    assert path == run.resolve() / kind / "out.bin"
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700 and stat.S_IMODE(run.stat().st_mode) == 0o700


def test_a_run_folder_inside_a_git_tree_is_refused(tmp_path):
    (tmp_path / ".git").mkdir()
    run = tmp_path / "state" / "run1"
    run.mkdir(parents=True)
    with pytest.raises(EvidenceRefused):
        evidence_path(info(run), "catch", "log.txt")
    assert not (run / "catch").exists()


@pytest.mark.parametrize("bad", ["", "..", ".", "a/b", "/abs", ".hidden"])
def test_a_name_that_is_not_one_plain_part_is_refused(tmp_path, bad):
    with pytest.raises(EvidenceRefused):
        evidence_path(tmp_path / "run", "catch", bad)
    with pytest.raises(EvidenceRefused):
        evidence_path(tmp_path / "run", bad, "x")


def test_a_plain_folder_path_is_accepted_too(tmp_path):
    assert evidence_path(tmp_path / "r", "crash", "a.txt").parent.is_dir()
