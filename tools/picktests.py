#!/usr/bin/env python3
"""Run only the tests a change can break. Run it from the root of a checkout or lane.

pytest-testmon keeps, in .testmondata, which functions each test really ran; a test is picked when one of them changed
or when it failed last time. A lane starts from main's record. testmon cannot see files that are not Python, so a test
file that names a changed one (a fixture, a schema, a C source) runs whole.

  tools/picktests.py              the lane's tests
  tools/picktests.py --from LANE  on main after a merge: take the lane's record first, so only what the join itself
                                  changed runs again
  tools/picktests.py --list       what would run, nothing is run
Any Python may start it: one without testmon hands over to the repo's .venv/bin/python (in a lane, the main checkout's).
Not seen, name it in the plan and test it by hand: code reached only in another process, timing, the console itself.
"""
import argparse
import importlib.util
import os
import pathlib
import sqlite3
import subprocess
import sys

DB = ".testmondata"
NO_TESTS = 5  # pytest's exit code when nothing was selected


def git(*args: str) -> str:
    return subprocess.run(["git", *args], check=True, capture_output=True, text=True).stdout.strip()


def copy_db(src: pathlib.Path, dst: pathlib.Path) -> None:
    """A copy through sqlite, so a record whose last writes sit in the -wal file is still whole."""
    with sqlite3.connect(src) as a, sqlite3.connect(dst) as b:
        a.backup(b)


def named_by_tests(changed: list[str], root: pathlib.Path) -> list[str]:
    names = {pathlib.Path(f).name for f in changed if not f.endswith(".py")}
    if not names:
        return []
    return sorted(str(t.relative_to(root)) for t in (root / "tests").rglob("test_*.py")
                  if any(n in t.read_text(encoding="utf-8") for n in names))


def use_repo_python(home: pathlib.Path) -> None:
    """Start again with the repo's own Python when this one has no testmon; leave with 2 when that one cannot do it."""
    if importlib.util.find_spec("testmon") is not None:
        return
    venv = home / ".venv"
    python = venv / "bin" / "python"
    if python.exists() and pathlib.Path(sys.prefix).resolve() != venv.resolve():  # never twice
        os.execv(python, [str(python), str(pathlib.Path(__file__).resolve()), *sys.argv[1:]])
    print(f"this Python has no testmon: run it with .venv/bin/python of {home.name}, with pytest-testmon installed there")
    sys.exit(2)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--from", dest="lane", type=pathlib.Path)
    ap.add_argument("--base", default="main", help="compare non-Python files with this (on main after a merge: HEAD^1)")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args()
    root = pathlib.Path(git("rev-parse", "--show-toplevel"))
    home = pathlib.Path(git("rev-parse", "--path-format=absolute", "--git-common-dir")).parent
    use_repo_python(home)
    db = root / DB
    source = (a.lane / DB) if a.lane else (home / DB)
    if (a.lane or not db.exists()) and source.resolve() != db.resolve():
        if not source.exists():
            print(f"no record at {source.name} of {source.parent.name}: make it once with a full run "
                  "(pytest --testmon --testmon-noselect -n 4 --dist loadfile -m 'not real_time')")
            return 2
        copy_db(source, db)
    base = git("merge-base", "HEAD", a.base)
    changed = git("diff", "--name-only", base).splitlines() + git("ls-files", "-o", "--exclude-standard").splitlines()
    extra = named_by_tests(changed, root)
    py = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    pick = ["--testmon", "--testmon-forceselect"]
    runs = [("picked", [*py, *pick, "-n", "4", "--dist", "loadfile", "-m", "not real_time"]),
            ("picked, real time", [*py, *pick, "-m", "real_time"])]
    if extra:
        runs.append((f"name a changed file ({len(extra)} files)", [*py, "--no-testmon", "-n", "4", "--dist", "loadfile", *extra]))
    if a.list:
        runs = [(n, [*(x for x in c if x not in ("-n", "4", "--dist", "loadfile")), "--collect-only"]) for n, c in runs]
    bad = 0
    for name, cmd in runs:
        p = subprocess.run(cmd, cwd=root, capture_output=True, text=True)
        lines = p.stdout.strip().splitlines() or [p.stderr.strip()[-300:]]
        print(f"{name}: {lines[-1]}")
        if p.returncode not in (0, NO_TESTS):
            bad = 1
            print("\n".join(x[:200] for x in lines if x.startswith(("FAILED", "ERROR"))))
            (root / ".testpick.log").write_text(p.stdout + p.stderr, encoding="utf-8")
            print("full output: .testpick.log")
    print("PICKED RED" if bad else "PICKED GREEN")
    return bad


if __name__ == "__main__":
    sys.exit(main())
