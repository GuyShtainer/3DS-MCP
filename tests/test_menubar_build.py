"""``3ds-mcp menubar`` (brief UN-SW-4; UNATTENDED-SWITCH-PLAN 5, test 14). Every program it would run is a fake."""

from __future__ import annotations

import io
import json
import os
import plistlib
import signal
import subprocess
import sys
from pathlib import Path

import pytest

from threeds_mcp import menubar
from threeds_mcp.menubar import build

HINT = "no Swift compiler: run xcode-select --install; the terminal command works without the icon"
LAST = "the icon is in the menu bar; macOS may hide it: System Settings, Menu Bar"
PERSON = {"HOME": "/made/up/home", "USER": "u", "LOGNAME": "u", "PATH": "/bin", "LANG": "en_US.UTF-8"}
AGENT = {"CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDECODE": "1", "SECRET_TOKEN": "x", "THREEDS_MCP_TOOLS": "all"}


class Mac:
    """The programs ``menubar`` runs, the running copies and the time."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.calls: list[tuple[list[str], float, dict]] = []
        self.failing: set[str] = set()  # "xcrun", "swiftc", "codesign", "open"
        self.missing: set[str] = set()
        self.slow: set[str] = set()
        self.table = ""
        self.killed: list[tuple[int, int]] = []
        self.stubborn = False  # a killed copy stays
        self.now = 0.0
        self.out = io.StringIO()

    def run(self, argv, *, timeout, env=None):
        name = Path(argv[0]).name
        if name == "xcrun":
            name = "swiftc" if argv[1] == "swiftc" else "xcrun"
        self.calls.append((argv, timeout, env))
        if name in self.missing:
            raise FileNotFoundError(2, "made up")
        if name in self.slow:
            raise subprocess.TimeoutExpired(argv, timeout)
        if name in self.failing:
            return subprocess.CompletedProcess(argv, 1, b"")
        if name == "swiftc":
            Path(argv[argv.index("-o") + 1]).write_text("program")
        return subprocess.CompletedProcess(argv, 0, self.table.encode() if name == "ps" else b"")

    def kill(self, pid: int, number: int) -> None:
        self.killed.append((pid, number))

    def alive(self, pid: int) -> bool:
        return self.stubborn

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def parts(self, **changes) -> build.Parts:
        values = {"run": self.run, "system": "darwin", "env": {**PERSON, **AGENT}, "root": self.root,
                  "python": "/made/up/venv/bin/python", "kill": self.kill, "alive": self.alive,
                  "clock": lambda: self.now, "sleep": self.sleep, "out": self.out}  # fmt: skip
        return build.Parts(**{**values, **changes})

    def ran(self) -> list[str]:
        names = []
        for argv, _timeout, _env in self.calls:
            names.append(argv[1] if Path(argv[0]).name == "xcrun" else Path(argv[0]).name)
        return names

    def lines(self) -> list[str]:
        return self.out.getvalue().splitlines()


@pytest.fixture
def mac(tmp_path) -> Mac:
    root = tmp_path / "checkout"
    (root / ".git").mkdir(parents=True)
    return Mac(root)


def installed(mac: Mac, sha: str | None) -> None:
    """An app in its place with a left-over file, built from the source with digest ``sha``."""
    menubar.app_exe().parent.mkdir(parents=True)
    menubar.app_exe().write_text("old program")
    (menubar.app_dir() / "left-over").write_text("x")
    menubar.config_file().parent.mkdir(parents=True, exist_ok=True)
    menubar.config_file().write_text(json.dumps({"v": 1, "python": "/old/python", "root": "/old", "source_sha": sha}))


def config() -> dict:
    return json.loads(menubar.config_file().read_bytes())


def assert_nothing_done(mac: Mac) -> None:
    assert not menubar.app_dir().parent.exists()
    assert not menubar.config_file().exists()
    assert "swiftc" not in mac.ran() and "open" not in mac.ran()


def test_not_macos(mac):
    assert build.main(mac.parts(system="linux")) == 1
    assert mac.lines() == ["the menu bar icon is for macOS only"]
    assert mac.calls == []


def test_a_worktree_is_refused(mac):
    """Red when an app is built that points at a folder that may be removed."""
    (mac.root / ".git").rmdir()
    (mac.root / ".git").write_text("gitdir: elsewhere")
    assert build.main(mac.parts()) == 1
    assert mac.lines() == ["run it from the main checkout"]
    assert_nothing_done(mac)


@pytest.mark.parametrize("name", ["THREEDS_MCP_CONFIG_DIR", "THREEDS_MCP_STATE_DIR", "THREEDS_MCP_GUARD_SOCK"])
def test_a_path_variable_is_refused(mac, name):
    """Red when an app is built while the program looks in other folders than the app will."""
    assert build.main(mac.parts(env={**PERSON, name: ""})) == 1
    assert mac.lines() == [f"unset {name} first: the app looks only in the usual folders"]
    assert_nothing_done(mac)


@pytest.mark.parametrize("how", ["failing", "missing", "slow"])
def test_no_compiler_gives_the_hint(mac, how):
    getattr(mac, how).add("xcrun")
    assert build.main(mac.parts()) == 1
    assert mac.lines() == [HINT]
    assert mac.calls[0][0] == ["/usr/bin/xcrun", "--find", "swiftc"]
    assert_nothing_done(mac)


def test_first_build(mac):
    assert build.main(mac.parts()) == 0
    assert mac.ran() == ["--find", "swiftc", "codesign", "ps", "open"]
    assert menubar.app_exe().read_text() == "program"
    info = plistlib.loads((menubar.app_dir() / "Contents" / "Info.plist").read_bytes())
    assert info["CFBundleIdentifier"] == menubar.APP_ID
    assert info["CFBundleName"] == "3ds-mcp menu"
    assert info["CFBundleExecutable"] == menubar.app_exe().name
    assert info["LSUIElement"] is True
    assert info["LSMinimumSystemVersion"] == "13.0"
    assert info["NSLocalNetworkUsageDescription"] == "The 3ds-mcp keeper sends to your console on your home network."
    assert config() == {"v": 1, "python": "/made/up/venv/bin/python", "root": str(mac.root),
                        "source_sha": menubar.source_sha()}  # fmt: skip
    assert menubar.config_file().stat().st_mode & 0o777 == 0o600
    assert list(menubar.app_dir().parent.iterdir()) == [menubar.app_dir()]  # no temporary folder left
    swiftc, sign, opened = mac.calls[1], mac.calls[2], mac.calls[-1]
    assert swiftc[1] == 120.0 and str(menubar.source_file()) in swiftc[0] and "MENU_TEST" not in swiftc[0]
    assert sign[0][:4] == ["/usr/bin/codesign", "--force", "--sign", "-"]
    assert all(timeout > 0 for _argv, timeout, _env in mac.calls)
    assert opened[0] == ["/usr/bin/open", str(menubar.app_dir())]
    assert mac.lines()[-1] == LAST


def test_open_gets_a_clean_environment(mac):
    """Red when the caller's variables reach the app: ``open`` passes them on."""
    assert build.main(mac.parts()) == 0
    assert mac.calls[-1][2] == PERSON


def test_same_source_is_not_built_again(mac):
    """Red when the app is rebuilt (a new identity to macOS) or keeps the old Python path."""
    installed(mac, menubar.source_sha())
    assert build.main(mac.parts()) == 0
    assert mac.ran() == ["ps", "open"]  # no compiler is asked for
    assert menubar.app_exe().read_text() == "old program"
    assert config()["python"] == "/made/up/venv/bin/python" and config()["root"] == str(mac.root)
    assert mac.killed == []


@pytest.mark.parametrize("sha", ["0" * 64, None])
def test_changed_source_replaces_the_app_whole(mac, sha):
    """Red when a changed source is not built, or the new app is poured over the old one."""
    installed(mac, sha)
    assert build.main(mac.parts()) == 0
    assert "swiftc" in mac.ran()
    assert menubar.app_exe().read_text() == "program"
    assert not (menubar.app_dir() / "left-over").exists()
    assert config()["source_sha"] == menubar.source_sha()


def test_only_the_installed_copy_is_ended(mac):
    """Red when a process is ended whose program path is not exactly the installed app's."""
    installed(mac, None)
    exe = menubar.app_exe()
    mac.table = f"  11 {exe}\n  12 {exe}-other\n  13 /made/up{exe}\n  14 /bin/zsh\n"
    assert build.main(mac.parts()) == 0
    assert mac.killed == [(11, signal.SIGTERM)]


def test_a_copy_that_stays_stops_the_build(mac):
    installed(mac, None)
    mac.table = f"11 {menubar.app_exe()}\n"
    mac.stubborn = True
    assert build.main(mac.parts()) == 1
    assert mac.lines()[-1] == "the running icon did not end: quit it from its menu, then run this again"
    assert menubar.app_exe().read_text() == "old program" and config()["source_sha"] is None
    assert "open" not in mac.ran() and 5.0 <= mac.now < 6.0


@pytest.mark.parametrize(("what", "how"), [("swiftc", "failing"), ("swiftc", "slow"), ("codesign", "failing")])
def test_a_failed_build_leaves_the_old_app(mac, what, how):
    installed(mac, None)
    getattr(mac, how).add(what)
    assert build.main(mac.parts()) == 1
    assert menubar.app_exe().read_text() == "old program" and config()["source_sha"] is None
    assert list(menubar.app_dir().parent.iterdir()) == [menubar.app_dir()]
    assert mac.killed == [] and "open" not in mac.ran()


def test_open_fails(mac):
    mac.failing.add("open")
    assert build.main(mac.parts()) == 1
    assert mac.lines()[-1] == "open failed (exit code 1)"


def test_the_real_run_hands_over_the_environment_it_is_given():
    done = build._run([sys.executable, "-I", "-c", "import os; print(os.environ.get('ONLY'))"], 30.0, {"ONLY": "this"})
    assert done.stdout == b"this\n"


def test_the_source_is_packaged():
    pyproject = (Path(__file__).parents[1] / "pyproject.toml").read_text(encoding="utf-8")
    assert 'threeds_mcp = ["menubar/*.swift"]' in pyproject


@pytest.mark.parametrize("how", ["failing", "missing", "slow"])
def test_no_compiler_is_needed_when_nothing_is_built(mac, how):
    """Red when an installed app cannot be opened, or get a new Python path, after the compiler went away."""
    installed(mac, menubar.source_sha())
    getattr(mac, how).add("xcrun")
    assert build.main(mac.parts()) == 0
    assert mac.ran()[-1] == "open" and config()["python"] == "/made/up/venv/bin/python"


def test_same_source_ends_the_running_copy(mac):
    """Red when a copy that hangs is only brought up again."""
    installed(mac, menubar.source_sha())
    mac.table = f"11 {menubar.app_exe()}\n"
    assert build.main(mac.parts()) == 0
    assert mac.killed == [(11, signal.SIGTERM)] and mac.ran() == ["ps", "open"]


def test_the_running_copy_is_found_through_a_link(mac, monkeypatch, tmp_path):
    """Red when a link in the home folder hides the running copy, or ``ps`` gets no locale."""
    real = tmp_path / "real é"
    real.mkdir()
    (tmp_path / "linked").symlink_to(real)
    monkeypatch.setenv("HOME", str(tmp_path / "linked"))
    installed(mac, None)
    mac.table = f"11 {os.path.realpath(menubar.app_exe())}\n"
    assert mac.table.strip() != f"11 {menubar.app_exe()}"
    assert build.main(mac.parts()) == 0
    assert mac.killed == [(11, signal.SIGTERM)]
    env = next(env for argv, _timeout, env in mac.calls if argv[0] == "/bin/ps")
    assert env["LC_ALL"] == "en_US.UTF-8"


def test_a_failed_last_rename_puts_the_old_app_back(mac, monkeypatch):
    """Red when the user is left without an app."""
    installed(mac, None)
    real = Path.rename

    def rename(self, target):
        if self.name == menubar.app_dir().name and self.parent != menubar.app_dir().parent:  # the new app
            if Path(target) == menubar.app_dir() and (self / "Contents" / "Info.plist").exists():
                raise OSError(13, "made up")
        return real(self, target)

    monkeypatch.setattr(Path, "rename", rename)
    assert build.main(mac.parts()) == 1
    assert mac.lines()[-1] == "the menu bar icon could not be written (error 13)"
    assert menubar.app_exe().read_text() == "old program"
