"""The keeper's launchd job (brief UN-U1c-2b, variant A).

launchd is never asked: ``launchctl`` is a fake, HOME is the test's own, and the control tests' fixture makes every
other way out raise. Ids are made up.
"""

import functools
import os
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_unattended_control import (  # noqa: F401 - no_way_out is a fixture
    FakeClock,
    a_keeper,
    checkout,
    no_way_out,
    parts,
    said,
    valid_policy,
)
from threeds_mcp import cli
from threeds_mcp.config import state_dir
from threeds_mcp.unattended import caller, controlcmd, launchd

REAL_LAUNCHCTL = launchd._launchctl  # taken at import: conftest replaces it for every test
VARIABLES = ("THREEDS_MCP_STATE_DIR", "THREEDS_MCP_CONFIG_DIR", "THREEDS_MCP_GUARD_SOCK")
DOMAIN = f"gui/{os.getuid()}"
TARGET = f"{DOMAIN}/org.threeds-mcp.keeper"


def job_path():
    return Path(os.environ["HOME"]) / "Library" / "LaunchAgents" / "org.threeds-mcp.keeper.plist"


class Launchctl:
    """A ``launchctl`` with one job. ``answers[verb]``: an exit code, (code, stdout, stderr) or an exception to raise."""

    def __init__(self, *, loaded=False, **answers):
        self.calls, self.loaded, self.answers = [], loaded, answers

    def __call__(self, args):
        self.calls.append(list(args))
        verb = args[0]
        answer = self.answers.get(verb)
        if isinstance(answer, BaseException):
            raise answer
        if answer is None:
            answer = 113 if verb == "print" and not self.loaded else 0
            self.loaded = {"bootstrap": True, "bootout": False}.get(verb, self.loaded)
        code, out, err = answer if isinstance(answer, tuple) else (answer, b"", b"")
        return subprocess.CompletedProcess(args, code, out, err)

    def verbs(self):
        return [call[0] for call in self.calls]


@pytest.fixture
def launchctl(monkeypatch):
    def install(**given):
        fake = Launchctl(**given)
        monkeypatch.setattr(launchd, "_launchctl", fake)
        return fake

    return install


@pytest.fixture(autouse=True)
def plain_shell(monkeypatch):
    """None of the three variables is set; their folders then lie under the temp HOME."""
    for name in VARIABLES:
        monkeypatch.delenv(name)
    assert str(state_dir()).startswith(os.environ["HOME"])


def write_job():
    job_path().parent.mkdir(parents=True)
    job_path().write_bytes(b"made up")


def test_job_what_launchd_reads(launchctl, monkeypatch):
    """Red when a key of the job differs, the log is made by launchd, or the job is loaded another way."""
    fake = launchctl()
    seen = []

    def at_load(args):
        if args[0] == "bootstrap":
            seen.append((state_dir() / "keeper.log").stat().st_mode & 0o777)
        return fake(args)

    monkeypatch.setattr(launchd, "_launchctl", at_load)
    way = launchd.LaunchdWay()
    assert way.wanted() is False
    way.start()
    assert way.wanted() is True
    with job_path().open("rb") as handle:
        job = plistlib.load(handle)
    root = str(Path(__file__).resolve().parents[1])
    assert job == {
        "Label": "org.threeds-mcp.keeper",
        "ProgramArguments": [sys.executable, "-m", "threeds_mcp", "guard", "--unattended"],
        "WorkingDirectory": root,
        "RunAtLoad": True,
        "ProcessType": "Interactive",
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 60,
        "ExitTimeOut": 60,
        "StandardErrorPath": str(state_dir() / "keeper.log"),
    }
    assert Path(sys.executable).is_absolute() and Path(job["StandardErrorPath"]).is_absolute()
    assert job_path().stat().st_mode & 0o777 == 0o644
    assert [path.name for path in job_path().parent.iterdir()] == [job_path().name]  # no temporary file is left
    assert seen == [0o600]
    assert fake.calls == [["print", TARGET], ["bootstrap", DOMAIN, str(job_path())]]


def test_p10b_on_on_off_through_the_command_line(launchctl, monkeypatch, tmp_path, capsys):
    """Red when `off` leaves the job file, or `on` loads the job twice."""
    fake = launchctl()
    policy = tmp_path / "policy"
    policy.write_bytes(b"made up")
    before = (policy.read_bytes(), policy.stat().st_mtime_ns)

    def load():
        policy.read_bytes()
        return valid_policy()

    clock = FakeClock()
    monkeypatch.delenv("CLAUDE_CODE_CHILD_SESSION", raising=False)
    monkeypatch.setattr(caller, "process_table", lambda: f"{os.getpid()} 1 /made/up/python3\n")  # who asks: a person
    monkeypatch.setattr(controlcmd, "Parts", functools.partial(
        controlcmd.Parts, load=load, root=checkout(tmp_path), ask=lambda sock: a_keeper() if fake.loaded else None,
        clock=clock, sleep=clock.sleep, alive=lambda pid: False))  # fmt: skip

    def run(command):
        assert cli.main(["unattended", command]) == 0
        return capsys.readouterr().out.splitlines()

    assert run("on") == ["running after 0 s"]
    assert job_path().is_file() and fake.verbs() == ["print", "bootstrap"]
    assert run("on") == ["already runs"]
    assert fake.verbs() == ["print", "bootstrap"]
    assert run("off") == ["the keeper has stopped", "delete the policy file to forbid it for good"]
    assert not job_path().exists() and fake.verbs() == ["print", "bootstrap", "bootout"]
    assert fake.calls[-1] == ["bootout", TARGET]
    assert (policy.read_bytes(), policy.stat().st_mtime_ns) == before


@pytest.mark.parametrize("shown, calls", [
    (b"\tstate = spawn scheduled\n", [["bootout", TARGET], ["bootstrap", DOMAIN]]),
    (b"\tstate = running\n\tpid = 1\n", [["kickstart", TARGET]]),
])
def test_after_a_kill_the_loaded_job_is_started_at_once(launchctl, tmp_path, shown, calls):
    """Red when `on` sees the job and does nothing, waits a minute in `kickstart`, or unloads one that has a process."""
    write_job()
    fake = launchctl(loaded=True, print=(0, shown, b""))
    made = parts(way=launchd.LaunchdWay(), root=checkout(tmp_path),
                 ask=lambda sock: a_keeper() if {"kickstart", "bootstrap"} & set(fake.verbs()) else None)  # fmt: skip
    assert controlcmd.on(made) == 0
    assert [call[:2] for call in fake.calls] == [["print", TARGET], *calls]


@pytest.mark.parametrize("answer, note, code", [
    ((0, b"\tstate = running\n\tpid = 1\n", b""), "a keeper runs that this job did not start", 1),
    ((0, f"\tpid = {os.getpid()}\n".encode(), b""), None, 0),
    ((0, b"\tstate = waiting\n", b""), "the job's process is not known", 0),
    (113, "the job's process is not known", 0),
    (subprocess.TimeoutExpired("launchctl", 20), "the job's process is not known", 0),
])
def test_pid_is_it_the_jobs_keeper(launchctl, answer, note, code):
    """Red when only the socket is asked."""
    launchctl(print=answer)
    made = parts(way=launchd.LaunchdWay(), ask=lambda sock: a_keeper(os.getpid()))
    assert controlcmd.status(made) == code
    assert said(made)[2] == (note or "policy: valid, 12 days left")


def test_slow_bootout_a_stop_that_takes_long(launchctl):
    """Red when the call's timeout ends `off`."""
    write_job()
    launchctl(bootout=subprocess.TimeoutExpired("launchctl", 20))
    clock, kills = FakeClock(), []
    made = parts(way=launchd.LaunchdWay(), clock=clock, ask=lambda sock: a_keeper(),
                 kill=lambda *args: kills.append(args), alive=lambda pid: clock.now < 5)  # fmt: skip
    assert controlcmd.off(made) == 0
    assert clock.now == 5 and len(kills) == 1 and not job_path().exists()
    assert said(made)[0] == "the keeper has stopped"


def test_a_job_that_is_still_stopping_is_not_taken_for_one_that_runs(launchctl, tmp_path):
    """Red when `on` starts a job that is ending: launchd answers 0 and nothing runs afterwards."""
    fake = launchctl(loaded=True, print=(0, b"\tstate = SIGTERMed\n\tpid = 1\n", b""))
    clock = FakeClock()
    made = parts(way=launchd.LaunchdWay(), clock=clock, root=checkout(tmp_path), ask=lambda sock: None)
    assert controlcmd.on(made) == 1
    assert said(made) == ["the keeper is still stopping: run on again in a minute. Nothing was started."]
    assert fake.verbs() == ["print"] and not job_path().exists() and clock.now == 0


def test_an_off_during_the_load_leaves_no_job(launchctl, monkeypatch, tmp_path):
    """Red when the job stays loaded after both commands said that it is off."""
    fake = launchctl()

    def off_comes_first(args):
        if args[0] == "bootstrap":  # the other command's `off`: its file goes, its bootout finds no job yet
            job_path().unlink()
        return fake(args)

    monkeypatch.setattr(launchd, "_launchctl", off_comes_first)
    made = parts(way=launchd.LaunchdWay(), root=checkout(tmp_path), ask=lambda sock: None)
    assert controlcmd.on(made) == 1
    assert fake.verbs() == ["print", "bootstrap", "bootout"] and not fake.loaded


STAYS_ON = ". It stays switched on and starts at the next login; to take that back: 3ds-mcp unattended off"


@pytest.mark.parametrize("answers, sentence", [
    ({"bootstrap": (5, b"", b"Bootstrap failed: 5: made up\n")},
     "launchctl bootstrap failed (5): Bootstrap failed: 5: made up" + STAYS_ON),
    ({"print": subprocess.TimeoutExpired("launchctl", 20)}, "launchctl print did not answer in 20 s"),
    ({"bootstrap": OSError(2, "made up")}, "launchctl bootstrap could not be run (error 2)" + STAYS_ON),
])
def test_refused_by_macos_a_job_that_cannot_be_loaded(launchctl, tmp_path, answers, sentence):
    """Red when the answer of the call is not read: `on` then waits 30 s."""
    launchctl(**answers)
    clock = FakeClock()
    made = parts(way=launchd.LaunchdWay(), clock=clock, root=checkout(tmp_path), ask=lambda sock: None)
    assert controlcmd.on(made) == 1
    assert said(made) == [sentence] and clock.now == 0


@pytest.mark.parametrize("name", VARIABLES)
def test_elsewhere_variables_launchd_will_not_see(launchctl, monkeypatch, tmp_path, name):
    """Red when the check goes: the keeper would look in other folders."""
    fake = launchctl()
    monkeypatch.setenv(name, str(tmp_path / "other"))
    made = parts(way=launchd.LaunchdWay(), root=checkout(tmp_path), ask=lambda sock: None)
    assert controlcmd.on(made) == 1
    assert said(made) == [f"{name} is set in this shell and launchd does not pass it on to the keeper: "
                          "unset it, then run on again. Nothing was started."]  # fmt: skip
    assert fake.calls == [] and not job_path().exists()


@pytest.mark.parametrize("name", VARIABLES)
def test_off_with_the_folders_elsewhere_touches_nothing(launchctl, monkeypatch, tmp_path, name):
    """Red when the check goes: ``off`` would ask another folder's keeper and unload the owner's real job."""
    fake = launchctl(loaded=True)
    write_job()
    monkeypatch.setenv(name, str(tmp_path / "other"))
    made = parts(way=launchd.LaunchdWay(), root=checkout(tmp_path), ask=lambda sock: None)
    assert controlcmd.off(made) == 1
    assert said(made) == [f"{name} is set in this shell and launchd does not pass it on to the keeper: "
                          "unset it, then run off again. Nothing was stopped."]  # fmt: skip
    assert fake.calls == [] and job_path().exists()


def test_unwant_a_job_that_is_not_loaded_is_no_error(launchctl):
    """Red when every answer but 0 of `bootout` is an error, or none is."""
    fake = launchctl(bootout=3)
    launchd.LaunchdWay().unwant()
    assert fake.verbs() == ["bootout", "print"]
    launchctl(loaded=True, bootout=(5, b"", b"made up"))
    with pytest.raises(controlcmd.StartError) as stop:
        launchd.LaunchdWay().unwant()
    assert str(stop.value) == "launchctl bootout failed (5): made up"


def test_launchctl_is_run_closed_and_with_a_time_limit(monkeypatch):
    """Red when the path, the closed stdin, the read output or the time limit goes."""
    seen = []
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: seen.append((argv, kw)))
    REAL_LAUNCHCTL(["print", TARGET])
    argv, kw = seen[0]
    assert argv == ["/bin/launchctl", "print", TARGET]
    assert kw["stdin"] == subprocess.DEVNULL and kw["timeout"] == 20
    assert kw["stdout"] == kw["stderr"] == subprocess.PIPE
