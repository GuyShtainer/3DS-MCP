"""``maint <job> --console ID``: the keeper's short jobs for one console (UNATTENDED-PLAN revision 4, 3.1 and 3.7).

``recover [--neutral yes|no]`` looks at a latched console and says what was found; ``disarm`` switches off what the link
left on; ``unpark-check`` reads one STATUS of a parked console. The keeper starts them. Each prints one JSON line on stdout
and ends; words go to stderr. None clears a latch, parks, restarts or presses anything, and ``recover`` writes no evidence:
the keeper does that, with the line in hand. No address, title id or latch text goes into a line.
"""

from __future__ import annotations

import calendar
import contextlib
import json
import math
import os
import socket
import sys
import time
from collections.abc import Callable, Collection
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from typing import TextIO

from threeds_mcp import consoles
from threeds_mcp.config import ConfigError, console_state_dir, guard_socket_path, validate_console_id
from threeds_mcp.guard import listener_mode, peer_pid
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armctl import release_link_armed_bits
from threeds_mcp.server.gate import module_update_latch
from threeds_mcp.server.latchfiles import (
    CATCH_STOPPED,
    GUARD_LATCH_FILE,
    PENDING_LATCH_FILE,
    Entry,
    latch_lock,
    needs_person,
    read_entries,
    write_pending,
)
from threeds_mcp.server.linkrun import default_link_factory
from threeds_mcp.server.machinelock import MachineLock
from threeds_mcp.unattended import freeze, recover, restartbound
from threeds_mcp.unattended import policy as unattended_policy
from threeds_mcp.run.unknowns import UnknownLedger

NOT_STARTED = "not_started"  # the job would not start; exit 2. Every other outcome exits 0
LOCK_HELD = "lock_held"  # somebody uses the console; the keeper does not count it as a failed try
NONE = "none"  # no latch waits
PASS = "pass"
FAIL = "fail"
CANNOT_RUN = "cannot_run"
DONE = "done"  # disarm: nothing of the link's is on any more
FAILED = "failed"  # disarm: the console said no, or could not be asked
LATCHED = "latched"  # disarm: a DISARM that may or may not have run; the latch is written
SEEN = "seen"  # unpark-check: the console answered
SILENT = "silent"
UNPROVEN = "unproven"  # disarm: a DISARM that may or may not have run, and its latch was not written: the keeper latches

RECOVER, DISARM, UNPARK_CHECK = "recover", "disarm", "unpark-check"
JOBS = (RECOVER, DISARM, UNPARK_CHECK)
# The outcomes each short job's line may name.
SHORT_OUTCOMES = {DISARM: (NOT_STARTED, LOCK_HELD, NONE, DONE, FAILED, LATCHED, UNPROVEN, CANNOT_RUN),
                  UNPARK_CHECK: (NOT_STARTED, LOCK_HELD, NONE, SEEN, SILENT, CANNOT_RUN)}
APPS = ("none", "an app", "not reported")
DISARM_BUDGET_S = 10.0


@dataclass
class Report:
    """The one line. ``outcome``: not_started, lock_held, none, pass, fail or cannot_run."""

    console: str = ""
    outcome: str = ""
    park: str = ""  # a key of ``park.HAND_STEPS``
    reason: str = ""
    serials: list[str] = field(default_factory=list)  # of the latches that waited when the checks began
    ledger_ids: list[str] = field(default_factory=list)
    ledger: str = "not_read"  # "not_read", "ok" or "corrupt"
    classes: list[str] = field(default_factory=list)
    checks: list[dict[str, object]] = field(default_factory=list)
    started: float = 0.0  # Mac wall seconds
    ended: float = 0.0
    boot_count: int | None = None  # of the last STATUS a look got; None: no look got one

    def line(self) -> str:
        return json.dumps({"job": "recover", **asdict(self)})


@dataclass
class ShortReport:
    """The one line of ``disarm`` and ``unpark-check``; ``bits`` are the ARM bits a ``disarm`` stopped."""

    job: str = ""
    console: str = ""
    outcome: str = ""
    reason: str = ""
    boot_count: int | None = None  # of the last STATUS; None: none was got
    app: str = "not reported"  # one of ``APPS``; never which app
    bits: int = 0
    started: float = 0.0  # Mac wall seconds
    ended: float = 0.0

    def line(self) -> str:
        return json.dumps(asdict(self))


def _open_link(console_id: str) -> link.Link | None:
    """The console's link, not yet connected; None when it is not paired."""
    target = link.default_link_target(console_id)
    return None if target is None else default_link_factory(target)


@dataclass
class Sources:
    """What the job reads and does; a test passes its own."""

    load: Callable[[], unattended_policy.Policy]  # the installed policy; raises PolicyError
    enabled_ids: Callable[[], Collection[str]]
    connect: Callable[[], socket.socket]  # to the guard's socket; raises OSError when nobody listens
    mode: Callable[[], str | None]  # what the listener's status says of itself
    parent: Callable[[], int]
    folder: Callable[[str], Path]  # a console's state folder
    parts: Callable[[Path, str], freeze.Parts]  # what a restart and a look use
    wall: Callable[[], float] = time.time
    open_link: Callable[[str], link.Link | None] = _open_link  # what the two short jobs use


def _connect_guard() -> socket.socket:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(1.0)
        sock.connect(str(guard_socket_path()))
    except OSError:
        sock.close()
        raise
    return sock


def default_sources() -> Sources:
    def load() -> unattended_policy.Policy:
        return unattended_policy.load_installed(today=date.today())

    return Sources(load=load, enabled_ids=consoles.enabled_ids, connect=_connect_guard,
                   mode=lambda: listener_mode(guard_socket_path()), parent=os.getppid, folder=console_state_dir,
                   parts=lambda directory, console_id: restartbound.bounded(freeze.Parts(directory, console_id, load=load)))


def _start_refusal(console_id: str | None, sources: Sources, job: str = RECOVER) -> str:
    """"" when the job may start, else a short reason. Only the keeper may start one: the policy covers this console, and
    the process at the guard's socket is our parent and calls itself unattended. ``recover`` also needs the policy to say
    recover."""
    if console_id is None:
        return "no_console_id"
    try:
        validate_console_id(console_id)
    except ConfigError:
        return "bad_console_id"
    try:
        policy = sources.load()
    except unattended_policy.PolicyError as exc:
        return f"policy_{exc.code}"
    if job == RECOVER and policy.latch.mode != "recover":
        return "latch_mode"
    if not unattended_policy.covers(policy, console_id, sources.enabled_ids()):
        return "not_covered"
    try:
        with sources.connect() as sock:
            peer = peer_pid(sock)
    except OSError:
        return "no_guard"
    if peer is None or peer != sources.parent():
        return "not_the_parent"
    return "" if sources.mode() == "unattended" else "not_a_keeper"


def _run(console_id: str | None, neutral: bool | None, sources: Sources, report: Report) -> None:
    refusal = _start_refusal(console_id, sources)
    if refusal:
        report.outcome, report.reason = NOT_STARTED, refusal
        return
    report.console = console_id  # type: ignore[assignment]  # checked: not None and of the id form
    lock = MachineLock(sources.folder(report.console))
    if lock.acquire() is not None:
        report.outcome = LOCK_HELD
        return
    try:
        _look(neutral, sources, report)
    finally:
        lock.release()


def _waiting(directory: Path) -> list[Entry]:
    """Every waiting latch of both files, read under ``latch.lock``; an unreadable file is one entry without a serial."""
    with latch_lock(directory):
        return [entry for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE) for entry in read_entries(directory / name) or []]


def _stopped_app(entry: Entry) -> bool:
    return entry.cls == CATCH_STOPPED or entry.text.startswith(CATCH_STOPPED)


def _persons_part(directory: Path, entries: list[Entry]) -> tuple[str, str]:
    """(reason, park) when only a person may go on, else ("", ""). The module update is read here, before the console is
    asked, so that it counts for a silent console too."""
    update_open = module_update_latch(directory) is not None
    if any(needs_person(entry) for entry in entries):
        if any(_stopped_app(entry) for entry in entries):
            return "needs_person", "debugger_stopped"
        return "needs_person", "module_update_open" if update_open else ""
    if update_open and any(entry.cls == "module_update" for entry in entries):
        return "", ""  # a chat's update died: the class's own check settles the open update (``recover.check_module_update``)
    return ("module_update_open", "module_update_open") if update_open else ("", "")


def _verdict(results: list[tuple[str, list[recover.Check]]]) -> str:
    """The one place ``pass`` comes from: there are classes, each has checks, and every one of them is True."""
    checks = [check for _cls, group in results for check in group]
    if any(check.ok is False for check in checks):
        return FAIL
    if results and all(group for _cls, group in results) and all(check.ok is True for check in checks):
        return PASS
    return CANNOT_RUN


def _since(directory: Path, entries: list[Entry]) -> tuple[str, list[str]]:
    """("ok" | "corrupt", the ids of the unknown calls listed since the earliest waiting latch). The list's times are cut
    to the second, so the latch's time is cut too. A latch without a time says nothing about which calls are its own."""
    state = UnknownLedger(directory).state()
    if state.corrupt:
        return "corrupt", []
    earliest = min(entry.time for entry in entries)
    if earliest <= 0:
        return "ok", []
    ids = []
    for row in state.entries:
        try:
            when = calendar.timegm(time.strptime(row["t"], "%Y-%m-%dT%H:%M:%SZ"))
        except (KeyError, TypeError, ValueError):
            continue
        if isinstance(row.get("id"), str) and when >= math.floor(earliest):
            ids.append(row["id"])
    return "ok", ids


def _noting_boot(parts: freeze.Parts, report: Report) -> freeze.Parts:
    """Wrap ``parts.look`` and return ``parts``: every STATUS it gets leaves its boot count on the line."""
    look: Callable[[], frames.Status | None] = parts.look  # type: ignore[assignment]  # set by ``__post_init__``

    def noting() -> frames.Status | None:
        status = look()
        if status is not None:
            report.boot_count = status.boot_count
        return status

    parts.look = noting
    return parts


def _look(neutral: bool | None, sources: Sources, report: Report) -> None:
    """Read what waits and judge it; the caller holds the console's lock."""
    directory = sources.folder(report.console)
    entries = _waiting(directory)
    report.serials = sorted(entry.serial for entry in entries)
    report.classes = sorted({entry.cls for entry in entries})
    if not entries:
        report.outcome = NONE
        return
    report.ledger, report.ledger_ids = _since(directory, entries)
    reason, park = _persons_part(directory, entries)
    if reason:
        report.outcome, report.reason, report.park = FAIL, reason, park
        return
    parts = _noting_boot(sources.parts(directory, report.console), report)
    run = recover.Run(parts, directory, report.console, neutral, entries, sources.folder)
    results = recover.run_checks(run, report.classes)
    report.checks = [{"class": cls, **asdict(check)} for cls, group in results for check in group]
    report.park = run.park
    if sorted(entry.serial for entry in _waiting(directory)) != report.serials:  # one came or went while we looked
        report.outcome, report.reason = FAIL, "changed"
        return
    report.outcome = _verdict(results)


def recover_console(console_id: str | None, neutral: bool | None, sources: Sources) -> Report:
    """One run of the job. ``neutral`` is what the keeper saw of its neutral packet; None: it did not say."""
    report = Report(started=sources.wall())
    try:
        _run(console_id, neutral, sources, report)
    except Exception as exc:  # any way out of a check is "cannot run", never a pass; the name alone, it holds no text
        report.outcome, report.reason = CANNOT_RUN, type(exc).__name__
        print(f"maint recover: {type(exc).__name__}", file=sys.stderr)
    report.ended = sources.wall()
    return report


def _note_status(report: ShortReport, status: frames.Status | None) -> None:
    if status is None:
        return
    report.boot_count = status.boot_count
    if status.running_title is not None:
        report.app = APPS[0] if status.running_title == 0 else APPS[1]


def _disarm(sources: Sources, report: ShortReport) -> None:
    """Stop what the link armed, never what a person switched on; the caller holds the console's lock.

    Nothing is sent for a latched console (the recovery's), a stopped app or Wi-Fi off on purpose (a person's). A job has
    no route table, so it cannot say that the console carries bytes 110 and 111: on a console that does not report them it
    switches nothing off. Arm bytes that cannot be read after it are ``none`` (``arm_unreadable``), never ``done``. A
    ``DISARM`` that cannot be proven latches; when the latch cannot be written, the outcome stays ``unproven``.
    """
    directory = sources.folder(report.console)
    facts = freeze.read_records(directory, report.console, needed=True, now=sources.wall())
    reason = "latched" if _waiting(directory) else "stopped" if facts.stopped else "deliberate" if facts.deliberate else ""
    if reason:
        report.outcome, report.reason = NONE, reason
        return
    opened = sources.open_link(report.console)
    if opened is None:
        report.outcome, report.reason = NONE, "not_paired"
        return
    with opened as lk:
        lk.set_limit(lk.clock.now() + DISARM_BUDGET_S)  # the connect and both STATUS reads end with the budget too
        problem, report.bits = release_link_armed_bits(lk, DISARM_BUDGET_S, arm_carried=False)
        status = lk.last_status
        _note_status(report, status)
    if problem is None and status is not None and None in (status.input_arm, status.debugger_arm):
        report.outcome, report.reason = NONE, "arm_unreadable"
        return
    if problem is None:
        report.outcome = DONE
        return
    report.reason = problem.code
    if problem.kind is link.ResultKind.UNKNOWN:
        report.outcome = UNPROVEN  # stays when the write below raises
        write_pending(f"keeper: DISARM could not be proven: {problem.code}", directory, console_id=report.console,
                      cls="other")
        report.outcome = LATCHED
    else:
        report.outcome = FAILED


def _unpark_check(sources: Sources, report: ShortReport) -> None:
    """One read-only STATUS and nothing else; none at all while Wi-Fi is off on purpose."""
    directory = sources.folder(report.console)
    if freeze.read_records(directory, report.console, needed=True, now=sources.wall()).deliberate:
        report.outcome, report.reason = NONE, "deliberate"
        return
    opened = sources.open_link(report.console)
    if opened is None:
        report.outcome, report.reason = NONE, "not_paired"
        return
    with opened as lk:
        settled = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
    if settled.kind is link.ResultKind.OK:
        report.outcome = SEEN
        _note_status(report, settled.value)  # type: ignore[arg-type]
    else:
        report.outcome, report.reason = SILENT, settled.code


def run_short_job(job: str, console_id: str | None, sources: Sources) -> ShortReport:
    """One run of ``disarm`` or ``unpark-check``, under the console's lock."""
    report = ShortReport(job=job, started=sources.wall())
    try:
        refusal = _start_refusal(console_id, sources, job)
        if refusal:
            report.outcome, report.reason = NOT_STARTED, refusal
        else:
            report.console = console_id  # type: ignore[assignment]  # checked: not None and of the id form
            lock = MachineLock(sources.folder(report.console))
            if lock.acquire() is not None:
                report.outcome = LOCK_HELD
            else:
                try:
                    (_disarm if job == DISARM else _unpark_check)(sources, report)
                finally:
                    lock.release()
    except Exception as exc:  # the name alone, it holds no text
        report.outcome = UNPROVEN if report.outcome == UNPROVEN else CANNOT_RUN
        report.reason = type(exc).__name__
        print(f"maint {job}: {type(exc).__name__}", file=sys.stderr)
    report.ended = sources.wall()
    return report


def run_command(console_id: str | None, neutral: str | None, out: TextIO, job: str = RECOVER) -> int:
    """The command: one line on ``out`` and nothing else (a stray print of the work goes to stderr); exit 2 when not started."""
    sources = default_sources()
    with contextlib.redirect_stdout(sys.stderr):
        report: Report | ShortReport
        if job == RECOVER:
            report = recover_console(console_id, {"yes": True, "no": False, None: None}[neutral], sources)
        else:
            report = run_short_job(job, console_id, sources)
    print(report.line(), file=out, flush=True)
    return 2 if report.outcome == NOT_STARTED else 0
