"""The fix round after the as-built review of the upload job (docs/rosalina-mcp/reviews/FULL-FTP-B-REVIEW.md). Each test is red
without its fix. The helpers and the fake clock are test_fullftp_put's."""

from __future__ import annotations

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.files.test_fullftp_put import SD, Away, blob, lines, plan_of, put, rules, sent, stand_ins  # noqa: F401 - fixture
from tests.server_helpers import build
from threeds_mcp.files import ftpjob, ftprecord
from threeds_mcp.files.ftpput import OLD_SUFFIX

TWO = {"a.bin": blob(1), "b.bin": blob(2)}
A = f"{SD}/a.bin"


def half_up(fake: ModelFtpd, tmp_path, plan) -> None:
    """``a.bin`` goes up, then the job is stopped by a latch before ``b.bin``."""
    latch: list[str] = []
    fake.on_command = lambda verb, arg: verb == "RNTO" and not latch and latch.append("stop here")
    job = put(fake, tmp_path, plan, latch=latch)
    assert (job.state, job.files_done) == ("cancelled", 1), job.message
    fake.on_command = None


# ---- M1 -------------------------------------------------------------------------------------------------------------------
def test_m1_a_finished_file_that_changed_on_the_card_is_never_counted_done(tmp_path):
    plan = plan_of(tmp_path, TWO)
    with ModelFtpd() as fake:
        half_up(fake, tmp_path, plan)
        fake.files[A], fake.mtimes[A] = blob(7), "20270101000000"  # other bytes, the same size
        job = put(fake, tmp_path, plan)
        assert (job.state, job.code) == ("failed", "exists") and fake.files[A] == blob(7), job.message
        job = put(fake, tmp_path, plan, replace="yes")
        assert job.state == "done" and fake.files == {A: TWO["a.bin"], f"{SD}/b.bin": TWO["b.bin"]}, job.message


def test_m1_a_finished_file_with_another_time_but_the_same_bytes_is_read_and_kept(tmp_path):
    plan = plan_of(tmp_path, TWO)
    with ModelFtpd() as fake:
        half_up(fake, tmp_path, plan)
        fake.mtimes[A] = "20270101000000"
        fake.commands.clear()
        job = put(fake, tmp_path, plan)
        assert job.state == "done" and "1 already there" in job.message, job.message
        assert ("RETR", A) in lines(fake) and sent(fake) == [f"{SD}/b.bin"]


# ---- M2 -------------------------------------------------------------------------------------------------------------------
OLD_BYTES = blob(8, 50_000)


@pytest.mark.parametrize("stop", ["cancel", "latch"])
@pytest.mark.parametrize("second", [False, True], ids=["first rename", "second rename"])
def test_m2_a_stop_and_a_drop_at_a_swaps_rename_still_leave_a_file_at_the_name(tmp_path, stand_ins, stop, second):
    """The answer to a rename is lost, the job is stopped at that moment, the console is back 6 s later."""
    plan, away, latch, back = plan_of(tmp_path, {"a.bin": blob(1)}), Away(), [], []
    at = (lambda arg: arg == A) if second else (lambda arg: arg.endswith(OLD_SUFFIX))
    with ModelFtpd({A: OLD_BYTES}, {"/3ds", SD}, cut_at=("RNTO", "after", at)) as fake:
        job = ftpjob.FtpPutJob("up-1", "n1", plan, SD, rules(fake.port, latch, open=away.opener(fake.port)),
                               records=tmp_path / "records", replace="yes", verify="full", first_line="")  # fmt: skip

        def drop(verb, arg):
            if verb == "RNTO" and at(arg) and not back:
                back.append(stand_ins.t + 6.0)
                away.gone = True
                job.cancel() if stop == "cancel" else latch.append("another change is unproven")

        def return_later(now):
            if back and now >= back[0]:
                away.gone = False

        fake.on_command = drop
        stand_ins.hooks.append(return_later)
        job.run()

    assert back and job.state != "unknown", job.message
    assert fake.files[A] == (blob(1) if second else OLD_BYTES), sorted(fake.files)
    assert latch == ([] if stop == "cancel" else ["another change is unproven"])


# ---- M3 -------------------------------------------------------------------------------------------------------------------
def test_m3_a_latch_that_could_not_be_written_keeps_the_record_for_the_next_start(tmp_path):
    """``on_unknown`` answers False, as ``Gate.latch_from_thread`` does when both latch writes fail."""
    said: list[str] = []
    with ModelFtpd({A: OLD_BYTES}, {"/3ds", SD}, cut_at=("RNTO", "after", lambda a: a.endswith(OLD_SUFFIX)),
                   refuse_reconnect=True) as fake:  # fmt: skip
        job = put(fake, tmp_path, plan_of(tmp_path, {"a.bin": blob(1)}), replace="yes", on_unknown=lambda why: said.append(why) or False)

    assert job.state == "unknown" and said, job.message
    assert [step.path for step in ftprecord.stale_at_start(tmp_path / "records", None)] == [A]


def test_m3_the_gate_says_whether_its_job_latch_is_on_disk(monkeypatch):
    def full(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    h = build()
    assert h.gate.latch_from_thread("first") is True
    monkeypatch.setattr(h.rig.guard, "latch_pending", full)
    assert h.gate.latch_from_thread("second") is False


# ---- minor 1 --------------------------------------------------------------------------------------------------------------
def test_minor_refused_files_give_a_code_and_nothing_sent_is_not_done(tmp_path):
    def may(op, path, exists):
        return "the rules say no" if path.endswith("a.bin") else None

    with ModelFtpd({A: OLD_BYTES}, {"/3ds", SD}) as fake:
        job = put(fake, tmp_path, plan_of(tmp_path, {"a.bin": blob(1)}), replace="yes", may_change=may)
        assert (job.state, job.code) == ("failed", "files_refused"), job.message
        job = put(fake, tmp_path, plan_of(tmp_path, TWO, "two"), replace="yes", may_change=may, job_id="up-2")
        assert (job.state, job.code) == ("done", "files_refused") and fake.files[f"{SD}/b.bin"] == TWO["b.bin"], job.message


# ---- minor 4 --------------------------------------------------------------------------------------------------------------
def test_minor_the_latch_text_carries_no_title_id(tmp_path):
    said: list[str] = []
    folder = "/3ds/0004000000AABBCC"
    with ModelFtpd({f"{folder}/a.bin": OLD_BYTES}, {"/3ds", folder}, cut_at=("RNTO", "after", lambda a: a.endswith(OLD_SUFFIX)),
                   refuse_reconnect=True) as fake:  # fmt: skip
        job = put(fake, tmp_path, plan_of(tmp_path, {"a.bin": blob(1)}), replace="yes", sd=folder, on_unknown=said.append)

    assert job.state == "unknown" and said and "/3ds/<id>/a.bin" in said[0] and "0004000000AABBCC" not in said[0], said


# ---- minor 6 --------------------------------------------------------------------------------------------------------------
def test_minor6_a_temporary_name_is_on_disk_before_its_file_and_a_later_run_removes_it(tmp_path, stand_ins):
    plan, seen = plan_of(tmp_path, {"a.bin": blob(1)}), []
    records, old = tmp_path / "records", f"{SD}/gone.bin.mcp-ftp-aaaaaa"
    ftprecord.write_done(records, "n1", ftprecord.DoneList({}, {}, [old]))
    with ModelFtpd({old: b"half"}, {"/3ds", SD}) as fake:

        def look(verb, arg):
            if verb == "STOR":
                seen.append(arg in ftprecord.read_done(records, "n1").temps)

        fake.on_command = look
        job = put(fake, tmp_path, plan)
    assert job.state == "done" and seen == [True], job.message
    assert fake.files == {A: blob(1)}, sorted(fake.files)
