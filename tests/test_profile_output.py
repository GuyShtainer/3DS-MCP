"""B3 P2: the profile's files (plan §3.3, §5.6, §8)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from threeds_mcp.profile import output

HEADER = "perturbed: the app was halted 3 times for 120 ms in total (4% of 3 s); a profile ranks code, it measures no timing (C9)"
FLAT = HEADER + "\nself total name\n2 3 main"  # Profile.flat_text starts with the header
FOLDED = ["PERTURBED;stop-thread;main 2", "PERTURBED;stop-thread;main;leaf 1"]
ROWS = [{"t": 0.0, "halted_ms": 40, "outcome": "taken"}, {"t": 0.5, "halted_ms": 41, "outcome": "taken"}]


def _save(run: Path | None, flat: str | None = FLAT, folded: list[str] | None = FOLDED) -> str | None:
    return output.save(run, HEADER, flat, folded, ROWS, {"samples": 2, "seed": 9})


def test_the_four_files_and_names(tmp_path: Path) -> None:
    assert _save(tmp_path) == "profile/1"
    folder = tmp_path / "profile" / "1"
    assert sorted(p.name for p in folder.iterdir()) == ["flat.txt", "samples.jsonl", "session.json", "stacks.folded"]
    assert (folder / "stacks.folded").read_text().splitlines() == FOLDED
    assert (folder / "flat.txt").read_text().startswith(HEADER + "\n")
    assert (folder / "flat.txt").read_text().count(HEADER) == 1  # m9: once, not twice


def test_header_in_session_and_flat(tmp_path: Path) -> None:
    _save(tmp_path)
    folder = tmp_path / "profile" / "1"
    session = json.loads((folder / "session.json").read_text())
    for text in (session["header"], (folder / "flat.txt").read_text()):
        assert "perturbed" in text and "no timing" in text
    assert session["samples"] == 2 and session["seed"] == 9


def test_one_samples_line_per_sample(tmp_path: Path) -> None:
    _save(tmp_path)
    lines = (tmp_path / "profile" / "1" / "samples.jsonl").read_text().splitlines()
    assert [json.loads(line) for line in lines] == ROWS


def test_never_overwrites(tmp_path: Path) -> None:
    assert _save(tmp_path) == "profile/1"
    first = (tmp_path / "profile" / "1" / "session.json").read_text()
    assert output.save(tmp_path, "perturbed; no timing", "x", ["y 1"], [], {"samples": 0}) == "profile/2"
    assert (tmp_path / "profile" / "1" / "session.json").read_text() == first
    assert (tmp_path / "profile" / "2").is_dir()
    (tmp_path / "profile" / "3").mkdir()  # a gap-free count: 3 is taken, so the next is 4
    assert _save(tmp_path) == "profile/4"


def test_raw_only_when_texts_are_none(tmp_path: Path) -> None:
    assert _save(tmp_path, flat=None, folded=None) == "profile/1"
    folder = tmp_path / "profile" / "1"
    assert sorted(p.name for p in folder.iterdir()) == ["samples.jsonl", "session.json"]


def test_empty_folded_list_still_writes_the_file(tmp_path: Path) -> None:
    _save(tmp_path, folded=[])
    assert (tmp_path / "profile" / "1" / "stacks.folded").read_text() == ""


def test_oserror_gives_none(tmp_path: Path) -> None:
    blocker = tmp_path / "run"
    blocker.write_text("a file, not a folder")
    assert _save(blocker) is None


def test_no_run_folder_gives_none() -> None:
    assert _save(None) is None


def test_no_absolute_path_in_any_file(tmp_path: Path) -> None:
    result = _save(tmp_path)
    assert result is not None and not result.startswith("/") and str(tmp_path) not in result
    for path in (tmp_path / "profile" / "1").iterdir():
        assert str(tmp_path) not in path.read_text()


def test_non_json_session_is_loud(tmp_path: Path) -> None:
    with pytest.raises(TypeError):
        output.save(tmp_path, HEADER, None, None, [], {"bad": object()})


def test_module_imports_nothing_from_gdb_server_or_model() -> None:
    for name in ("output", "pace"):
        text = (Path(__file__).parent.parent / "threeds_mcp" / "profile" / f"{name}.py").read_text()
        for banned in ("threeds_mcp.gdb", "threeds_mcp.server", "profile.model", "profile import model", "run.claims"):
            assert banned not in text
