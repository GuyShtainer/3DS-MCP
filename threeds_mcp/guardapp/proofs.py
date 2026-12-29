"""The tests on purpose (GUI-SITTING-PLAN 1.7): the buttons that make the proof rows full control needs.

A row is written only when the machine's own reading shows that the thing happened AND the owner then says Yes. A click
alone writes nothing, and neither does a reading alone.

The caller reads the keeper's status every 0.5 s (``controlcmd.ask``) and gives it to ``tick``. ``kill`` and ``wifi`` act
4 s into a play on n3dsxl, only if that same play still runs under the same keeper process. ``front`` waits for the note a
server leaves when it refuses a press because an unlisted app is in front (``note_refused``), and for no play at all.
``restart`` needs no play: it restarts once, forced, with testapp open, and reads the console before and after.

``arm``, ``click``, ``tick`` and ``cancel`` never wait for a console: what talks to one runs through ``spawn``.
"""

from __future__ import annotations

import json
import os
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from threeds_mcp.config import console_state_dir, state_dir

CONSOLE = "n1"  # the proofs are made on n3dsxl and count for n3ds: both run the same module build
NAME = "n3dsxl"
ROWS = {"front": "STOP-FRONT", "kill": "STOP-KILL", "wifi": "STOP-WIFI", "restart": "SN-B9"}
LABELS = {"front": "Test: an app is in front", "kill": "Test: stop the keeper on purpose",
          "wifi": "Test: Wi-Fi off for 20 seconds", "restart": "Test: restart with testapp open"}  # fmt: skip
QUESTIONS = {
    "front": f"Did the chat say its press was refused, and did nothing move on {NAME}?",
    "kill": f"Does the counter on {NAME} stand still?",
    "wifi": f"Does the counter on {NAME} stand still?",
    "restart": f"Did {NAME} restart and come back?",
}
WAITING = {
    "front": f"Open a built-in app on {NAME}, then tell the chat: open. It presses DOWN.",
    "kill": "Tell the chat: clicked. It presses X for 9 seconds.",
    "wifi": "Tell the chat: clicked. It presses X for 9 seconds.",
    "restart": f"{NAME} is being restarted. Do not touch it.",
}
ARM_WAIT_S = 120.0  # an armed button waits this long for its play
ACT_AFTER_S = 4.0
GAP_S = 1.5  # two readings further apart cannot say that the same play ran between them
KILL_WAIT_S = 75.0  # "a new keeper within about 60 s"
WIFI_CUT_S = 20
WIFI_WAIT_S = 60.0
RESTART_LIMIT_S = 120.0
ANSWER_WAIT_S = 600.0
RUN_TIMEOUT_S = 10.0
PROOF_FILE = "proofs.json"
REFUSED_NOTE = "front-refused.json"  # in the console's folder
MAX_BYTES = 4096
WIFI_CUT = Path(__file__).resolve().parents[2] / "tools" / "wifi_cut.sh"
NOTHING = "Nothing was done."
NO_FULL_CONTROL = "Full control cannot be turned on. Tell the chat."


# --- the small files -------------------------------------------------------------


def _read(path: Path) -> dict[str, Any]:
    """The JSON object in ``path``; empty for a missing, linked, too large or damaged file."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as handle:
            data = handle.read(MAX_BYTES + 1)
        value = json.loads(data.decode("utf-8")) if len(data) <= MAX_BYTES else {}
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _write(path: Path, value: dict[str, Any]) -> None:
    """Replace ``path`` with ``value`` (0600, temporary file, rename). Raises ``OSError``."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(value, handle)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def note_refused(folder: Path, wall: Callable[[], float] = time.time) -> None:
    """Called by a server that just refused a press because an unlisted app is in front; ``folder`` is the console's.
    Never raises: a note that cannot be written only makes the front test fail."""
    try:
        _write(Path(folder) / REFUSED_NOTE, {"at": wall()})
    except OSError:
        pass


def _stored() -> dict[str, dict[str, Any]]:
    rows = _read(state_dir() / PROOF_FILE).get("rows")
    return {k: v for k, v in rows.items() if k in ROWS.values() and isinstance(v, dict)} if isinstance(rows, dict) else {}


def rows() -> dict[str, Any]:
    """The passed tests as ``{row id: ProofRow(date, build)}``, the form the signed rules hold."""
    from threeds_mcp.unattended.policy import ProofRow  # late: a server imports this module only for its note

    found = {}
    for row, entry in _stored().items():
        build = entry.get("build")
        try:
            passed = date.fromisoformat(entry.get("date"))
        except (TypeError, ValueError):
            continue
        if type(build) is int and build > 0:
            found[row] = ProofRow(passed, build)
    return found


def _keep(row: str, entry: dict[str, Any] | None) -> None:
    """Set or (``None``) drop one row. Raises ``OSError``."""
    stored = _stored()
    if entry is None:
        if stored.pop(row, None) is None:
            return
    else:
        stored[row] = entry
    _write(state_dir() / PROOF_FILE, {"v": 1, "rows": stored})


# --- what the machine says -------------------------------------------------------


@dataclass(frozen=True)
class _Seen:
    """One keeper status, as far as the tests use it, about n3dsxl."""

    pid: int
    latched: bool
    playing: bool
    others_playing: bool
    actions: tuple[str, ...]


def _seen(status: Any) -> _Seen | None:
    """None when ``status`` is not a keeper's answer that says all of it (``controlcmd.Answer``)."""
    if status is None or not status.is_keeper or type(status.pid) is not int:
        return None
    ids, actions = status.reply.get("ids"), status.reply.get("last_actions")
    if not isinstance(ids, dict) or not isinstance(actions, list):
        return None
    mine = ids.get(CONSOLE)
    if not isinstance(mine, dict) or not all(isinstance(mine.get(key), bool) for key in ("latched", "playing")):
        return None
    if len(ids) > 1:
        actions = [a.removeprefix(f"{CONSOLE}: ") for a in actions if str(a).startswith(f"{CONSOLE}: ")]
    others = any(not isinstance(e, dict) or e.get("playing") is not False for k, e in ids.items() if k != CONSOLE)
    return _Seen(status.pid, mine["latched"], mine["playing"], others, tuple(str(a) for a in actions))


def _new_play(before: tuple[str, ...], now: tuple[str, ...]) -> bool:
    """True when the console's action lines hold a play that was not there before (one too short to be seen running)."""
    return sum(a.startswith("play:") for a in now) > sum(a.startswith("play:") for a in before)


def _wifi_device() -> str | None:
    done = subprocess.run(["/usr/sbin/networksetup", "-listallhardwareports"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, timeout=2.0, check=True)  # fmt: skip
    found = re.search(r"Hardware Port: (?:Wi-Fi|AirPort)\nDevice: ([A-Za-z0-9]+)\n", done.stdout)
    return found.group(1) if found else None


def _wifi_on() -> bool | None:
    """The real state of the Mac's Wi-Fi; None when it cannot be read in time."""
    try:
        device = _wifi_device()
        if device is None:
            return None
        done = subprocess.run(["/usr/sbin/networksetup", "-getairportpower", device], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, text=True, timeout=2.0, check=True)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return None
    state = done.stdout.strip()
    return True if state.endswith(": On") else False if state.endswith(": Off") else None


def _cut_wifi() -> bool:
    """Start ``tools/wifi_cut.sh``: it turns Wi-Fi on again by itself. False when it did not start."""
    try:
        done = subprocess.run(["/bin/sh", str(WIFI_CUT), str(WIFI_CUT_S)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=RUN_TIMEOUT_S, check=False)  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return False
    return done.returncode == 0


def _kill(pid: int) -> None:
    if pid <= 1 or pid == os.getpid():  # never a process group, launchd or this app
        raise OSError("not a keeper's process number")
    os.kill(pid, signal.SIGKILL)


def _freeze_parts() -> Any:
    from threeds_mcp.unattended import freeze  # late: it loads the link and the server's parts

    return freeze.Parts(console_state_dir(CONSOLE), CONSOLE)


def _testapp_ids() -> tuple[str, ...]:
    from threeds_mcp.unattended import policy

    title = policy.load_installed(today=date.today()).titles.get("testapp")
    return title.title_ids if title is not None else ()


def _spawn(work: Callable[[], None]) -> None:
    threading.Thread(target=work, name="proofs", daemon=True).start()


@dataclass(frozen=True)
class ProofParts:
    """Every source and effect; the defaults are the real ones."""

    clock: Callable[[], float] = field(default_factory=lambda: time.monotonic)
    wall: Callable[[], float] = field(default_factory=lambda: time.time)
    today: Callable[[], date] = field(default_factory=lambda: date.today)
    kill: Callable[[int], None] = field(default_factory=lambda: _kill)
    cut_wifi: Callable[[], bool] = field(default_factory=lambda: _cut_wifi)
    wifi_on: Callable[[], bool | None] = field(default_factory=lambda: _wifi_on)
    console: Callable[[], Any] = field(default_factory=lambda: _freeze_parts)  # ``freeze.Parts`` of n3dsxl
    testapp_ids: Callable[[], tuple[str, ...]] = field(default_factory=lambda: _testapp_ids)
    spawn: Callable[[Callable[[], None]], None] = field(default_factory=lambda: _spawn)


class _Failed(Exception):
    """The test did not pass; the message is for the owner."""


class Proofs:
    """One test at a time. ``phase``: ``idle``; ``armed`` (waits for its moment); ``watching`` (reads what follows);
    ``asking`` (the reading was good, the owner's Yes or No is wanted). ``text`` is what the card says now."""

    def __init__(self, parts: ProofParts | None = None) -> None:
        self.parts = parts or ProofParts()
        self._mutex = threading.RLock()
        self._generation = 0  # what a thread of an earlier test brings is dropped
        self.phase, self.kind, self.text = "idle", "", ""
        self._clear()

    def _clear(self) -> None:
        self._since = 0.0  # when this phase began
        self._armed_wall = 0.0
        self._base: _Seen | None = None  # the first reading after the click
        self._start: _Seen | None = None  # the reading that first showed the play
        self._last = 0.0  # when the last reading came
        self._build: int | None = None
        self._saw_off = self._back_on = self._locked = False

    def _go(self, phase: str, text: str) -> None:
        self.phase, self.text, self._since = phase, text, self.parts.clock()

    def _end(self, text: str) -> None:
        self._generation += 1
        self.phase, self.text = "idle", text
        self._clear()

    def _fail(self, text: str) -> None:
        """The thing was tried and did not pass: an earlier pass of this test no longer counts."""
        try:
            _keep(ROWS[self.kind], None)
        except OSError:
            text += " The old result could not be removed."
        self._end(text)

    # -- the person's acts -----------------------------------------------------------
    def arm(self, kind: str) -> tuple[bool, str]:
        """A test button was clicked. Writes and sends nothing by itself."""
        if kind not in ROWS:
            return False, f"No such test. {NOTHING}"
        with self._mutex:
            if self.phase != "idle":
                return False, f"A test is running already. {NOTHING}"
            self._generation += 1
            self._clear()
            self.kind, self._armed_wall = kind, self.parts.wall()
            generation = self._generation
            self._go("watching" if kind == "restart" else "armed", WAITING[kind])
        if kind == "restart":
            self.parts.spawn(lambda: self._restart(generation))
        else:
            self.parts.spawn(lambda: self._read_build(generation))
        return True, self.text

    def cancel(self) -> str:
        """Cancel, and also Stop, Off, Take over and Quit: no row from this try. What was sent cannot be called back."""
        with self._mutex:
            if self.phase == "idle":
                return ""
            sent = self.phase == "watching"
            self._end("Cancelled. A cut or restart that was sent still ends by itself." if sent else f"Cancelled. {NOTHING}")
            return self.text

    def answer(self, yes: bool) -> tuple[bool, str]:
        """The owner's Yes or No after a good reading; the only place a row is written."""
        with self._mutex:
            if self.phase != "asking":
                return False, "NOT COUNTED. Nothing is asked."
            if not yes:
                self._fail(f"Not recorded. {NO_FULL_CONTROL}")
                return True, self.text
            if self._build is None:
                self._fail(f"NOT recorded: the module build of {NAME} could not be read. Run the test again.")
                return False, self.text
            entry = {"date": self.parts.today().isoformat(), "build": self._build, "at": self.parts.wall()}
            try:
                _keep(ROWS[self.kind], entry)
            except OSError:
                self._end("NOT recorded: the result could not be written. Tell the chat.")
                return False, self.text
            self._end(f"Passed: {LABELS[self.kind].removeprefix('Test: ')}.")
            return True, self.text

    # -- the readings ----------------------------------------------------------------
    def tick(self, status: Any) -> None:
        """One keeper status (``controlcmd.Answer`` or None), every 0.5 s while a test runs."""
        with self._mutex:
            now = self.parts.clock()
            if self.phase == "asking":
                if now - self._since > ANSWER_WAIT_S:
                    self._fail(f"No answer, so it is not recorded. {NO_FULL_CONTROL}")
                return
            if self.phase == "idle" or self.kind == "restart":
                return
            seen = _seen(status)
            if self.phase == "armed":
                if self._base is None:
                    self._baseline(seen)
                elif self.kind == "front":
                    self._watch_front(seen)
                else:
                    self._watch_play(seen, now)
                self._last = now
            elif self.kind == "kill":
                self._watch_kill(seen, now)
            else:
                self._watch_wifi(seen, now)

    def _baseline(self, seen: _Seen | None) -> None:
        if seen is None:
            self._end(f"The keeper does not answer. {NOTHING}")
        elif seen.latched:
            self._end(f"{NAME} is locked already. Unlock it first. {NOTHING}")
        elif seen.playing:
            self._end(f"Something is being pressed on {NAME} already. {NOTHING}")
        else:
            self._base = seen

    def _watch_front(self, seen: _Seen | None) -> None:
        base = self._base
        assert base is not None
        if seen is None or seen.pid != base.pid or seen.latched:
            self._fail(f"The keeper changed or {NAME} locked during the test: it failed, tell the chat.")
        elif seen.playing or _new_play(base.actions, seen.actions):
            self._fail(f"A press was played on {NAME}: the test failed, tell the chat.")
        elif self._refused():
            self._go("asking", QUESTIONS["front"])
        elif self.parts.clock() - self._since > ARM_WAIT_S:
            self._end(f"No refused press was seen in 2 minutes. {NOTHING}")

    def _refused(self) -> bool:
        at = _read(console_state_dir(CONSOLE) / REFUSED_NOTE).get("at")
        return isinstance(at, int | float) and self._armed_wall <= at <= self.parts.wall()

    def _watch_play(self, seen: _Seen | None, now: float) -> None:
        base, start = self._base, self._start
        assert base is not None
        same = seen is not None and seen.pid == base.pid and not seen.latched
        if start is None:
            if not same:
                self._end(f"The keeper changed or {NAME} locked. {NOTHING}")
            elif seen.playing:
                self._start, self._since = seen, now
            elif _new_play(base.actions, seen.actions):
                self._end(f"The presses were too short for this test. {NOTHING}")
            elif now - self._since > ARM_WAIT_S:
                self._end(f"No presses came in 2 minutes. {NOTHING}")
            return
        if not same or not seen.playing or seen.actions != start.actions or now - self._last > GAP_S:
            self._end(f"The presses ended or changed before 4 seconds. {NOTHING}")
        elif now - self._since >= ACT_AFTER_S:
            if seen.others_playing:
                self._end(f"Another console is being pressed. {NOTHING}")
            else:
                self._act(seen)

    def _act(self, seen: _Seen) -> None:
        try:
            _keep(ROWS[self.kind], None)  # a new try: the old pass no longer counts
            if self.kind == "kill":
                self.parts.kill(seen.pid)
            elif not self.parts.cut_wifi():
                raise OSError("the cut did not start")
        except OSError:
            self._end(f"The test could not be started. {NOTHING}")
            return
        self._go("watching", "The keeper was stopped. Waiting for a new one." if self.kind == "kill"
                 else "Wi-Fi is off for 20 seconds.")  # fmt: skip

    def _watch_kill(self, seen: _Seen | None, now: float) -> None:
        assert self._base is not None
        if seen is not None and seen.pid != self._base.pid and seen.latched:
            self._go("asking", QUESTIONS["kill"])
        elif now - self._since > KILL_WAIT_S:
            if seen is None:
                self._fail("No new keeper answered: the test failed, tell the chat.")
            elif seen.pid == self._base.pid:
                self._fail("The keeper was not stopped: the test failed, tell the chat.")
            else:
                self._fail(f"{NAME} is not locked: the test failed, tell the chat.")

    def _watch_wifi(self, seen: _Seen | None, now: float) -> None:
        assert self._base is not None
        state = self.parts.wifi_on()
        self._saw_off = self._saw_off or state is False
        self._back_on = self._back_on or (self._saw_off and state is True)
        if seen is not None and seen.pid != self._base.pid:
            self._fail("The keeper was started anew: the test failed, tell the chat.")
            return
        self._locked = self._locked or (seen is not None and seen.latched)
        if self._back_on and self._locked:
            self._go("asking", QUESTIONS["wifi"])
        elif now - self._since > WIFI_WAIT_S:
            if not self._saw_off:
                self._fail("Wi-Fi was not seen off: the test failed, tell the chat.")
            elif not self._back_on:
                self._fail("Wi-Fi was not seen on again. Turn it on in the menu bar, then tell the chat.")
            else:
                self._fail(f"{NAME} is not locked: the test failed, tell the chat.")

    # -- what talks to the console ---------------------------------------------------
    def _read_build(self, generation: int) -> None:
        try:
            status = self.parts.console().look()
        except Exception:  # noqa: BLE001 - the thread boundary: an unread build refuses the Yes later
            status = None
        with self._mutex:
            if generation == self._generation and status is not None:
                self._build = status.build

    def _restart(self, generation: int) -> None:
        try:
            build = self._restart_once(generation)
        except _Failed as exc:
            with self._mutex:
                if generation == self._generation:
                    self._end(str(exc))
            return
        except Exception as exc:  # noqa: BLE001 - the thread boundary: say the type, never a message (it can hold a path)
            with self._mutex:
                if generation == self._generation:
                    self._fail(f"The restart test failed ({type(exc).__name__}). Tell the chat.")
            return
        with self._mutex:
            if generation == self._generation:
                self._build = build
                self._go("asking", QUESTIONS["restart"])

    def _restart_once(self, generation: int) -> int:
        """One forced restart with testapp open, through ``freeze``; the module build when the console then reads as it
        must. ``_Failed`` otherwise."""
        from threeds_mcp.server.gate import module_update_latch
        from threeds_mcp.server.machinelock import MachineLock
        from threeds_mcp.unattended import freeze

        console = self.parts.console()
        listed = self.parts.testapp_ids()
        lock = MachineLock(console.directory)
        if lock.acquire() is not None:
            raise _Failed(f"A chat is using {NAME}. {NOTHING}")
        try:
            before = console.look()
            if before is None:
                raise _Failed(f"{NAME} does not answer. {NOTHING}")
            if before.running_title is None or f"{before.running_title:016X}" not in listed:
                raise _Failed(f"testapp is not open on {NAME}. {NOTHING}")
            if before.debugger_arm != 0:
                raise _Failed(f"The debugger is on. {NOTHING}")
            if before.uptime_s < freeze.MIN_UPTIME_S:
                raise _Failed(f"{NAME} started a moment ago. Wait 3 minutes. {NOTHING}")
            if module_update_latch(console.directory) is not None:
                raise _Failed(f"A module update is not settled. {NOTHING}")
            with self._mutex:
                if generation != self._generation:  # Cancel or Stop came: send nothing
                    raise _Failed(NOTHING)
                _keep(ROWS["restart"], None)
            start = self.parts.clock()
            outcome = freeze._restart(console, force=True, status=before)  # noqa: SLF001 - no rules allow it before this test
            after = console.look() if outcome.kind == "restarted" else None
            took = self.parts.clock() - start
        finally:
            lock.release()
        good = (after is not None and before.boot_count is not None and after.boot_count == before.boot_count + 1
                and after.running_title == 0 and after.debugger_arm == 0 and took <= RESTART_LIMIT_S)  # fmt: skip
        if not good:
            raise _Failed(f"{NAME} did not come back as it must after the restart: the test failed, tell the chat.")
        return after.build

    # -- the card ----------------------------------------------------------------------
    def view(self) -> dict[str, object]:
        """The card "Tests on purpose": ``title``, ``body``, ``lines`` (the passed tests) and ``buttons``."""
        from threeds_mcp.guardapp.cards import Button  # late, as in ``rows``

        with self._mutex:
            if self.phase == "asking":
                buttons = (Button("proof_yes", "Yes", True), Button("proof_no", "No", place="second"))
            elif self.phase != "idle":
                buttons = (Button("cancel", "Cancel", place="second"),)
            else:
                buttons = tuple(Button(f"test_{kind}", label, True) for kind, label in LABELS.items())
            passed = rows()
            lines = tuple(f"Passed {passed[row].passed_on:%d %b}: {LABELS[kind].removeprefix('Test: ')}"
                          for kind, row in ROWS.items() if row in passed)  # fmt: skip
            return {"title": "Tests on purpose", "body": self.text, "lines": lines, "buttons": buttons}

    def click(self, button: str) -> tuple[bool, str]:
        """A click on a button of ``view``."""
        if button.startswith("test_"):
            return self.arm(button.removeprefix("test_"))
        if button == "cancel":
            return True, self.cancel()
        if button in ("proof_yes", "proof_no"):
            return self.answer(button == "proof_yes")
        return False, "NOT COUNTED. That card is gone."


# --- the one of this process -----------------------------------------------------

_default: Proofs | None = None


def current() -> Proofs:
    """The one test state of this process."""
    global _default
    if _default is None:
        _default = Proofs()
    return _default


def arm(kind: str) -> tuple[bool, str]:
    return current().arm(kind)


def tick(status: Any) -> None:
    current().tick(status)


def cancel() -> str:
    return current().cancel()
