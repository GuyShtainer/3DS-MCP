"""The keeper's child processes: start ``maint <job>``, read its one line, end it (UNATTENDED-PLAN 3.7).

The child is a direct one of this process, since the job checks that its parent is the process at the guard's socket. Nothing
here clears, parks or writes evidence; a line is only parsed and checked for its form.
"""

from __future__ import annotations

import contextlib
import json
import subprocess
import sys
import threading
from collections.abc import Callable
from typing import Any

from threeds_mcp.unattended import maint
from threeds_mcp.unattended.park import HAND_STEPS

JOB_CAP_S = 900.0  # the job's own cap is 600 s
TERMINATE_WAIT_S = 3.0
READER_WAIT_S = 1.0
_OUTCOMES = (maint.NOT_STARTED, maint.LOCK_HELD, maint.NONE, maint.PASS, maint.FAIL, maint.CANNOT_RUN)
_LISTS = ("serials", "ledger_ids", "classes", "checks")


def start_child(job: str, console_id: str, neutral: bool | None = None) -> subprocess.Popen[bytes]:
    """Start ``maint <job>`` for one console as a direct child with its stdout on a pipe; ``neutral`` None says nothing of
    the neutral packet. Raises ``OSError``."""
    neutral_args = [] if neutral is None else ["--neutral", "yes" if neutral else "no"]
    return subprocess.Popen([sys.executable, "-m", "threeds_mcp", "maint", job, "--console", console_id, *neutral_args],
                            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


def _names_console(line: dict[str, Any], console_id: str) -> bool:
    """A job that did not start may name no console (``""``): it refused before it took up the id. Every other line
    must name this console."""
    allowed = (console_id, "") if line.get("outcome") == maint.NOT_STARTED else (console_id,)
    return line.get("console") in allowed


def _parse_line(data: bytes, job: str, console_id: str) -> dict[str, Any] | None:
    """The line, or None unless ``data`` is one JSON object of the job's form, of this job and this console."""
    try:
        line = json.loads(data)
    except (ValueError, RecursionError):
        return None
    if not isinstance(line, dict):
        return None
    boot_count = line.get("boot_count", False)  # a missing count is not None
    good = (line.get("job") == job and _names_console(line, console_id)
            and (boot_count is None or type(boot_count) is int)
            and (_recover_form(line) if job == maint.RECOVER else _short_form(line, job)))
    return line if good else None


def _recover_form(line: dict[str, Any]) -> bool:
    park = line.get("park")
    return (line.get("outcome") in _OUTCOMES and isinstance(park, str) and (park == "" or park in HAND_STEPS)
            and all(isinstance(line.get(name), list) for name in _LISTS))


def _short_form(line: dict[str, Any], job: str) -> bool:
    bits = line.get("bits")
    return (line.get("outcome") in maint.SHORT_OUTCOMES.get(job, ()) and type(bits) is int and 0 <= bits <= 3
            and line.get("app") in maint.APPS and isinstance(line.get("reason"), str))


class Job:
    """One running child and, once it ended, its line. A daemon thread reads it and kills it at ``JOB_CAP_S``.

    ``clock`` may stand still while the machine sleeps; ``sleep_clock`` goes on through a sleep. Both count seconds."""

    def __init__(self, process: subprocess.Popen[bytes], clock: Callable[[], float], sleep_clock: Callable[[], float],
                 *, job: str, console_id: str) -> None:
        self._process = process
        self._clock = clock
        self._sleep_clock = sleep_clock
        self._job = job
        self._console_id = console_id
        self._started = clock()
        self._sleep_started = sleep_clock()
        self._line: dict[str, Any] | None = None
        self._ended_at: float | None = None
        self._dropped = False
        self._reader = threading.Thread(target=self._read, name="maint-job", daemon=True)
        self._reader.start()

    def _read(self) -> None:
        line = None
        try:
            out, _ = self._process.communicate(timeout=JOB_CAP_S)
            line = _parse_line(out, self._job, self._console_id)
        except subprocess.TimeoutExpired:
            self._process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
                self._process.communicate(timeout=READER_WAIT_S)  # reap it
        except (OSError, ValueError):  # the pipe cannot be read
            self._process.kill()
        self._line = line
        self._ended_at = self._sleep_clock()

    def running(self) -> bool:
        """True until the reader is through with the child."""
        return self._reader.is_alive()

    @property
    def line(self) -> dict[str, Any] | None:
        """The parsed line once the job ended; None before, for a line that does not count, and after ``terminate``."""
        return None if self._dropped or self.running() else self._line

    @property
    def ended_at(self) -> float | None:
        """The sleep clock when the reader had the end of the child; None before."""
        return None if self.running() else self._ended_at

    def slept(self) -> bool:
        """True when since the start the sleep clock moved more than ``STALL_S`` further than the clock."""
        from threeds_mcp.unattended.keeper import STALL_S  # late: the keeper imports the recovery, which imports this

        # the sleep clock is read second at the start and first here, so a pause between two reads never counts as a sleep
        asleep = self._sleep_clock() - self._sleep_started
        return asleep - (self._clock() - self._started) > STALL_S

    def terminate(self) -> None:
        """Send the child the signal to end and do not wait; its result is dropped from now on."""
        self._dropped = True
        with contextlib.suppress(OSError):
            self._process.terminate()

    def end(self) -> None:
        """``terminate``, wait at most ``TERMINATE_WAIT_S``, kill, and wait at most ``READER_WAIT_S`` for the reader."""
        self.terminate()
        try:
            self._process.wait(timeout=TERMINATE_WAIT_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                self._process.kill()
        self._reader.join(READER_WAIT_S)
