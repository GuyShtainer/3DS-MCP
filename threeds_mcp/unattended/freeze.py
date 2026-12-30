"""What may be done with a stuck console, and one restart done right (UNATTENDED-PLAN revision 4, 4.1 and 4.2).

``read_records`` reads the console's folder, ``decide`` names one step (it writes nothing; of the outside it reads only the
guard app's switches, before a forced restart), ``restart_console`` carries the steps out.
Nothing here clears a latch or writes a park: a park's reason (``park.HAND_STEPS``) is returned to the caller.

The restart note (``restart-note.json``) says a restart was sent and the console has not been seen since. A console that waits
for the A press starts no link and so looks as silent as a dead one; the note tells the two apart.
"""

from __future__ import annotations

import contextlib
import functools
import json
import math
import os
import threading
import time
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from datetime import date
from pathlib import Path

from threeds_mcp.gdb import catchrecord
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server import poweroff, radiorecord, releaserecord
from threeds_mcp.server.gate import module_update_latch
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, read_entries
from threeds_mcp.server.linkrun import default_link_factory
from threeds_mcp.server.results import Reason
from threeds_mcp.unattended import policy as unattended_policy
from threeds_mcp.unattended import positions as switches

NOTE_FILE = "restart-note.json"
PAUSED_AFTER_S = 180.0  # a restart this long ago with no answer: the console waits for A (its boot marker lives up to 120 s)
SILENT_S = 120.0  # silence with no note that is waited out before the one connect
LOGIN_WAIT_S = 10.0  # after a connect that passes: the time for one more login
POWER_SENDING_S = poweroff.SENDING_MAX_S  # how long a power off still being sent counts as on purpose
MIN_UPTIME_S = 130  # no restart sooner after a start than the boot marker lives
CALL_CAP_S = 600.0
_STOPPED = Reason.CATCH_LOST_STOPPED.value
_CHANGED = "changed"


# --------------------------------------------------------------------------------------------------------- the note
@dataclass(frozen=True)
class RestartNote:
    sent: float  # Mac wall seconds
    boot_count: int | None  # the console's count before the restart; None: not known


def write_note(directory: Path, note: RestartNote) -> None:
    """Write the note whole: mode 0600, a temp name, fsync, rename. Raises ``OSError``."""
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    temp = directory / f"{NOTE_FILE}.{os.getpid()}.{threading.get_ident()}.tmp"
    try:
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump({"sent": note.sent, "boot_count": note.boot_count}, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, directory / NOTE_FILE)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def read_note(directory: Path) -> RestartNote | None:
    """The note, or None when it is absent or unreadable (it only chooses between two hand steps that both name the A press)."""
    try:
        data = json.loads((directory / NOTE_FILE).read_text(encoding="utf-8"))
        sent, boot_count = data["sent"], data["boot_count"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None
    if type(sent) not in (int, float) or not math.isfinite(sent) or not (boot_count is None or type(boot_count) is int):
        return None
    return RestartNote(float(sent), boot_count)


def drop_note(directory: Path) -> None:
    """Delete the note; a missing one is fine. Raises ``OSError``."""
    (directory / NOTE_FILE).unlink(missing_ok=True)


def settle_note(directory: Path, boot_count: int | None, now: float) -> None:
    """The console answered: drop the note when its count went up, or when the note is too old for a console that answers to
    be waiting for A. Raises ``OSError``."""
    note = read_note(directory)
    if note is None:
        return
    restarted = boot_count is not None and note.boot_count is not None and boot_count > note.boot_count
    if restarted or now - note.sent > PAUSED_AFTER_S:
        drop_note(directory)


# --------------------------------------------------------------------------------------------- facts and the decision
@dataclass(frozen=True)
class Facts:
    needed: bool  # a call failed or a latch stands: somebody wants this console
    stopped: bool  # an app may stand stopped under the debugger
    deliberate: bool  # the console is off the air on purpose (Wi-Fi off, network release)
    trial_open: bool  # a module update is open
    note: RestartNote | None
    silent_s: float | None = None  # None: it answered
    connects: bool | None = None  # None: not tried
    status: frames.Status | None = None  # None: silent


@dataclass(frozen=True)
class Step:
    kind: str  # "none", "wait", "connect", "restart", "force" or "park"
    wait_s: float = 0.0
    park: str = ""  # a key of ``park.HAND_STEPS``


def _stopped(directory: Path, console_id: str) -> bool:
    try:
        os.lstat(catchrecord.record_path(console_id, directory))
        return True  # readable or not: a damaged record must count
    except FileNotFoundError:
        pass
    except OSError:
        return True
    for name in (GUARD_LATCH_FILE, PENDING_LATCH_FILE):
        for entry in read_entries(directory / name) or []:  # every reason, not only the first
            if getattr(entry, "cls", "") == _STOPPED or entry.text.startswith(_STOPPED):
                return True
    return False


def _deliberate(directory: Path, now: float) -> bool:
    """A damaged record of any kind is not "on purpose": better one park too many than a dead console nobody hears of."""
    if poweroff.on_purpose(directory, now, POWER_SENDING_S):  # switched off on purpose (POWER-OFF-PLAN 6)
        return True
    if radiorecord.off_in_force(directory, lambda: now) and not os.path.lexists(radiorecord.bad_path(directory)):
        return True
    try:
        release = releaserecord.read_record(directory)
    except releaserecord.ReleaseUnreadable:
        return False
    return release is not None and not releaserecord.past_due(release, now)


def read_records(directory: Path, console_id: str, *, needed: bool, now: float) -> Facts:
    """The facts the console's folder holds; no link is touched. A damaged Wi-Fi off record is set aside, as the gate does."""
    return Facts(needed=needed, stopped=_stopped(directory, console_id), deliberate=_deliberate(directory, now),
                 trial_open=module_update_latch(directory) is not None, note=read_note(directory))


def decide(facts: Facts, policy: unattended_policy.Policy | None, console_id: str, now: float) -> Step:
    """The one next step; the first rule that fits wins. ``policy`` None (none that holds) allows no forced restart, and
    neither does the guard app's switch for restarting with an app open when it is not On."""
    if not facts.needed:
        return Step("none")
    if facts.stopped:
        return Step("park", park="debugger_stopped")
    if facts.deliberate:
        return Step("none")
    status = facts.status
    if status is None:
        return _decide_silent(facts, now)
    if facts.trial_open:
        return Step("park", park="module_update_open")
    if status.uptime_s < MIN_UPTIME_S:
        return Step("wait", wait_s=MIN_UPTIME_S - status.uptime_s)
    if status.running_title == 0:
        return Step("restart")
    if not _may_force(policy, console_id, status.running_title):
        return Step("park", park="app_open")
    if status.debugger_arm != 0:  # None too: not known to be off
        return Step("park", park="debugger_stopped")
    return Step("force")


def _decide_silent(facts: Facts, now: float) -> Step:
    if facts.note is not None:
        age = now - facts.note.sent
        return Step("park", park="boot_paused") if age >= PAUSED_AFTER_S else Step("wait", wait_s=PAUSED_AFTER_S - age)
    silent = facts.silent_s or 0.0
    if silent < SILENT_S:
        return Step("wait", wait_s=SILENT_S - silent)
    if facts.connects is None:
        return Step("connect")
    if facts.connects and silent < SILENT_S + LOGIN_WAIT_S:
        return Step("wait", wait_s=SILENT_S + LOGIN_WAIT_S - silent)
    return Step("park", park="console_silent")


def _may_force(policy: unattended_policy.Policy | None, console_id: str, title: int | None) -> bool:
    if policy is None or title is None:
        return False
    listed = any(f"{title:016X}" in app.title_ids for app in policy.titles.values())
    return listed and unattended_policy.allows(policy, console_id, "reboot_open_app") and _restart_open_on(policy, console_id)


def _restart_open_on(policy: unattended_policy.Policy, console_id: str) -> bool:
    """The guard app's switch for restarting with an app open. No file: as before there were switches, unless the rules
    give full control. A broken file: no."""
    positions = switches.load()
    if positions.state == switches.MISSING:
        return not policy.full_control
    return switches.level(positions, policy, console_id, "restart_open", True) == switches.ON


# ------------------------------------------------------------------------------------------------------ carrying out
def _load_policy() -> unattended_policy.Policy:
    return unattended_policy.load_installed(today=date.today())


@dataclass
class Parts:
    """The sources and effects of ``restart_console``. A source left None is the real one for ``console_id``."""

    directory: Path  # the console's folder
    console_id: str
    load: Callable[[], unattended_policy.Policy] = _load_policy
    look: Callable[[], frames.Status | None] | None = None  # one STATUS; None: silent
    connect: Callable[[], bool] | None = None  # one TCP connect, nothing sent
    # arguments: force, and the boot count that was looked at; FAILED or REFUSED ``changed``: it is not sent
    reboot: Callable[[bool, int], link.Settled] | None = None
    sleep: Callable[[float], None] = time.sleep
    clock: Callable[[], float] = time.monotonic
    wall: Callable[[], float] = time.time

    def __post_init__(self) -> None:
        self.look = self.look or self._real_look
        self.connect = self.connect or self._real_connect
        self.reboot = self.reboot or self._real_reboot

    def _target(self) -> link.LinkTarget | None:
        return link.default_link_target(self.console_id)

    def _real_look(self) -> frames.Status | None:
        if (target := self._target()) is None:
            return None
        with default_link_factory(target) as lk:
            settled = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
        return settled.value if settled.kind is link.ResultKind.OK else None

    def _real_connect(self) -> bool:
        target = self._target()
        return target is not None and radiorecord.connect_only(target.host, target.port, link.CONNECT_TIMEOUT_S)

    def _real_reboot(self, force: bool, boot_count: int, *, proof_titles: frozenset[str] | None = None) -> link.Settled:
        """STATUS and REBOOT on one login: a console that started again since the look is left alone. A forced restart also
        asks again, of that STATUS and the policy as it is now, for everything it was allowed for. ``proof_titles`` is
        set by ``restart_for_proof`` alone: the open app must then be one of them, in place of what the rules allow."""
        if (target := self._target()) is None:
            return link.Settled(link.ResultKind.REFUSED, "not_paired", "no link key is stored")
        with default_link_factory(target) as lk:
            settled = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
            if settled.kind is not link.ResultKind.OK:
                return settled  # not looked at, so nothing is sent (and no second login is opened for it)
            status: frames.Status = settled.value  # type: ignore[assignment]
            if status.boot_count != boot_count or status.uptime_s < MIN_UPTIME_S:
                return link._refused(_CHANGED, "another start of the console than the one looked at")  # noqa: SLF001
            if force and not (self._may_still_force(status.running_title, proof_titles) and status.debugger_arm == 0):
                return link._refused(_CHANGED, "what allowed a forced restart no longer holds")  # noqa: SLF001
            return lk.reboot(force)

    def _may_still_force(self, title: int | None, proof_titles: frozenset[str] | None) -> bool:
        if proof_titles is None:
            return _may_force(_policy_or_none(self), self.console_id, title)
        return title is not None and f"{title:016X}" in proof_titles


@dataclass(frozen=True)
class Outcome:
    # "none", "park", "restarted", "failed", "changed" (another start than looked at, nothing sent) or "silent" (sent, and the
    # console has not come back)
    kind: str
    park: str = ""
    detail: str = ""  # of "failed": the code or the words
    boot_before: int | None = None
    boot_after: int | None = None


def _policy_or_none(parts: Parts) -> unattended_policy.Policy | None:
    try:
        return parts.load()
    except unattended_policy.PolicyError:
        return None


def _restart(parts: Parts, *, force: bool, status: frames.Status) -> Outcome:
    before = status.boot_count
    try:
        write_note(parts.directory, RestartNote(parts.wall(), before))
    except OSError:
        return Outcome("failed", detail="the restart note could not be written")
    settled = parts.reboot(force, before)
    if settled.kind is link.ResultKind.UNKNOWN:
        return Outcome("silent", boot_before=before)
    with contextlib.suppress(OSError):  # a note left over is dropped by the next answer
        drop_note(parts.directory)
    if settled.kind is link.ResultKind.OK:  # OK means the count is one higher (``Link.reboot``)
        return Outcome("restarted", boot_before=before, boot_after=before + 1)
    if settled.code == _CHANGED:
        return Outcome("changed", boot_before=before)
    return Outcome("failed", detail=settled.code, boot_before=before)


def restart_for_proof(parts: Parts, *, title_ids: Collection[str], status: frames.Status) -> Outcome:
    """The forced restart of the guard app's own test "restart with testapp open": the one forced restart no rules can
    allow yet, because they need that test passed first. Only ``guardapp.proofs`` calls this, after Guy's click; no
    policy, server or switches file leads here. At the last look, on the login that sends it, the open app must be one
    of ``title_ids``, the debugger off, the boot count the one of ``status`` and the console long enough up."""
    reboot = functools.partial(parts._real_reboot, proof_titles=frozenset(title_ids))  # noqa: SLF001
    return _restart(replace(parts, reboot=reboot), force=True, status=status)


def restart_console(parts: Parts, *, needed: bool) -> Outcome:
    """Wait, look and at most restart once, until there is an outcome; the facts are read again after every wait. Blocking:
    ends within ``CALL_CAP_S``, and sends no restart that could not settle inside it."""
    start = parts.clock()
    silent_since: float | None = None
    connects: bool | None = None
    while True:
        facts = read_records(parts.directory, parts.console_id, needed=needed, now=parts.wall())
        if facts.needed and not facts.stopped and not facts.deliberate:
            looked_at = parts.clock()
            status = parts.look()
            if status is None:
                silent_since = looked_at if silent_since is None else silent_since
                facts = replace(facts, silent_s=parts.clock() - silent_since, connects=connects)
            else:
                silent_since = connects = None
                with contextlib.suppress(OSError):
                    settle_note(parts.directory, status.boot_count, parts.wall())
                facts = replace(facts, status=status)
        step = decide(facts, _policy_or_none(parts), parts.console_id, parts.wall())
        if step.kind == "none":
            return Outcome("none")
        if step.kind == "park":
            return Outcome("park", park=step.park)
        left = CALL_CAP_S - (parts.clock() - start)
        if step.kind == "connect":
            before = parts.clock()
            connects = parts.connect()
            silent_since += parts.clock() - before  # type: ignore[operator]  # the login wait starts when the connect ends
        elif step.kind == "wait":
            wait = max(step.wait_s, 1.0)  # never a spin on a rounding rest
            if wait > left:
                return Outcome("failed", detail="the time for one call ran out")
            parts.sleep(wait)
        elif left < link.RECONNECT_REBOOT_S:
            return Outcome("failed", detail="the time for one call ran out")
        else:
            return _restart(parts, force=step.kind == "force", status=facts.status)  # type: ignore[arg-type]
