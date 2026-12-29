"""``n3ds_tree_get`` (FULL-FTP-PLAN 4.8): what it refuses before the card and how the job is built (a stub records what it was given),
one copy through the real job to the file on the Mac, and T19, the Mac rows: the check of the targets."""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_read import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.config import current_console_id, state_dir
from threeds_mcp.files import local, treetools
from threeds_mcp.files.ftprecord import DoneList, write_done
from threeds_mcp.files.local import check_download_targets
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.files.treetools import build_tree_tools

pytestmark = pytest.mark.anyio
FILES = {"/3ds/app/a.bin": b"a", "/luma/mcp/key.bin": b"k", "/roms/game.nds": b"g"}


class StubJob:
    made: list[StubJob] = []

    def __init__(self, job_id, console_id, path, target, rules, *, records, check_target, on_end=None):
        self.job_id, self.path, self.target, self.rules, self.records = job_id, path, target, rules, records
        self.check_target, self.on_end, self.active = check_target, on_end, False
        StubJob.made.append(self)

    def run(self):
        self.on_end()


@pytest.fixture
def jobs(monkeypatch):
    StubJob.made = []
    monkeypatch.setattr(treetools, "FtpGetJob", StubJob)
    return TreeJobs()


@pytest.fixture
def tree_rig(rigs, jobs):
    def build(port: int):
        def specs(rig: Rig):
            return build_tree_tools(rig.link_files, rig.rig.console, jobs=jobs, ftp=rig.ftp, records=rig.folder,
                                    latched=lambda: None, on_unknown=lambda reason: None)
        return rigs(port, extra=specs)

    return build


async def test_tree_get_starts_a_job_over_ftp_with_no_guard_and_the_rules_of_a_download(tree_rig, tmp_path):
    with ModelFtpd(dict(FILES)) as fake:
        rig = tree_rig(fake.port)
        rig.h.rig.guard.reachable = False
        text = await rig.text("n3ds_tree_get", path="sdmc:/roms/game.nds", local=str(tmp_path))
        assert text.startswith("OK") and '"route": "ftp"' in text, text
        (job,) = StubJob.made
        assert job.job_id in text and (job.path, job.target) == ("/roms/game.nds", tmp_path) and job.records == rig.folder
        assert job.rules.may_copy("/luma/mcp", "key.bin") and job.rules.may_copy("/roms", "game.nds") is None
        assert job.rules.may_change("write", "/3ds/x", False)
        assert job.check_target([job.target / "game.nds"]) is None
        assert "RETR" not in fake.verbs


@pytest.mark.parametrize("args,word", [
    ({"path": "sdmc:/luma/mcp"}, "path_policy"),
    ({"path": "sdmc:/luma/mcp/key.bin"}, "path_policy"),
    ({"path": "sdmc:/3ds", "local": "relative/folder"}, "bad_argument"),
    ({"path": "sdmc:/3ds", "local": "~/.ssh/card"}, "path_policy"),
    ({"path": "sdmc:/3ds", "verify": "full"}, "bad_argument"),
    ({"path": "sdmc:/nothing"}, "bad_argument"),
])
async def test_tree_get_refuses_before_a_job_is_made(tree_rig, args, word):
    with ModelFtpd(dict(FILES)) as fake:
        text = await tree_rig(fake.port).text("n3ds_tree_get", **args)
        assert word in text and not text.startswith("OK"), text
        assert StubJob.made == [] and "RETR" not in fake.verbs


async def test_tree_get_with_no_local_makes_a_new_ignored_folder_and_a_latch_stops_it(tree_rig, tmp_path, monkeypatch):
    monkeypatch.setattr(treetools, "server_checkout", lambda: None)
    with ModelFtpd(dict(FILES)) as fake:
        rig = tree_rig(fake.port)
        assert (await rig.text("n3ds_tree_get", path="sdmc:/3ds")).startswith("OK")
        (job,) = StubJob.made
        assert job.target.parent == state_dir() / "runs" and job.target.name.startswith("card-") and not job.target.exists()
        rig.h.gate.memory_latch = "a stray latch"
        assert "latch_set" in await rig.text("n3ds_tree_get", path="sdmc:/3ds")
        assert len(StubJob.made) == 1


def build(rigs, jobs, port: int) -> Rig:
    def specs(rig: Rig):
        return build_tree_tools(rig.link_files, rig.rig.console, jobs=jobs, ftp=rig.ftp, records=rig.folder, latched=lambda: None,
                                on_unknown=lambda reason: None)
    return rigs(port, extra=specs)


async def test_tree_get_copies_a_folder_to_the_mac_through_the_real_job(rigs, tmp_path):
    jobs, target = TreeJobs(), tmp_path / "got"
    with ModelFtpd({"/data/a.bin": b"abc", "/data/sub/game.nds": b"g" * 5000, "/data/ftpd/ftpd.cfg": b"secret"}) as fake:
        rig = build(rigs, jobs, fake.port)
        rig.h.rig.guard.reachable = False
        text = await rig.text("n3ds_tree_get", path="sdmc:/data", local=str(target))
        assert text.startswith("OK"), text
        for _ in range(500):
            if jobs.running() is None:
                break
            await asyncio.sleep(0.01)
        done = await rig.text("n3ds_job_status", job_id=re.search(r"copy (\S+) to", text)[1])
        assert '"state": "done"' in done, done
    assert (target / "a.bin").read_bytes() == b"abc" and (target / "sub" / "game.nds").read_bytes() == b"g" * 5000
    assert not (target / "ftpd" / "ftpd.cfg").exists()


async def test_tree_get_with_no_local_goes_on_into_the_folder_of_the_unfinished_copy(tree_rig, tmp_path):
    with ModelFtpd(dict(FILES)) as fake:
        rig = tree_rig(fake.port)
        half = tmp_path.resolve() / "half"
        write_done(rig.folder, current_console_id(), DoneList({"kind": "get", "path": "/3ds", "target": str(half)}, {}))
        assert (await rig.text("n3ds_tree_get", path="sdmc:/3ds")).startswith("OK")
        assert StubJob.made[0].target == half


# ---- T19, the Mac rows: the targets of a download -----------------------------------------------------------------------------------
def repo(folder: Path, ignore: str) -> Path:
    folder.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(folder)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, check=True)
    (folder / ".gitignore").write_text(ignore)
    return folder


def check(root: Path, *names: str) -> str | None:
    return check_download_targets([root / name for name in names], root=root, suggest=Path("/suggested"))


def test_t19_in_a_repository_only_ignored_files_are_written(tmp_path):
    top = repo(tmp_path / "project", "runs/\n*.nds\n")
    assert check(top / "runs" / "new", "a.bin", "sub/b [1] é.bin") is None
    assert check(top, "x.nds", ":y.nds") is None
    refusal = check(top, "x.nds", "notes.txt")
    assert refusal and "git" in refusal and "/suggested would do" in refusal
    assert check(top / "docs", "a.bin")


def test_t19_outside_a_repository_new_files_go_and_an_existing_name_does_not(tmp_path):
    root = tmp_path / "plain"
    root.mkdir()
    assert check(root, "a.bin", "d/b.bin") is None
    (root / "a.bin").write_bytes(b"x")
    assert "exists already" in (check(root, "a.bin") or "")
    (root / "dead").symlink_to(root / "nowhere")  # exists() says no, the name is taken all the same
    assert check(root, "dead")


def test_t19_a_link_out_of_the_folder_a_secret_folder_and_dot_git_are_refused(tmp_path):
    root, outside = tmp_path / "root", tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "way").symlink_to(outside)
    assert "outside" in (check(root, "way/a.bin") or "")
    assert check(root, ".git/hooks/post-checkout") and check(root, "../outside/a.bin")
    assert check(Path.home() / ".ssh", "config") and check(state_dir(), "latch.json")


def test_t19_without_git_a_repository_is_refused(tmp_path, monkeypatch):
    top = repo(tmp_path / "project", "runs/\n")

    def no_git(*args, **kwargs):
        raise FileNotFoundError("git")

    monkeypatch.setattr(local.subprocess, "run", no_git)
    assert "git could not be run" in (check(top / "runs", "a.bin") or "")
