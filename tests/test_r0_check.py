"""KIT-PLAN R0: ``tools/r0_check.py`` on five fixture branches of a temporary git repo (exit 1, 1, 1, 1, 0).

Fails without the script: it does not exist. The script is run the way the main loop runs it, as main's copy piped to
``python3 -I -`` (so it reads no file the lane wrote).
"""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "r0_check.py"
IDENT = ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "-c", "commit.gpgsign=false"]


def git(repo: Path, *args: str) -> None:
    subprocess.run(["git", *IDENT, *args], cwd=repo, check=True, capture_output=True)


def lane(repo: Path, name: str, path: str, text: str) -> None:
    git(repo, "checkout", "-q", "-b", name, "main")
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text)
    git(repo, "add", path)
    git(repo, "commit", "-q", "-m", name)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "r0_check.py").write_text(SCRIPT.read_text())  # main's copy: the real script
    (tmp_path / "README").write_text("x\n")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-q", "-m", "base")
    lane(tmp_path, "fork-c", "rosalina-mcp/x.c", "int x;\n")
    lane(tmp_path, "fork-py", "threeds_mcp/rosalina/x.py", "x = 1\n")
    lane(tmp_path, "self-edit", "tools/r0_check.py", "# edited by the lane\n")
    lane(tmp_path, "debug-set", "tools/helper.sh", "sh rosalina-mcp/build.sh --debug=full\n")
    lane(tmp_path, "clean", "threeds_mcp/gdb/x.py", "x = 1\n")
    lane(tmp_path, "docs-only", "docs/note.md", "build.sh --debug is not used\n")
    git(tmp_path, "checkout", "-q", "main")
    return tmp_path


def run_check(repo: Path, branch: str) -> subprocess.CompletedProcess[str]:
    script = subprocess.run(["git", "show", "main:tools/r0_check.py"], cwd=repo, capture_output=True, text=True, check=True)
    return subprocess.run(["python3", "-I", "-", branch], cwd=repo, input=script.stdout, capture_output=True, text=True)


@pytest.mark.parametrize(
    ("branch", "code", "words"),
    [
        ("fork-c", 1, "rosalina-mcp/x.c"),
        ("fork-py", 1, "threeds_mcp/rosalina/x.py"),
        ("self-edit", 1, "its own check"),
        ("debug-set", 1, "debug set"),
        ("clean", 0, "R0 ok"),
        ("docs-only", 0, "R0 ok"),
    ],
)
def test_r0_check_exit(repo: Path, branch: str, code: int, words: str) -> None:
    done = run_check(repo, branch)
    assert done.returncode == code, done.stdout + done.stderr
    assert words in done.stdout
