"""Full FTP lane A, the download job over the loopback fake: a whole folder (T2), resume and when not (T5), a refused
``REST`` (T6) and a silent listener after a drop (T11). The clock and ``caffeinate`` are stand-ins; the sockets are real."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from tests.fakes.ftpd_model import ModelFtpd, made_bytes
from threeds_mcp.files import ftpjob
from threeds_mcp.files.ftpconn import FtpConn

BIG = made_bytes(1, 6 * 1024 * 1024)


class Clock:
    """Time that moves only when the job waits."""

    def __init__(self) -> None:
        self.t = 100.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


@pytest.fixture(autouse=True)
def stand_ins(monkeypatch):
    """A fake clock, and a sleeping child in place of ``caffeinate``; every such child must be gone when a test ends."""
    started: list[subprocess.Popen] = []
    real = subprocess.Popen

    def popen(argv, **kwargs):
        started.append(real([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs))
        return started[-1]

    monkeypatch.setattr(ftpjob, "CLOCK", Clock())
    monkeypatch.setattr(ftpjob, "AWAKE_ARGV", ("caffeinate", "-w"))
    monkeypatch.setattr(ftpjob.subprocess, "Popen", popen)
    yield started
    assert started and all(child.poll() is not None for child in started), "caffeinate outlived its job"


def rules(fake: ModelFtpd, **changes) -> ftpjob.JobRules:
    given = {
        "open": lambda: FtpConn.open("127.0.0.1", fake.port, login=None, total_s=None),
        "prove": lambda conn: None,
        "tag": lambda conn: None,
        "may_copy": lambda folder, name: None,
        "may_change": lambda op, path, exists: None,
        "is_save": lambda path: path.endswith(".sav"),
        "pushing": lambda: False,
        "latched": lambda: None,
        "on_unknown": lambda reason: None,
    }
    return ftpjob.JobRules(**{**given, **changes})


def get(fake: ModelFtpd, path: str, tmp_path, **changes):
    asked: list = []
    target = tmp_path / "got"

    def check_target(paths):
        assert not target.exists(), "asked after something was written"
        asked.extend(paths)
        return None

    job = ftpjob.FtpGetJob("ftp-1", "n1", path, target, rules(fake, **changes), records=tmp_path / "state", check_target=check_target)
    job.run()
    return job, target, asked


def listed(job) -> dict:
    return json.loads(job.list_file.read_text(encoding="utf-8"))


def on_disk(target) -> dict[str, bytes]:
    return {str(p.relative_to(target)): p.read_bytes() for p in target.rglob("*") if p.is_file() and not p.name.startswith("3ds-mcp-list")}


def test_t2_a_folder_comes_down_whole_with_odd_names_and_more_than_500_entries(tmp_path):
    files = {"/d/empty": b"", "/d/big.bin": BIG, "/d/é~2.txt": b"odd", "/d/Case.txt": b"upper", "/d/case.txt": b"lower",
             "/d/a:b": b"colon", "/d/keep/private.key": b"never"}
    files.update({f"/d/many/f{i:03}": str(i).encode() for i in range(600)})
    with ModelFtpd(files, {"/d/void"}) as fake:
        job, target, asked = get(fake, "sdmc:/d", tmp_path, may_copy=lambda folder, name: "private" if name == "private.key" else None)
    snap = job.snapshot()
    assert snap["state"] == "done", snap
    want = {path[3:]: data for path, data in files.items() if path != "/d/keep/private.key"}
    want["case (2).txt"] = want.pop("case.txt")
    want["a_b"] = want.pop("a:b")
    assert on_disk(target) == want  # no part or info file is left either
    assert (target / "void").is_dir()
    assert snap["files_done"] == snap["files_total"] == 606 and snap["private_left_out"] == 1
    assert snap["message"].startswith("1 private files left out. 606 of 606 files copied")
    assert listed(job)["renamed"] == [{"card": "/d/a:b", "mac": "a_b"}, {"card": "/d/case.txt", "mac": "case (2).txt"}]
    assert set(target / rel for rel in want) <= set(asked) and job.list_file in asked
    said = json.dumps(snap)
    assert "private.key" not in said and "case" not in said  # counts, never names


@pytest.mark.parametrize(
    ("name", "resumes"),
    [("big.bin", True), ("game.sav", False)],
    ids=["a big file goes on by REST", "a save that changed starts from zero"],
)
def test_t5_resume_and_when_not(tmp_path, name, resumes):
    path = f"/d/{name}"
    new = made_bytes(2, len(BIG))  # the same size, other bytes: size alone cannot tell
    swap = {} if resumes else {2: {path: new}}
    with ModelFtpd({path: BIG}, cut_at=("RETR", "drop"), swap_on_connect=swap) as fake:
        job, target, _ = get(fake, path, tmp_path)
        commands = [line for line in fake.commands if line.split()[0] in ("REST", "RETR", "PASV")]
    assert job.state == "done", job.snapshot()
    assert fake.connections == 2
    assert (target / name).read_bytes() == (BIG if resumes else new)
    if resumes:
        assert commands == ["PASV", f"RETR {path}", "PASV", f"REST {len(BIG) // 2}", f"RETR {path}"]
        assert "joined from 2 parts" in job.message and listed(job)["files"][0]["note"] == "joined from 2 parts"
    else:
        assert not [line for line in commands if line.startswith("REST")] and "joined" not in job.message


@pytest.mark.parametrize("mode", ["off", "350_then_450"])
def test_t6_a_refusal_after_rest_starts_the_file_from_zero_once(tmp_path, mode):
    with ModelFtpd({"/d/big.bin": BIG}, cut_at=("RETR", "drop"), rest=mode) as fake:
        job, target, _ = get(fake, "/d/big.bin", tmp_path)
        verbs = [v for v in fake.verbs if v in ("REST", "RETR")]
    assert job.state == "done", job.snapshot()
    assert (target / "big.bin").read_bytes() == BIG
    assert verbs == (["RETR", "REST", "RETR"] if mode == "off" else ["RETR", "REST", "RETR", "RETR"])
    assert "joined" not in job.message


def test_t11_a_listener_that_turned_silent_gets_one_look_and_no_command(tmp_path):
    with ModelFtpd({"/d/a.bin": BIG, "/d/b.bin": b"b"}, cut_at=("RETR", "drop")) as fake:
        fake.on_command = lambda verb, arg: verb == "RETR" and setattr(fake, "silent", True)
        job, target, _ = get(fake, "/d", tmp_path)
        time_left = ftpjob.CLOCK.now() - 100.0
        assert fake.connections == 2
        assert fake.verbs.count("RETR") == 1 and fake.verbs.count("USER") == 1  # nothing was said on the second
    snap = job.snapshot()
    assert (snap["state"], snap["code"]) == ("paused", "silent"), snap
    assert time_left < 60  # one look, not ten minutes of tries
    assert on_disk(target) == {}  # the part of this run is not kept


THREE = {"/d/a.bin": b"a" * 5000, "/d/b.sav": b"b" * 5000, "/d/c.bin": b"c" * 5000}


def paused_after_two(fake: ModelFtpd, tmp_path):
    """The first call: ``a.bin`` and ``b.sav`` come, then ftpd is gone at ``c.bin``."""
    fake.on_command = lambda verb, arg: (verb, arg) == ("RETR", "/d/c.bin") and setattr(fake, "silent", True)
    job, target, _ = get(fake, "/d", tmp_path)
    assert (job.state, job.files_done) == ("paused", 2), job.snapshot()
    fake.on_command, fake.silent = None, False
    return target


def again(fake: ModelFtpd, tmp_path):
    asked: list = []
    target = tmp_path / "got"
    job = ftpjob.FtpGetJob("ftp-2", "n1", "/d", target, rules(fake), records=tmp_path / "state",
                           check_target=lambda paths: asked.extend(paths))
    job.run()
    return job, asked


def fetched(fake: ModelFtpd) -> list[str]:
    return [line.removeprefix("RETR ") for line in fake.commands if line.startswith("RETR ")]


def test_the_same_call_goes_on_and_a_save_comes_again_beside_its_copy(tmp_path):
    with ModelFtpd(dict(THREE), cut_at=("RETR", "before", "/d/c.bin")) as fake:
        target = paused_after_two(fake, tmp_path)
        assert ftpjob.resume_target(tmp_path / "state", "n1", "sdmc:/d") == target.resolve()
        fake.commands.clear()
        job, asked = again(fake, tmp_path)
        assert fetched(fake) == ["/d/b.sav", "/d/c.bin"]  # a.bin is not read a second time
    snap = job.snapshot()
    assert snap["state"] == "done", snap
    assert (snap["files_done"], snap["files_total"], snap["skipped"]) == (3, 3, 1)
    assert snap["message"].startswith("2 of 3 files copied") and "1 already there from before" in snap["message"]
    assert on_disk(target) == {"a.bin": b"a" * 5000, "b.sav": b"b" * 5000, "b (2).sav": b"b" * 5000, "c.bin": b"c" * 5000}
    assert target / "a.bin" not in asked and target / "b (2).sav" in asked
    assert ftpjob.resume_target(tmp_path / "state", "n1", "/d") is None  # a whole copy keeps no list


def test_a_name_the_download_did_not_make_is_still_refused(tmp_path):
    with ModelFtpd(dict(THREE), cut_at=("RETR", "before", "/d/c.bin")) as fake:
        target = paused_after_two(fake, tmp_path)
        (target / "c.bin").write_bytes(b"mine")
        fake.commands.clear()
        job, _ = again(fake, tmp_path)
        assert fetched(fake) == []
    assert (job.state, job.code) == ("failed", "exists"), job.snapshot()
    assert (target / "c.bin").read_bytes() == b"mine"
    assert ftpjob.resume_target(tmp_path / "state", "n1", "/d") == target.resolve()  # the list stays for a next try


def test_a_copy_changed_on_the_mac_is_fetched_again_and_never_written_over(tmp_path):
    with ModelFtpd(dict(THREE), cut_at=("RETR", "before", "/d/c.bin")) as fake:
        target = paused_after_two(fake, tmp_path)
        (target / "a.bin").write_bytes(b"z" * 5000)  # the same size
        fake.commands.clear()
        job, _ = again(fake, tmp_path)
        assert "/d/a.bin" in fetched(fake)
    assert job.state == "done" and job.skipped == 0, job.snapshot()
    assert (target / "a.bin").read_bytes() == b"z" * 5000
    assert (target / "a (2).bin").read_bytes() == b"a" * 5000


def test_a_cancel_in_the_middle_of_a_file_leaves_no_final_name_and_keeps_the_list(tmp_path, monkeypatch):
    job = None

    class CancelMidFile(Clock):
        def now(self) -> float:
            if job is not None and 1 < job.cur_bytes < len(BIG):  # past a.bin, inside big.bin
                job.cancel()
            return super().now()

    monkeypatch.setattr(ftpjob, "CLOCK", CancelMidFile())
    with ModelFtpd({"/d/a.bin": b"a", "/d/big.bin": BIG}) as fake:
        target = tmp_path / "got"
        job = ftpjob.FtpGetJob("ftp-1", "n1", "/d", target, rules(fake), records=tmp_path / "state",
                               check_target=lambda paths: None)
        job.run()
    assert (job.state, job.code) == ("cancelled", "cancelled"), job.snapshot()
    assert 0 < job.sent < len(BIG)
    assert on_disk(target) == {"a.bin": b"a"}  # no big.bin, and no part of it
    assert [line["card"] for line in listed(job)["files"]] == ["/d/a.bin"]
    assert ftpjob.resume_target(tmp_path / "state", "n1", "/d") == target.resolve()
