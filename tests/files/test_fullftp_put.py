"""The upload job against the model ftpd (FULL-FTP-PLAN 4.1 to 4.5): T3, T4, T7 to T10, T12, T13, T20. Time is a fake clock."""

from __future__ import annotations

import multiprocessing
import os
import random
import sys
import threading
from pathlib import Path

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from threeds_mcp.files import ftpjob, ftprecord
from threeds_mcp.files.ftpconn import Fault, FtpConn
from threeds_mcp.files.ftpput import OLD_SUFFIX, TEMP_MARK
from threeds_mcp.files.treejob import TreePlan, scan_tree

SD = "/3ds/up"


def blob(seed: int, size: int = 70_000) -> bytes:
    return random.Random(seed).randbytes(size)


class Clock:
    """Sleeping moves the number and costs a hundredth of a second, so the fake ftpd's thread gets its turns."""

    def __init__(self) -> None:
        self.t = 1000.0
        self.hooks: list = []  # called with the new time

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(seconds, 0.001)
        for hook in self.hooks:
            hook(self.t)
        threading.Event().wait(0.002)


@pytest.fixture(autouse=True)
def stand_ins(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(ftpjob, "CLOCK", clock)
    monkeypatch.setattr(ftpjob, "AWAKE_ARGV", (sys.executable, "-c", "import time; time.sleep(600)"))
    started: list = []
    real = ftpjob._FtpJob._keep_awake

    def keep(self):
        process = real(self)
        started.append(process)
        return process

    monkeypatch.setattr(ftpjob._FtpJob, "_keep_awake", keep)
    yield clock
    assert all(process.poll() is not None for process in started), "caffeinate's stand-in was left running"


def plan_of(tmp_path: Path, files: dict[str, bytes], name: str = "src") -> TreePlan:
    root = tmp_path / name
    for rel, data in files.items():
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_bytes(data)
    plan, problems = scan_tree(os.path.realpath(root))
    assert plan is not None, problems
    return plan


def rules(fake_port: int, latch: list[str], **changes) -> ftpjob.JobRules:
    given = dict(
        open=lambda: FtpConn.open("127.0.0.1", fake_port, login=None, total_s=None),
        prove=lambda conn: None,
        tag=lambda conn: "card-1",
        may_copy=lambda folder, name: None,
        may_change=lambda op, path, exists: None,
        is_save=lambda path: path.endswith(".sav"),
        pushing=lambda: False,
        latched=lambda: latch[0] if latch else None,
        on_unknown=latch.append,
    )
    given.update(changes)
    return ftpjob.JobRules(**given)


class Away:
    """The console is not on the network while ``gone``: connecting fails as it does then (nothing answers)."""

    def __init__(self) -> None:
        self.gone = False

    def opener(self, port: int):
        def open_one():
            if self.gone:
                return Fault("unreachable", "nothing answered")
            return FtpConn.open("127.0.0.1", port, login=None, total_s=None)

        return open_one


def put(fake, tmp_path: Path, plan: TreePlan, replace: str = "no", verify: str = "full", latch: list[str] | None = None,
        job_id: str = "up-1", sd: str = SD, **changes) -> ftpjob.FtpPutJob:  # fmt: skip
    latch = [] if latch is None else latch
    job = ftpjob.FtpPutJob(job_id, "n1", plan, sd, rules(fake.port, latch, **changes), records=tmp_path / "records",
                           replace=replace, verify=verify, first_line="To the card")  # fmt: skip
    job.run()
    return job


def on_card(fake: ModelFtpd) -> dict[str, bytes]:
    return dict(fake.files)


def no_leftovers(fake: ModelFtpd) -> bool:
    return not any(TEMP_MARK in name or name.endswith(OLD_SUFFIX) for name in fake.files)


def lines(fake: ModelFtpd) -> list[tuple[str, str]]:
    return [(line.partition(" ")[0].upper(), line.partition(" ")[2]) for line in fake.commands]


def sent(fake: ModelFtpd) -> list[str]:
    return [arg.split(TEMP_MARK)[0] for verb, arg in lines(fake) if verb == "STOR"]


THREE = {"a.bin": blob(1), "b.bin": blob(2), "c.bin": blob(3)}


# ---- T3 -------------------------------------------------------------------------------------------------------------------
def test_a_new_folder_goes_up_equal_and_only_under_temporary_names(tmp_path):
    files = {"a.bin": blob(1), "sub/b.bin": blob(2), "sub/deeper/c.bin": blob(3, 0), "game.sav": blob(4, 100)}
    with ModelFtpd() as fake:
        job = put(fake, tmp_path, plan_of(tmp_path, files))

    assert job.state == "done", job.message
    assert on_card(fake) == {f"{SD}/{rel}": data for rel, data in files.items() if rel != "game.sav"}
    assert all(TEMP_MARK in arg for verb, arg in lines(fake) if verb == "STOR") and no_leftovers(fake)
    first = job.message.splitlines()[0]
    assert first.startswith("To the card") and "1 saves were not sent" in first
    assert (job.files_done, job.snapshot()["saves_left_out"]) == (3, 1)
    assert ftprecord.read_done(tmp_path / "records", "n1") is None and ftprecord.stale_at_start(tmp_path / "records", None) == []


# ---- T4 -------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("replace", ["no", "skip", "yes"])
def test_the_replace_words_with_two_files_there_one_of_equal_size(tmp_path, replace):
    old = {f"{SD}/a.bin": blob(11), f"{SD}/b.bin": b"older and shorter"}  # a.bin: the size of the new one
    with ModelFtpd(old) as fake:
        job = put(fake, tmp_path, plan_of(tmp_path, THREE), replace=replace)

    new = {f"{SD}/{rel}": data for rel, data in THREE.items()}
    if replace == "no":
        assert (job.state, job.code) == ("failed", "exists"), job.message
        assert "STOR" not in fake.verbs and on_card(fake) == old and "2 files: a.bin, b.bin" in job.message
    elif replace == "skip":
        assert job.state == "done", job.message
        assert on_card(fake) == {**new, **old} and sent(fake) == [f"{SD}/c.bin"]
        assert "2 files already on the card were left as they are (1 of another size)" in job.message.splitlines()[0]
    else:
        assert job.state == "done", job.message
        assert on_card(fake) == new and no_leftovers(fake) and "2 of them replaced" in job.message


def test_a_refused_path_is_left_out_and_said(tmp_path):
    with ModelFtpd({f"/top/a.bin": b"x"}, dirs=()) as fake:
        only_adds = lambda op, path, exists: "FTP only adds there" if exists or op in ("rename", "delete") else None  # noqa: E731
        job = put(fake, tmp_path, plan_of(tmp_path, THREE), replace="yes", sd="/top", may_change=only_adds)

    assert on_card(fake)["/top/a.bin"] == b"x" and "1 files were not sent" in job.message.splitlines()[0]


# ---- T7 -------------------------------------------------------------------------------------------------------------------
def test_a_cut_stor_goes_again_under_a_new_name_and_the_old_temporary_file_waits(tmp_path, stand_ins):
    clock = stand_ins
    big = blob(7, 6 * 1024 * 1024)
    deleted_at: list[tuple[float, str]] = []
    dropped_at: list[float] = []

    def look(verb, arg):
        if verb == "DELE":
            deleted_at.append((clock.now(), arg))

    away = Away()
    with ModelFtpd(cut_at=("STOR", "data"), cut_bytes=3 * 1024 * 1024, on_command=look) as fake:
        def back(now):
            if not dropped_at and fake.held_tails:
                dropped_at.append(now)
                away.gone = True
            elif dropped_at and now - dropped_at[0] >= 6:
                away.gone = False

        clock.hooks.append(back)
        job = put(fake, tmp_path, plan_of(tmp_path, {"big.bin": big}), open=away.opener(fake.port))

    assert job.state == "done", job.message
    assert on_card(fake) == {f"{SD}/big.bin": big}
    temps = [arg for verb, arg in lines(fake) if verb == "STOR"]
    assert len(temps) == 2 and temps[0] != temps[1]
    assert [name for _, name in deleted_at] == [temps[0]]
    drop = dropped_at[0] if dropped_at else 1000.0
    assert deleted_at[0][0] - drop >= 60
    looks = [arg for verb, arg in lines(fake) if verb == "MLST" and arg == temps[0]]
    assert len(looks) >= 2


# ---- T8, T9 ---------------------------------------------------------------------------------------------------------------
def cut_the_rename(tmp_path, clock, seconds):
    """The connection is lost right after the rename; the console is away for ``seconds`` of the fake clock (None: for good)."""
    latch: list[str] = []
    away, lost_at = Away(), []

    def look(verb, arg):
        if verb == "RNTO" and not lost_at:
            lost_at.append(clock.now())
            away.gone = True

    def back(now):
        if lost_at and seconds is not None and now - lost_at[0] >= seconds:
            away.gone = False

    clock.hooks.append(back)
    with ModelFtpd(cut_at=("RNTO", "after"), on_command=look) as fake:
        job = put(fake, tmp_path, plan_of(tmp_path, {"a.bin": blob(1)}), latch=latch, open=away.opener(fake.port))
    return job, fake, latch


def test_a_lost_rename_that_comes_back_is_found_out_and_counted_done(tmp_path, stand_ins):
    job, fake, latch = cut_the_rename(tmp_path, stand_ins, 40)

    assert job.state == "done" and latch == [], job.message
    assert on_card(fake) == {f"{SD}/a.bin": blob(1)} and len(sent(fake)) == 1
    final = [arg for verb, arg in lines(fake) if verb == "MLST" and arg == f"{SD}/a.bin"]
    assert len(final) >= 3  # once before anything, then two looks


def test_a_lost_rename_that_never_comes_back_is_unknown_and_latched_after_ten_minutes(tmp_path, stand_ins):
    job, _, latch = cut_the_rename(tmp_path, stand_ins, None)

    assert (job.state, job.code) == ("unknown", "ftp_unsettled") and len(latch) == 1 and f"{SD}/a.bin" in latch[0]
    assert stand_ins.now() - 1000 >= 600
    assert ftprecord.stale_at_start(tmp_path / "records", None) == []  # the latch holds it now


# ---- T10 ------------------------------------------------------------------------------------------------------------------
def test_the_same_call_goes_on_and_sends_no_finished_file_again(tmp_path):
    old = {f"{SD}/{rel}": blob(seed + 20) for seed, rel in enumerate(THREE)}
    plan = plan_of(tmp_path, THREE)
    away = Away()
    with ModelFtpd(old, cut_at=("STOR", "before", f"{SD}/b.bin")) as fake:
        def gone(verb, arg):
            if verb == "STOR" and arg.startswith(f"{SD}/b.bin"):
                away.gone = True

        fake.on_command = gone
        first = put(fake, tmp_path, plan, replace="yes", open=away.opener(fake.port))
        assert (first.state, first.code, first.files_done) == ("paused", "link_lost", 1), first.message
        fake.on_command = None
        fake.commands.clear()
        again = put(fake, tmp_path, plan, replace="yes", job_id="up-2")

    assert again.state == "done", again.message
    assert sent(fake) == [f"{SD}/b.bin", f"{SD}/c.bin"] and again.skipped == 1
    assert {k: v for k, v in on_card(fake).items() if TEMP_MARK not in k} == {f"{SD}/{rel}": data for rel, data in THREE.items()}
    assert "1 already there from before" in again.message


# ---- T12 ------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("verify", ["full", "size"])
def test_a_bad_byte_on_the_card(tmp_path, verify):
    plan = plan_of(tmp_path, {"a.bin": blob(1)})
    with ModelFtpd() as fake:
        def spoil(verb, arg):
            temp = next((name for name in fake.files if TEMP_MARK in name), None)
            if verb in ("RETR", "MLST") and temp is not None and arg == temp:
                data = fake.files[temp]
                if data == blob(1):
                    fake.files[temp] = data[:-1] + bytes([data[-1] ^ 1])

        fake.on_command = spoil
        job = put(fake, tmp_path, plan, verify=verify)

    if verify == "full":
        assert (job.state, job.code) == ("failed", "files_failed") and on_card(fake) == {}, job.message
    else:
        assert job.state == "done" and "size only, content not checked" in job.message.splitlines()[0], job.message
        assert "RETR" not in fake.verbs


# ---- T13 ------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("how", ["426", "silent"])
def test_a_full_card_fails_the_file_removes_the_copy_and_ends(tmp_path, how):
    plan = plan_of(tmp_path, {"a.bin": blob(1, 2 * 1024 * 1024), "b.bin": blob(2)})
    changes = {"full_at": 300_000} if how == "426" else {"lose_tail": True}
    with ModelFtpd(**changes) as fake:
        job = put(fake, tmp_path, plan)

    assert (job.state, job.code) == ("failed", "card_full"), job.message
    assert on_card(fake) == {} and sent(fake) == [f"{SD}/a.bin"]


@pytest.mark.parametrize("link,card,code", [("426 Data connection failed", "426 Failed to write data", "card_refused"),
                                            ("426 Connection broken during transfer", "426 I/O error", "card_refused"),
                                            ("451 Connection reset by peer", "426 No space left on device", "card_full")])
def test_a_426_of_the_link_goes_on_and_a_426_of_the_card_ends_the_job(tmp_path, link, card, code):
    plan = plan_of(tmp_path, {"a.bin": blob(1), "b.bin": blob(2)})
    with ModelFtpd(stor_replies=(link, None, card)) as fake:
        job = put(fake, tmp_path, plan)

    assert (job.state, job.code) == ("failed", code), job.message
    assert sent(fake) == [f"{SD}/a.bin", f"{SD}/a.bin", f"{SD}/b.bin"] and on_card(fake)[f"{SD}/a.bin"] == blob(1)
    assert ("; the card is full" in job.message) is (code == "card_full"), job.message


def test_a_cut_read_back_of_a_big_file_goes_on_by_rest(tmp_path):
    big = blob(8, 6 * 1024 * 1024)
    with ModelFtpd(cut_at=("RETR", "data"), cut_bytes=2 * 1024 * 1024) as fake:
        job = put(fake, tmp_path, plan_of(tmp_path, {"big.bin": big}))

    assert job.state == "done", job.message
    assert on_card(fake) == {f"{SD}/big.bin": big} and len(sent(fake)) == 1
    assert [verb for verb, _ in lines(fake) if verb in ("RETR", "REST")] == ["RETR", "REST", "RETR"]


# ---- cancel and kill ------------------------------------------------------------------------------------------------------
def test_cancel_in_the_read_back_stops_within_one_piece(tmp_path):
    big = blob(9, 3 * 1024 * 1024)
    plan = plan_of(tmp_path, {"big.bin": big})
    seen: list[int] = []
    with ModelFtpd() as fake:
        job = ftpjob.FtpPutJob("up-1", "n1", plan, SD, rules(fake.port, []), records=tmp_path / "records", replace="no",
                               verify="full", first_line="")  # fmt: skip
        real = job._halt_piece

        def halt_piece():
            if "RETR" in fake.verbs:
                seen.append(1)
                if len(seen) == 3:
                    job.cancel()
            return real()

        job._halt_piece = halt_piece
        job.run()

    assert job.state == "cancelled" and len(seen) == 3, job.message
    assert f"{SD}/big.bin" not in fake.files and "RNTO" not in fake.verbs and "DELE" not in fake.verbs
    assert "1 temporary or old files" in job.message or job.snapshot()["leftovers"] == 1


def test_a_latch_after_the_first_file_stops_every_further_change(tmp_path):
    latch: list[str] = []
    with ModelFtpd() as fake:
        fake.on_command = lambda verb, arg: verb == "RNTO" and not latch and latch.append("another change is unproven")
        job = put(fake, tmp_path, plan_of(tmp_path, THREE), latch=latch)

    assert (job.state, job.code, job.files_done) == ("cancelled", "latch_set", 1), job.message
    assert sent(fake) == [f"{SD}/a.bin"] and list(fake.files) == [f"{SD}/a.bin"]


def _child(port: int, folder: str) -> None:
    base = Path(folder)
    plan, _ = scan_tree(os.path.realpath(base / "src"))
    assert plan is not None
    ftpjob.AWAKE_ARGV = ()
    ftpjob.FtpPutJob("up-1", "n1", plan, SD, rules(port, []), records=base / "records", replace="no", verify="full",
                     first_line="").run()  # fmt: skip


def test_a_kill_inside_a_rename_leaves_the_open_step_on_disk(tmp_path):
    plan_of(tmp_path, {"a.bin": blob(1)})
    context = multiprocessing.get_context("spawn")
    killed: list[int] = []
    with ModelFtpd() as fake:
        child = context.Process(target=_child, args=(fake.port, str(tmp_path)))

        def kill(verb, arg):
            if verb == "RNTO" and not killed:
                killed.append(child.pid)
                child.kill()
                child.join(10)

        fake.on_command = kill
        child.start()
        child.join(30)

    assert killed and child.exitcode != 0
    steps = ftprecord.stale_at_start(tmp_path / "records", None)
    assert [(s.op, s.path, s.job_id) for s in steps] == [("rename", f"{SD}/a.bin", "up-1")]
    assert steps[0].temp.startswith(f"{SD}/a.bin{TEMP_MARK}")
