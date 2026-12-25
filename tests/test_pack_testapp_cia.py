"""tools/pack_testapp_cia.py: the test app's .cia and its build record (brief UN-FC2; UNATTENDED-PLAN 3.4).

A real git repo in a temp folder with the real Makefile; makerom and bannertool are a fake. Rows R3 to R5 run the real
install wall over the record the script wrote. Each test names the change that must turn it red.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
from datetime import UTC, datetime
from pathlib import Path

import pytest

from tests.fakes.cia import make_cia, sd_title
from tests.kit6_support import kit_elf
from threeds_mcp.initcmd.makefile import read_makefile
from threeds_mcp.install import scan
from threeds_mcp.standing.log import StandingLog
from threeds_mcp.testapp import TEST_APP_TITLE_ID
from threeds_mcp.unattended import installs
from threeds_mcp.unattended import policy as pol

CHECKOUT = Path(__file__).resolve().parents[1]
TID = int(TEST_APP_TITLE_ID, 16)
CIA = "testapp/0MCPTEST.cia"
STAMP = "%Y%m%dT%H%M%SZ"


def _load():
    spec = importlib.util.spec_from_file_location("pack_testapp_cia", CHECKOUT / "tools" / "pack_testapp_cia.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load()


class FakePack:
    """``subprocess.run`` for the two tools: it records each call and writes what the tool's ``-o`` names."""

    def __init__(self, *, title_id: int = TID, fail: str = "", hang: bool = False) -> None:
        self.calls: list[tuple[list[str], dict]] = []
        self.title_id, self.fail, self.hang = title_id, fail, hang

    def __call__(self, argv: list[str], **kwargs) -> subprocess.CompletedProcess[bytes]:
        self.calls.append((argv, kwargs))
        name = Path(argv[0]).name
        out = Path(argv[argv.index("-o") + 1])
        if name == self.fail:
            if self.hang:
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])
            return subprocess.CompletedProcess(argv, 1, b"", f"first\nbad input {out}\n".encode())
        out.write_bytes(make_cia(self.title_id, pad=1000) if name == "makerom" else b"banner")
        return subprocess.CompletedProcess(argv, 0, b"", b"")


class Repo:
    """A checkout with a small ``testapp/`` and ``debugprobe/``, one commit, and a built ``.elf`` and ``.smdh``."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.app = root / "testapp"
        self.app.mkdir(parents=True)
        for name in ("Makefile", "app.rsf", "app-kit.rsf", "banner.png", "banner.wav"):
            shutil.copyfile(CHECKOUT / "testapp" / name, self.app / name)
        (root / "debugprobe").mkdir()
        (root / "debugprobe" / "probe.c").write_text("int probe;\n")
        (root / ".gitignore").write_text("build/\n*.elf\n*.smdh\n*.cia\n*.3dsx\nbuild-record.json\n")
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("config", "commit.gpgsign", "false")
        self.commit()

    def git(self, *args: str) -> str:
        return subprocess.run(["git", "-C", str(self.root), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              check=True).stdout.strip()

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-q", "--no-verify", "-m", "step")

    def head(self) -> str:
        return self.git("rev-parse", "HEAD")

    def stamp(self, commit: str, later_s: int = 0) -> str:
        return datetime.fromtimestamp(int(self.git("show", "-s", "--format=%ct", commit)) + later_s, UTC).strftime(STAMP)

    def build_id(self, suffix: str = "") -> str:
        return f"{self.head()[:7]}-{self.stamp(self.head())}{suffix}"

    def build(self, build_id: str | None = None) -> str:
        build_id = build_id or self.build_id()
        (self.app / "0MCPTEST.elf").write_bytes(kit_elf(build_id=build_id))
        (self.app / "0MCPTEST.smdh").write_bytes(b"SMDH")
        return build_id

    def pack(self, pack: FakePack | None = None) -> int:
        return tool.main(["--tools", str(self.root / "bin")], root=self.root, pack=pack or FakePack())

    def record(self) -> dict:
        return json.loads((self.root / "build-record.json").read_text())


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "repo")


def check_scan(repo: Repo, log: Path) -> None:
    """The real wall of a keeper install (real ``scan.vet``, real git) on the packed .cia, ``repo`` as the manifest's line."""
    path = repo.root / CIA
    title = pol.Title((TEST_APP_TITLE_ID,), "", ())
    installs.InstallPolicy(lambda: None, StandingLog(log)).check_scan(title, "testapp", path, path.read_bytes(), str(repo.root))


# ---- R3 to R5: the script's record against the real wall ----------------------------------------------------------------------
def test_r3_a_committed_build_passes_the_install_wall(repo, tmp_path):
    """Red when the record holds another sum."""
    repo.build()
    assert repo.pack() == 0
    check_scan(repo, tmp_path / "log")


def test_r4_an_uncommitted_build_is_refused(repo, tmp_path):
    """Red when ``dirty`` is always false."""
    rsf = repo.app / "app.rsf"
    rsf.write_bytes(rsf.read_bytes() + b"#")
    repo.build()
    assert repo.pack() == 0
    with pytest.raises(installs.InstallRefused) as caught:
        check_scan(repo, tmp_path / "log")
    assert caught.value.reason.value == "c10_untracked" and "dirty" in caught.value.text


def test_r5_no_record_no_install(repo, tmp_path):
    """Red when a missing record passes."""
    repo.build()
    assert repo.pack() == 0
    (repo.root / "build-record.json").unlink()
    with pytest.raises(installs.InstallRefused) as caught:
        check_scan(repo, tmp_path / "log")
    assert caught.value.reason.value == "c10_untracked" and "no readable build-record.json" in caught.value.text


# ---- the script itself --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("suffix", ["", "+probe"])
def test_p1_a_clean_pack_writes_the_sum_of_the_cia(repo, capsys, suffix):
    """Red when the .3dsx or ELF sum is written."""
    build_id = repo.build(repo.build_id(suffix))
    fake = FakePack()
    assert repo.pack(fake) == 0
    cia, elf = (repo.root / CIA).read_bytes(), (repo.app / "0MCPTEST.elf").read_bytes()
    assert repo.record() == {"commit": repo.head(), "dirty": False, "build_id": build_id, "sha256": hashlib.sha256(cia).hexdigest(),
                             "elf": "testapp/0MCPTEST.elf", "elf_sha256": hashlib.sha256(elf).hexdigest()}
    out = capsys.readouterr().out
    assert out.splitlines() == [f"build id: {build_id}", f".cia SHA-256: {hashlib.sha256(cia).hexdigest()}",
                                f"clean: commit {repo.head()[:12]}"]
    assert [Path(argv[0]).name for argv, _ in fake.calls] == ["bannertool", "makerom"]
    makerom = fake.calls[1][0]  # a +probe build gets the Makefile's MCPPROBE=1 permissions
    assert makerom[makerom.index("-rsf") + 1] == ("app-kit.rsf" if suffix == "+probe" else "app.rsf")
    for _argv, kwargs in fake.calls:
        assert kwargs["cwd"] == repo.app.resolve() and kwargs["stdin"] is subprocess.DEVNULL and kwargs["timeout"] == 120
        assert kwargs["capture_output"] is True and "shell" not in kwargs
    assert list((repo.app / "build").iterdir()) == []


def _dirty_id(repo: Repo) -> str:
    return repo.build(f"{repo.head()[:7]}+dirty-{repo.stamp(repo.head())}")


def _nogit_id(repo: Repo) -> str:
    return repo.build(f"nogit-{repo.stamp(repo.head())}")


def _hand_set_id(repo: Repo) -> str:
    return repo.build(repo.head()[:12])


def _unknown_hash(repo: Repo) -> str:
    return repo.build(f"{'0' * 40}-{repo.stamp(repo.head())}")


def _wrong_time(repo: Repo) -> str:
    return repo.build(f"{repo.head()[:7]}-{repo.stamp(repo.head(), later_s=1)}")


def _untracked_file(repo: Repo) -> str:
    (repo.app / "new.c").write_text("int new;\n")
    return repo.build()


def _probe_changed(repo: Repo) -> str:
    (repo.root / "debugprobe" / "probe.c").write_text("int other;\n")
    return repo.build()


def _later_commit(repo: Repo) -> str:
    build_id = repo.build()
    (repo.app / "new.c").write_text("int new;\n")
    repo.commit()
    return build_id


@pytest.mark.parametrize("cause, why", [
    (_dirty_id, "the id does not name a commit"),
    (_nogit_id, "the id does not name a commit"),
    (_hand_set_id, "the id does not name a commit"),
    (_unknown_hash, "this checkout has no commit of the id's hash"),
    (_wrong_time, "the time in the id is not its commit's time"),
    (_untracked_file, "uncommitted or untracked files in testapp or debugprobe"),
    (_probe_changed, "uncommitted or untracked files in testapp or debugprobe"),
    (_later_commit, "the sources changed since that build; build again"),
])  # fmt: skip
def test_p2_every_dirty_cause_is_recorded_and_said(repo, capsys, cause, why):
    """Red when that one check is out."""
    cause(repo)
    assert repo.pack() == 0
    assert repo.record()["dirty"] is True
    last = capsys.readouterr().out.splitlines()[-1]
    assert last == f"DIRTY: {why}; an install with nobody at the window will be refused (c10_untracked)"


def test_p3_a_commit_outside_both_folders_does_not_matter(repo):
    """Red when ``commit`` is HEAD."""
    built = repo.head()
    repo.build()
    (repo.root / "notes.txt").write_text("later\n")
    repo.commit()
    assert repo.head() != built
    assert repo.pack() == 0
    assert repo.record()["dirty"] is False and repo.record()["commit"] == built


@pytest.mark.parametrize("pack, said", [
    (FakePack(fail="makerom"), "makerom failed with code 1: bad input out.cia"),
    (FakePack(fail="bannertool", hang=True), "bannertool did not end within 120 s"),
    (FakePack(title_id=sd_title(1)), "the packed .cia is not the test app's title"),
], ids=["code-1", "timeout", "other-title"])  # fmt: skip
def test_p4_a_failed_pack_leaves_no_record(repo, capsys, pack, said):
    """Red when the record goes last (the old one then stays)."""
    repo.build()
    (repo.root / "build-record.json").write_text("{}")
    assert repo.pack(pack) == 1
    assert not (repo.root / "build-record.json").exists() and not (repo.root / CIA).exists()
    out = capsys.readouterr()
    assert out.err == f"not packed: {said}\n" and out.out == ""
    assert str(repo.root) not in out.err and str(repo.root.resolve()) not in out.err


def test_p5_every_define_of_the_makefile_recipe_is_passed(repo):
    """Red when one flag is left out."""
    text = (CHECKOUT / "testapp" / "Makefile").read_text()
    recipe = text.split("\n$(OUTPUT).cia:", 1)[1].split("\n\n", 1)[0]
    names = re.findall(r"-D(\w+)=", recipe)
    assert names
    values = read_makefile(CHECKOUT / "testapp" / "Makefile", CHECKOUT / "testapp").values
    repo.build()
    fake = FakePack()
    assert repo.pack(fake) == 0
    makerom = fake.calls[1][0]
    assert sorted(arg for arg in makerom if arg.startswith("-D")) == sorted(f"-D{name}={values[name]}" for name in names)


@pytest.mark.parametrize("lack, said", [("elf", "pull the .elf and .smdh first"), ("git", "git could not be asked")])
def test_p6_nothing_is_written_without_the_build_or_git(repo, capsys, lack, said):
    """Red when a missing build file or a silent git still ends in a record, or removes the old one."""
    repo.build()
    if lack == "elf":
        (repo.app / "0MCPTEST.elf").unlink()
    else:
        shutil.rmtree(repo.root / ".git")
    (repo.root / "build-record.json").write_text("{}")
    fake = FakePack()
    with pytest.MonkeyPatch.context() as patch:
        patch.setitem(os.environ, "GIT_CEILING_DIRECTORIES", str(repo.root.parent.resolve()))
        assert repo.pack(fake) == 1
    assert said in capsys.readouterr().err
    assert fake.calls == [] and repo.record() == {}


@pytest.mark.parametrize("holding", [0, 1], ids=["main-checkout", "lane-worktree"])
def test_p7_the_default_tools_folder_is_the_first_that_holds_both(tmp_path, holding):
    """Red when a folder with one tool is taken, or the lane's path is not tried."""
    root = tmp_path / "a" / "b" / "c" / "d" / "root"
    root.mkdir(parents=True)
    with pytest.raises(tool.Failed, match="give --tools DIR"):
        tool.default_tools(root)
    folders = [(root / relative).resolve() for relative in tool.TOOL_FOLDERS]
    for folder in folders:
        folder.mkdir(parents=True)
        (folder / "makerom").write_text("")
    (folders[holding] / "bannertool").write_text("")
    assert tool.default_tools(root) == folders[holding]


def _homebrew(repo: Repo, build_id: str) -> Path:
    path = repo.app / "0MCPTEST.3dsx"
    path.write_bytes(b"3DSX" + bytes(60) + build_id.encode() + b"\0code")
    return path


def test_h1_the_record_of_a_3dsx_passes_the_launch_check(repo, capsys):
    """Red when the record holds another file's sum, id or ELF: ``scan.vet`` is what ``n3ds_3dsx_run`` asks."""
    path = _homebrew(repo, repo.build(repo.build_id("+probe")))
    assert tool.main(["--3dsx"], root=repo.root) == 0
    vetted = scan.vet(path, repo.root)
    assert (vetted.data, vetted.record.commit, vetted.record.dirty) == (path.read_bytes(), repo.head(), False)
    out = capsys.readouterr().out
    assert ".3dsx SHA-256: " in out and "clean: commit" in out and str(repo.root) not in out


def test_h2_an_uncommitted_change_makes_the_3dsx_record_dirty(repo):
    """Red when ``--3dsx`` skips the commit check."""
    path = _homebrew(repo, repo.build())
    (repo.root / "debugprobe" / "probe.c").write_text("int changed;\n")
    assert tool.main(["--3dsx"], root=repo.root) == 0
    with pytest.raises(scan.Untracked, match="dirty"):
        scan.vet(path, repo.root)


@pytest.mark.parametrize("content", [None, b"3DSX of another build", b"ELF?"])
def test_h3_a_missing_or_foreign_3dsx_leaves_no_record(repo, capsys, content):
    """Red when a .3dsx of another build gets this ELF's record, or an old record survives a failure."""
    path = _homebrew(repo, repo.build())
    assert tool.main(["--3dsx"], root=repo.root) == 0
    path.unlink()
    if content is not None:
        path.write_bytes(content)
    assert tool.main(["--3dsx"], root=repo.root) == 1
    assert not (repo.root / "build-record.json").exists()
    assert "no record: " in capsys.readouterr().err
