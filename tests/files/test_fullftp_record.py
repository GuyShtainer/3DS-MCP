"""The small FTP put keeps its open step on disk (FULL-FTP-PLAN 3.4): written before each STOR and rename, gone once settled."""

from __future__ import annotations

from tests.fakes.ftpd_model import ModelFtpd
from tests.files.test_ftp_put import NEW, TEMP, X, Env, card, put
from threeds_mcp.files import ftprecord
from threeds_mcp.files.ftpput import PutEnv
from threeds_mcp.server.results import ResultClass


def with_record(env: Env, record) -> Env:
    env.put_env = PutEnv(**{**env.put_env.__dict__, "record": record})
    return env


def test_each_stor_and_rename_is_on_disk_before_it_is_sent(tmp_path):
    keep = ftprecord.put_recorder(tmp_path / "records", "n1")
    seen: list[tuple[str, str]] = []  # (command ftpd is about to run, open step on disk at that moment)
    records = tmp_path / "records"

    def look(verb: str, arg: str) -> None:
        if verb in ("STOR", "RNTO", "DELE"):
            steps = ftprecord.stale_at_start(records, None)
            seen.append((verb, f"{steps[0].op} {steps[0].path} {steps[0].temp}" if steps else ""))

    with ModelFtpd(card(), on_command=look) as fake:
        result = put(fake, with_record(Env(fake), keep))

    assert result.cls is ResultClass.OK
    assert [verb for verb, _ in seen] == ["STOR", "RNTO", "RNTO", "DELE"]
    assert [step for _, step in seen[:3]] == [f"stor {X} {TEMP}", f"rename {X} {TEMP}", f"rename {X} {TEMP}"]
    assert ftprecord.stale_at_start(records, None) == []
    assert fake.files[X] == NEW


def test_a_record_that_cannot_be_written_means_nothing_is_begun():
    def full_disk(op: str, path: str, temp: str) -> None:
        if op:
            raise OSError("no space")

    with ModelFtpd(card()) as fake:
        before = dict(fake.files)
        result = put(fake, with_record(Env(fake), full_disk))

    assert result.cls is ResultClass.FAILED and "not begun" in result.text
    assert fake.files == before and "STOR" not in fake.verbs
