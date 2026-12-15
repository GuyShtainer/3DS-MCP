"""B1 lane I4: the ``3ds-mcp init`` command line (plan sections 5-7): exit codes, what is written, what is printed.

Every project is built in ``tmp_path`` from fake files; the state folder is always a ``tmp_path`` folder outside the project's
repo. No test runs a console, a build or a shell command.
"""

from __future__ import annotations

import stat
from pathlib import Path

import pytest

from tests.test_initcmd_derive import cia, make_project
from threeds_mcp.cli import main
from threeds_mcp.initcmd import run as run_module


def _project(tmp_path: Path, sub: str = "app", **kw) -> Path:
    project = make_project(tmp_path / "work", sub=sub)
    (project / "myapp.cia").write_bytes(cia(**kw))
    (project / "Makefile").write_text("TARGET := myapp\n")
    return project


def _listing(root: Path) -> list[str]:
    return sorted(str(p.relative_to(root)) for p in root.rglob("*")) if root.exists() else []


def _go(capsys: pytest.CaptureFixture[str], *argv: object) -> tuple[int, str, str]:
    """Run ``3ds-mcp init ...`` and return (exit code, stdout, stderr). Exit 3 means UNKNOWN in this CLI: init never uses it."""
    code = main(["init", *[str(a) for a in argv]])
    out, err = capsys.readouterr()
    assert code != 3
    return code, out, err


def _no_private_path(tmp_path: Path, *texts: str) -> None:
    for text in texts:
        assert str(tmp_path) not in text and str(tmp_path.resolve()) not in text
        assert str(Path.home()) not in text


def test_a_run_writes_both_files_and_prints_no_absolute_folder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project, state = _project(tmp_path), tmp_path / "state"
    code, out, err = _go(capsys, project, "--state-dir", state)
    assert code == 0, err
    manifest, recipe = state / "manifests" / "app.toml", state / "recipes" / "app" / "smoke.toml"
    assert manifest.is_file() and recipe.is_file()
    assert stat.S_IMODE(manifest.stat().st_mode) == 0o600 and stat.S_IMODE((state / "manifests").stat().st_mode) == 0o700
    assert "wrote <state dir>/manifests/app.toml" in out and "wrote <state dir>/recipes/app/smoke.toml" in out
    assert "plans:" in out and "n3ds_manifest_accept app" in out
    _no_private_path(tmp_path, out, err)
    assert str((tmp_path / "work").resolve()) in manifest.read_text()  # the file holds the real repo; only printed copies hide it


def test_nothing_is_written_under_the_project(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _project(tmp_path)
    before = _listing(tmp_path / "work")
    assert _go(capsys, project, "--state-dir", tmp_path / "state")[0] == 0
    assert _listing(tmp_path / "work") == before


def test_a_dry_run_prints_both_files_with_the_repo_placeholder_and_writes_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project, state = _project(tmp_path), tmp_path / "state"
    code, out, err = _go(capsys, project, "--state-dir", state, "--dry-run")
    assert code == 0, err
    assert 'repo = "<repo>"' in out and 'title_id = "0004000000123500"' in out and 'do = "install"' in out
    assert not state.exists()
    _no_private_path(tmp_path, out, err)


def test_an_existing_target_is_refused_and_both_files_stay_byte_equal(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project, state = _project(tmp_path), tmp_path / "state"
    assert _go(capsys, project, "--state-dir", state)[0] == 0
    files = [state / "manifests" / "app.toml", state / "recipes" / "app" / "smoke.toml"]
    before = [f.read_bytes() for f in files]
    code, out, err = _go(capsys, project, "--state-dir", state)
    assert code == 2 and err.startswith("init: refused ") and "already" in err
    assert [f.read_bytes() for f in files] == before
    _no_private_path(tmp_path, out, err)


def test_a_title_id_collision_with_another_manifest_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    state = tmp_path / "state"
    assert _go(capsys, _project(tmp_path, "one"), "--state-dir", state, "--name", "one")[0] == 0
    code, _out, err = _go(capsys, _project(tmp_path, "two"), "--state-dir", state, "--name", "two")
    assert code == 2 and err.startswith("init: refused collision:") and "title id" in err
    assert not (state / "manifests" / "two.toml").exists()


def test_a_state_dir_inside_the_projects_git_tree_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _project(tmp_path)
    inside = tmp_path / "work" / "state"
    code, out, err = _go(capsys, project, "--state-dir", inside)
    assert code == 2 and err.startswith("init: refused state-dir:")
    assert not inside.exists()
    _no_private_path(tmp_path, out, err)


def test_a_state_dir_inside_another_git_tree_warns_and_still_writes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "home" / ".git").mkdir(parents=True)
    state = tmp_path / "home" / "state"
    code, out, err = _go(capsys, _project(tmp_path), "--state-dir", state)
    assert code == 0, err
    assert "WARN state-dir: the state folder lies inside a git tree" in out
    assert (state / "manifests" / "app.toml").is_file()
    _no_private_path(tmp_path, out, err)


def test_a_plugin_target_state_dir_inside_the_plugins_repo_is_refused(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = make_project(tmp_path / "plug", sub="plug")
    target = tmp_path / "game.cia"
    target.write_bytes(cia(0x0004000000123500, name=b"PLGTARGT"))
    inside = tmp_path / "plug" / "state"
    code, out, err = _go(capsys, project, "--kind", "plugin-target", "--target-cia", target, "--state-dir", inside)
    assert code == 2 and err.startswith("init: refused state-dir:")
    assert not inside.exists()
    _no_private_path(tmp_path, out, err)


def test_a_malformed_flag_exits_2_with_a_usage_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = _project(tmp_path)
    with pytest.raises(SystemExit) as stop:
        main(["init", str(project), "--kind", "nonsense"])
    assert stop.value.code == 2
    assert capsys.readouterr().err.startswith("init: usage:")
    code, _out, err = _go(capsys, project, "--state-dir", tmp_path / "state", "--title-id", "xyz")
    assert code == 2 and err.startswith("init: refused ")
    with pytest.raises(SystemExit) as stop:
        main(["init", str(project), "--bogus"])
    assert stop.value.code == 2
    assert capsys.readouterr().err.startswith("init: usage: unrecognized arguments: --bogus")


def test_a_dry_run_over_an_existing_target_is_refused_like_the_real_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project, state = _project(tmp_path), tmp_path / "state"
    assert _go(capsys, project, "--state-dir", state)[0] == 0
    before = _listing(state)
    code, out, err = _go(capsys, project, "--state-dir", state, "--dry-run")
    assert code == 2 and err.startswith("init: refused target:") and "already exists" in err
    assert _listing(state) == before
    _no_private_path(tmp_path, out, err)


def test_a_missing_build_is_refused_with_exit_2(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    empty = make_project(tmp_path / "work", sub="bare")
    code, _out, err = _go(capsys, empty, "--state-dir", tmp_path / "state")
    assert code == 2 and "init: refused binary:" in err


def test_files_that_fail_the_check_exit_4_and_write_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(run_module, "render_manifest", lambda d, *, shown: 'title = "broken\n')
    state = tmp_path / "state"
    code, out, err = _go(capsys, _project(tmp_path), "--state-dir", state)
    assert code == 4 and "init bug" in err and "wrote" not in out
    assert not (state / "manifests").exists()
    _no_private_path(tmp_path, out, err)


def test_an_unusable_state_dir_exits_1_and_leaves_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file where a folder must go")
    code, out, err = _go(capsys, _project(tmp_path), "--state-dir", blocker / "state")
    assert code == 1 and err.startswith("init: could not read or write")
    _no_private_path(tmp_path, out, err)
    assert blocker.read_text() == "a file where a folder must go"


def test_the_exit_codes_are_the_documented_set() -> None:
    assert {run_module.EXIT_OK, run_module.EXIT_OS_ERROR, run_module.EXIT_REFUSED, run_module.EXIT_BAD_FILES} == {0, 1, 2, 4}


def test_a_non_ascii_repo_folder_exits_2_not_4(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    project = make_project(tmp_path / "Projets-é", sub="app")
    (project / "myapp.cia").write_bytes(cia())
    (project / "Makefile").write_text("TARGET := myapp\n")
    code, out, err = _go(capsys, project, "--state-dir", tmp_path / "state")
    assert code == 2 and err.startswith("init: refused repo:")
    assert not (tmp_path / "state").exists()
    _no_private_path(tmp_path, out, err)
