"""``jobs``: the keeper's child processes (brief UN-U3c-2 part 2, rows K13, K13b and K18a).

The children are small real Python processes that print a made-up line. Each test names the change that must turn it red."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests.test_guard_engine import FakeClock
from threeds_mcp.unattended import jobs, maint

LINE = {"job": "recover", "console": "n1", "outcome": "pass", "park": "", "reason": "", "serials": ["cefa52a361c05007"],
        "ledger_ids": [], "ledger": "ok", "classes": ["input"], "checks": [], "started": 1700000000.0,
        "ended": 1700000000.0, "boot_count": 8}


def line(**changes: Any) -> str:
    return json.dumps({**LINE, **changes})


def child(code: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-I", "-c", code], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL)


def printing(*lines: str, then: str = "") -> subprocess.Popen[bytes]:
    return child(f"import sys\nfor text in {list(lines)!r}: print(text)\nsys.stdout.flush()\n{then}")


def job_of(process: subprocess.Popen[bytes], clock: Any = time.monotonic, sleep_clock: Any = time.monotonic) -> jobs.Job:
    return jobs.Job(process, clock, sleep_clock, job="recover", console_id="n1")


def finished(job: jobs.Job) -> jobs.Job:
    deadline = time.monotonic() + 60
    while job.running():
        assert time.monotonic() < deadline, "the job did not end"
        time.sleep(0.01)
    return job


def test_k13_one_good_line_is_taken():
    """The control of the rows below."""
    job = finished(job_of(printing(line()), sleep_clock=lambda: 42.0))
    assert job.line == LINE and job.ended_at == 42.0


@pytest.mark.parametrize("lines", [(line(), line()), (line(console="o3"),), (), (line(boot_count=True),)],
                         ids=["two-lines", "another-console", "no-line", "boot-count-true"])
def test_k13_a_bad_child_gives_no_line(lines):
    """Red when a line is taken on trust."""
    job = finished(job_of(printing(*lines)))
    assert job.line is None and job.ended_at is not None


@pytest.mark.parametrize("text", [line(job="other"), line(outcome="passed"), line(park="made_up"), line(park=None),
                                  line(boot_count="8"), line(serials="x"), line(ledger_ids=None), line(classes={}),
                                  line(checks=1), json.dumps({k: v for k, v in LINE.items() if k != "boot_count"}),
                                  "[1]", "{"])
def test_k13_every_part_of_the_form_is_checked(text):
    """Red when one condition of the form is dropped."""
    assert jobs._parse_line(text.encode(), "recover", "n1") is None  # noqa: SLF001


def test_k13_a_line_may_park_and_say_no_count():
    good = line(park="console_silent", boot_count=None, outcome="fail")
    assert jobs._parse_line(good.encode(), "recover", "n1") == json.loads(good)  # noqa: SLF001


@pytest.mark.real_time
def test_k13_a_child_that_hangs_past_the_cap_is_killed(monkeypatch):
    """Red when the cap does not kill."""
    monkeypatch.setattr(jobs, "JOB_CAP_S", 2.0)
    process = printing(line(), then="import time; time.sleep(120)")
    job = finished(job_of(process))
    assert job.line is None and process.returncode == -signal.SIGKILL


def test_k13b_a_sleep_during_the_job_is_seen():
    """Red when the two clocks are swapped."""
    clock, sleep_clock = FakeClock(), FakeClock()
    job = finished(job_of(printing(line()), clock, sleep_clock))
    clock.advance(5.0)
    sleep_clock.advance(5.0)
    assert not job.slept()
    sleep_clock.advance(60.0)
    assert job.slept()


@pytest.mark.real_time
def test_k13b_end_kills_a_child_that_ignores_the_signal(tmp_path: Path):
    """Red when nothing is killed after the wait."""
    ready = tmp_path / "ready"
    process = printing(line(), then="import pathlib, signal, time\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                                    f"pathlib.Path({str(ready)!r}).touch()\ntime.sleep(120)")
    job = job_of(process)
    deadline = time.monotonic() + 60
    while not ready.exists():
        assert time.monotonic() < deadline
        time.sleep(0.01)
    started = time.monotonic()
    job.end()
    assert time.monotonic() - started < jobs.TERMINATE_WAIT_S + jobs.READER_WAIT_S + 0.5
    job.terminate()
    job.end()
    assert process.poll() == -signal.SIGKILL and not job.running() and job.line is None


def test_k13b_end_on_an_ended_child_drops_its_result():
    """Red when the result is kept after ``terminate``."""
    job = finished(job_of(printing(line())))
    assert job.line is not None
    job.terminate()
    job.end()
    job.end()
    assert job.line is None


@pytest.mark.parametrize(("neutral", "tail"), [(True, ["--neutral", "yes"]), (False, ["--neutral", "no"]), (None, [])])
def test_k18a_the_command(monkeypatch, neutral, tail):
    """Red when an argument is lost."""
    seen: list[tuple[list[str], dict[str, Any]]] = []
    monkeypatch.setattr(jobs.subprocess, "Popen", lambda argv, **kwargs: seen.append((argv, kwargs)) or "child")
    assert jobs.start_child("recover", "o3", neutral) == "child"
    assert seen == [([sys.executable, "-m", "threeds_mcp", "maint", "recover", "--console", "o3", *tail],
                     {"stdin": subprocess.DEVNULL, "stdout": subprocess.PIPE, "stderr": subprocess.DEVNULL})]


def test_r4_only_a_job_that_did_not_start_may_name_no_console(tmp_path):
    """Red when the empty name is refused, or is allowed on every line."""

    def load() -> Any:
        raise maint.unattended_policy.PolicyError("absent", "made up")

    unused: Any = None  # a refusal comes before the guard's socket, its mode and the parts
    sources = maint.Sources(load=load, enabled_ids=lambda: ("n1",), connect=unused, mode=unused, parent=os.getpid,
                            folder=lambda _ident: tmp_path, parts=unused)  # fmt: skip
    text = maint.recover_console("n1", True, sources).line()
    taken = jobs._parse_line(text.encode(), "recover", "n1")  # noqa: SLF001
    assert taken is not None and taken["console"] == "" and taken["reason"] == "policy_absent"
    assert jobs._parse_line(line(console="").encode(), "recover", "n1") is None  # noqa: SLF001


def test_r11_the_programs_own_child_answers_in_the_line_form(isolated_env, monkeypatch):
    """Red when the command or the line form changes. No policy is installed here, so the job does not start."""
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).parents[1]))
    process = jobs.start_child("recover", "n1", True)
    job = job_of(process)
    try:
        deadline = time.monotonic() + 20
        while job.running():
            assert time.monotonic() < deadline, "the job did not end"
            time.sleep(0.01)
        taken = job.line  # read before ``end``, which drops it
    finally:
        job.end()
    assert taken is not None and taken["outcome"] == maint.NOT_STARTED and process.returncode == 2

