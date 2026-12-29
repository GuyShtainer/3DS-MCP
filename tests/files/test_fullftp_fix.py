"""The fix round after the as-built review of the upload job (docs/rosalina-mcp/reviews/FULL-FTP-B-REVIEW.md). Each test is red
without its fix. The helpers and the fake clock are test_fullftp_put's."""

from __future__ import annotations

from tests.fakes.ftpd_model import ModelFtpd
from tests.files.test_fullftp_put import SD, Away, blob, lines, plan_of, put, rules, sent, stand_ins  # noqa: F401 - fixture
from threeds_mcp.files import ftpjob, ftprecord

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
