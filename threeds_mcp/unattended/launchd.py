"""What starts the keeper on this Mac: a launchd job of the user (UNATTENDED-PLAN 3.1; `tools/lnprobe` showed that a
program launchd starts reaches the console).

The keeper is wanted exactly while the job file is there. launchd starts it at login and again after an end that was not
clean, a refused start included, once a minute.
"""

from __future__ import annotations

import os
import plistlib
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from threeds_mcp.config import ENV_CONFIG_DIR, ENV_GUARD_SOCK, ENV_STATE_DIR, state_dir
from threeds_mcp.guard import clean_text
from threeds_mcp.unattended.controlcmd import StartError

LABEL = "org.threeds-mcp.keeper"
LAUNCHCTL = "/bin/launchctl"
LAUNCHCTL_TIMEOUT_S = 20.0
THROTTLE_S = 60  # the least time between two starts
EXIT_TIMEOUT_S = 60  # a stop may wait 40 s for a phone message on its way
ELSEWHERE = (ENV_STATE_DIR, ENV_CONFIG_DIR, ENV_GUARD_SOCK)  # launchd does not pass a shell's variables on
PID_LINE = re.compile(rb"^\s*pid = (\d+)\s*$", re.MULTILINE)  # of `print`, whose text is no interface
STOPPING_LINE = re.compile(rb"^\s*state = SIGTERMed\s*$", re.MULTILINE)  # asked to end, and its process still lives
STILL_STOPPING = "the keeper is still stopping: run on again in a minute. Nothing was started."
STAYS_ON = "It stays switched on and starts at the next login; to take that back: 3ds-mcp unattended off"
OTHER_KEEPER = "a keeper runs that this job did not start"
PID_NOT_KNOWN = "the job's process is not known"


def job_file() -> Path:
    """The job's file in the user's LaunchAgents folder."""
    return Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"


def _launchctl(args: list[str]) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run([LAUNCHCTL, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=LAUNCHCTL_TIMEOUT_S, check=False)  # fmt: skip


def _domain() -> str:
    return f"gui/{os.getuid()}"


def _target() -> str:
    return f"{_domain()}/{LABEL}"


def _call(*args: str) -> subprocess.CompletedProcess[bytes]:
    """One ``launchctl`` call, whatever it answers; StartError when it cannot be run or does not answer."""
    try:
        return _launchctl(list(args))
    except subprocess.TimeoutExpired as exc:
        raise StartError(f"launchctl {args[0]} did not answer in {LAUNCHCTL_TIMEOUT_S:.0f} s") from exc
    except OSError as exc:
        raise StartError(f"launchctl {args[0]} could not be run (error {exc.errno})") from exc


def _failed(verb: str, done: subprocess.CompletedProcess[bytes]) -> StartError:
    answer = (done.stderr or done.stdout).decode("utf-8", "replace").strip()
    return StartError(f"launchctl {verb} failed ({done.returncode}): {clean_text(answer) or 'it said nothing'}")


def _job() -> dict[str, Any]:
    return {
        "Label": LABEL,
        "ProgramArguments": [sys.executable, "-m", "threeds_mcp", "guard", "--unattended"],
        "WorkingDirectory": str(Path(__file__).resolve().parents[2]),  # this checkout
        "RunAtLoad": True,
        "ProcessType": "Interactive",  # else timers run up to 414 ms late (measured) and a late tick ends a play
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": THROTTLE_S,
        "ExitTimeOut": EXIT_TIMEOUT_S,
        "StandardErrorPath": str(state_dir() / "keeper.log"),
    }


def _write_job() -> None:
    """Make the log (0600, before launchd would make it for everyone to read), then the job file, whole or not at all."""
    log = state_dir() / "keeper.log"
    log.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.fchmod(fd, 0o600)
    finally:
        os.close(fd)
    path = job_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{LABEL}.", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o644)
            plistlib.dump(_job(), handle)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def _same_folders(command: str, done: str) -> None:
    """Raise ``StartError`` when this shell looks in other folders than the job does."""
    for name in ELSEWHERE:
        if os.environ.get(name):
            raise StartError(f"{name} is set in this shell and launchd does not pass it on to the keeper: "
                             f"unset it, then run {command} again. Nothing was {done}.")  # fmt: skip


class LaunchdWay:
    """``controlcmd.StartWay`` with a launchd job."""

    def wanted(self) -> bool:
        """True when the job file is there."""
        return job_file().exists()

    def start(self) -> None:
        """Write the job file, then load the job. One that is loaded without a process is loaded anew: ``kickstart`` would
        wait until ``THROTTLE_S`` after the last start (58 s, measured 2026-12-28), a new load starts at once. ``on`` has
        seen before that no keeper holds the lock. A job that is still stopping is left alone: ``kickstart`` answers 0
        there and nothing runs afterwards (measured). Raises ``StartError``; after a failed load the file stays, so the
        keeper stays wanted, and the sentence says so."""
        _same_folders("on", "started")
        shown = _call("print", _target())
        loaded = shown.returncode == 0
        if loaded and STOPPING_LINE.search(shown.stdout):
            raise StartError(STILL_STOPPING)
        try:
            _write_job()
        except OSError as exc:
            raise StartError(f"the job file cannot be written (error {exc.errno}). Nothing was started.") from exc
        try:
            self._load(running=loaded and PID_LINE.search(shown.stdout) is not None, loaded=loaded)
        except StartError as exc:
            raise StartError(f"{exc}. {STAYS_ON}") from exc

    def _load(self, *, running: bool, loaded: bool) -> None:
        if running:
            args = ("kickstart", _target())  # never -k: that would stop a keeper that runs
        else:
            if loaded:
                _call("bootout", _target())  # what it answers does not matter: a job still there fails the next call
            args = ("bootstrap", _domain(), str(job_file()))
        done = _call(*args)
        if done.returncode != 0:
            raise _failed(args[0], done)
        if not job_file().exists():  # an `off` came during the load and may have found no job to unload
            _call("bootout", _target())

    def unwant(self) -> None:
        """Remove the job file, then unload the job. Raises ``StartError``. A job that is not loaded is no error, and
        nor is an unload that takes longer than the call's time. It asks the keeper to end and does not wait for that
        (measured 2026-12-28; the manual does not say): ``off`` waits. With a variable of ``ELSEWHERE`` set nothing is
        done: ``off`` would ask the keeper of another folder and unload the owner's real job."""
        _same_folders("off", "stopped")
        try:
            job_file().unlink(missing_ok=True)
        except OSError as exc:
            raise StartError(f"the job file cannot be removed (error {exc.errno})") from exc
        try:
            done = _launchctl(["bootout", _target()])
        except subprocess.TimeoutExpired:
            return
        except OSError as exc:
            raise StartError(f"launchctl bootout could not be run (error {exc.errno})") from exc
        if done.returncode != 0 and _call("print", _target()).returncode == 0:  # it is still loaded
            raise _failed("bootout", done)

    def job_note(self, pid: int) -> tuple[str, bool]:
        """What ``launchctl print`` says about process ``pid``: nothing when it is the job's."""
        try:
            done = _launchctl(["print", _target()])
        except (OSError, subprocess.TimeoutExpired):
            return PID_NOT_KNOWN, True
        found = PID_LINE.search(done.stdout) if done.returncode == 0 else None
        if found is None:
            return PID_NOT_KNOWN, True
        return ("", True) if int(found[1]) == pid else (OTHER_KEEPER, False)
