"""The guard app's own acts: check and sign the rules, switch unattended mode on and off, give back, stop under the keeper
(GUI-SITTING-PLAN sections 1.6, 3 and 4).

Everything here runs on the host's main thread except the one worker, which hands its result back through a queue. A click
only notes what to do, so it is answered at once; the work starts on the next turn of the loop. Stop and "Turn full
control off" never wait for the worker.
"""

from __future__ import annotations

import io
import queue
import threading
import tomllib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

from threeds_mcp.guardapp import sign
from threeds_mcp.guardapp.cards import Button, Sheet
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended import policycmd
from threeds_mcp.unattended import switch as switch_module
from threeds_mcp.unattended.caller import Caller

WAIT_KEEPER_S = 30.0
LOOK_AGAIN_S = 2.0  # how long what the files say (wanted, installed) is kept

CHECK = Button("check_rules", "Check the rules")
SIGN = Button("sign", "Sign these rules", True)
CLOSE = Button("close", "Close", place="second")
SWITCH_ON = Button("switch_on", "Switch unattended mode on", True)
TRY_AGAIN = Button("try_again", "Try again", True)
SWITCH_OFF = Button("switch_off", "Switch it off")
GIVE_BACK = Button("give_back", "Give back", True)
GO_ON = Button("go_on", "Go on", True)
MORE = Button("more", "More", place="second")
FULL_OFF = Button("full_off", "Turn full control off", place="alone")

KEEPER_SILENT = "Unattended mode is wanted but does not run."
NOT_ON = "Unattended mode was NOT switched on."
STOPPED = "Stopped. Nobody can press."
SENT_RESTART = "A restart that was already sent cannot be called back."


def _installed_rules() -> tuple[bool, bool]:
    """(the installed rules load, full control is on in them)."""
    try:
        pol.load_installed(today=date.today())
        loads = True
    except pol.PolicyError:
        loads = False
    try:
        full = tomllib.loads(pol.REAL_FS.read_bytes(pol.POLICY_PATH).decode("utf-8")).get("full_control") is True
        full = full and sign.off_path().stat().st_size == 0
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        full = False
    return loads, full


def _doctor_lines() -> list[str]:
    out = io.StringIO()
    policycmd.doctor(today=date.today(), out=out)
    return out.getvalue().splitlines()


def draft_path() -> Path:
    """The draft the sitting's chat writes, in the project folder this program runs from."""
    return Path(__file__).parents[2] / "rosalina-mcp" / "out" / "unattended" / "draft.toml"


@dataclass(frozen=True)
class FlowParts:
    """Every source and effect of the acts; the defaults are the real ones."""

    switch: Callable[[bool], Any] = field(
        default_factory=lambda: lambda on: switch_module.switch(on, Caller.APP))  # fmt: skip
    check: Callable[[Path], sign.Checked] = field(default_factory=lambda: sign.check)
    install: Callable[..., sign.Outcome] = field(default_factory=lambda: sign.install)
    off: Callable[..., sign.Outcome] = field(default_factory=lambda: sign.off)
    doctor: Callable[[], list[str]] = field(default_factory=lambda: _doctor_lines)
    installed: Callable[[], tuple[bool, bool]] = field(default_factory=lambda: _installed_rules)
    draft: Callable[[], Path] = field(default_factory=lambda: draft_path)
    window: Callable[[], sign.PasswordWindow] = field(default_factory=lambda: sign.PasswordWindow)


class Flows:
    """One per host: it outlives the claims."""

    def __init__(self, parts: FlowParts, *, clock: Callable[[], float], wanted: Callable[[], bool],
                 claimed: Callable[[], bool], claim: Callable[[bool], bool], let_go: Callable[[], None],
                 keeper_answers: Callable[[], bool]) -> None:  # fmt: skip
        self.parts = parts
        self.window = parts.window()
        self._clock = clock
        self._wanted = wanted
        self._claimed, self._claim, self._let_go = claimed, claim, let_go
        self._keeper_answers = keeper_answers
        self.sheet: Sheet | None = None  # pinned: it stays until a click, or until its work ends
        self._serial = 0
        self._busy = ""  # "check", "sign", "switch", "off"
        self._generation = 0  # a Stop or an Off makes what an older worker says count for nothing
        self._wait_until: float | None = None
        self._last_lines: tuple[str, ...] = ()
        self._pending: list[Callable[[], None]] = []
        self._done: queue.SimpleQueue[tuple[int, Callable[[], None]]] = queue.SimpleQueue()
        self._checked: sign.Checked | None = None
        self._seen: tuple[float, bool, tuple[bool, bool]] | None = None

    # -- what the host asks ----------------------------------------------------------
    @property
    def hold(self) -> bool:
        """True while the host must not claim the console by itself."""
        return self._busy == "switch" or self._wait_until is not None or bool(self._pending)

    @property
    def switching(self) -> bool:
        return self._busy == "switch" or self._wait_until is not None

    @property
    def password_open(self) -> bool:
        return self._busy == "sign" or self.window.open

    def close(self) -> None:
        self.window.close()

    def _files(self) -> tuple[bool, tuple[bool, bool]]:
        """(wanted, (rules load, full control)), read again every ``LOOK_AGAIN_S``."""
        now = self._clock()
        if self._seen is None or now - self._seen[0] >= LOOK_AGAIN_S:
            self._seen = (now, self._wanted(), self.parts.installed())
        return self._seen[1], self._seen[2]

    def full_on(self) -> bool:
        return self._files()[1][1]

    def home(self) -> Sheet:
        """The card of the app's own acts: the pinned one, else the small one for a quiet time."""
        if self.sheet is not None:
            return self.sheet
        wanted, (loads, full) = self._files()
        first = (GIVE_BACK,) if wanted else (SWITCH_ON,) if loads else ()
        buttons = (*first, CHECK, *((FULL_OFF,) if full else ()))
        body = ("Installed: rules with full control." if full else "Installed: rules, without full control." if loads
                else "Installed: no rules that load.")  # fmt: skip
        return Sheet(0, "Unattended mode", body=body, buttons=buttons, running=(GIVE_BACK, MORE) if wanted else (), act=self.act,
                     pinned=False)  # fmt: skip

    def tick(self) -> None:
        """Start what was clicked, take what the workers say, and watch for the keeper."""
        pending, self._pending = self._pending, []
        for start in pending:
            start()
        while not self._done.empty():
            generation, apply = self._done.get()
            if generation == self._generation:
                apply()
        if self._wait_until is None:
            return
        if self._keeper_answers():
            self._wait_until, self.sheet = None, None
        elif self._clock() >= self._wait_until:
            self._wait_until = None
            self._silent(self._last_lines)

    # -- clicks ------------------------------------------------------------------------
    def act(self, button: str) -> tuple[bool, str]:
        if button == CHECK.id:
            return self._start_later(self._check, "Checking the rules.")
        if button == SIGN.id and self._checked is not None and self._checked.ok:
            return self._start_later(self._sign, "Look for the password window.")
        if button in (SWITCH_ON.id, TRY_AGAIN.id):
            return self._start_later(self._switch_on, "Switching unattended mode on.")
        if button == SWITCH_OFF.id:
            return self._start_later(self._switch_off, "Switching unattended mode off.")
        if button in (GIVE_BACK.id, GO_ON.id):
            return self._start_later(self._give_back, "Giving the console back.")
        if button == FULL_OFF.id:
            return self._start_later(self._full_off, "Turning full control off.")
        if button == MORE.id:
            wanted, (loads, full) = self._files()
            first = () if wanted or not loads else (SWITCH_ON,)
            self._pin("Unattended mode", buttons=(*first, CHECK, *((FULL_OFF,) if full else ()), CLOSE))
            return True, ""
        if button == CLOSE.id:
            self.sheet, self._checked = None, None
            return True, ""
        return False, "NOT COUNTED. That button does nothing now."

    def _start_later(self, start: Callable[[], None], text: str) -> tuple[bool, str]:
        if self._busy and start != self._full_off:
            return False, "NOT COUNTED. The last step still runs."
        self._pending.append(start)
        return True, text

    def stopped(self) -> None:
        """A Stop while the keeper has the console or is being switched on: take it over on the next turn."""
        self._generation += 1
        self._busy, self._wait_until = "", None
        self._pending = [self._take_after_stop]

    # -- the acts ----------------------------------------------------------------------
    def _pin(self, title: str, *, body: str = "", lines: tuple[str, ...] = (), buttons: tuple[Button, ...] = (),
             headline: str = "", tone: str = "calm", first: bool = False) -> None:  # fmt: skip
        self._serial += 1
        self.sheet = Sheet(self._serial, title, body, lines, buttons, headline=headline or title, tone=tone, act=self.act,
                           first=first)  # fmt: skip

    def _work(self, kind: str, job: Callable[[], Callable[[], None]]) -> None:
        """Run ``job`` in the worker; what it returns is run on the main thread."""
        self._busy = kind
        generation = self._generation

        def run() -> None:
            try:
                then = job()
            except Exception as exc:  # the card must not stay busy; the text names no file and no address
                name = type(exc).__name__
                then = lambda: self._failed(name)  # noqa: E731

            def apply() -> None:
                self._busy = ""
                then()

            self._done.put((generation, apply))

        threading.Thread(target=run, name=f"guardapp-{kind}", daemon=True).start()

    def _failed(self, name: str) -> None:
        if not self._claimed():
            self._claim(False)
        self._pin(f"That step failed ({name}).", buttons=(CLOSE,), tone="warn")

    def _check(self) -> None:
        self._checked = None
        self._pin("Checking the rules.")
        path = self.parts.draft()

        def job() -> Callable[[], None]:
            checked = self.parts.check(path)

            def show() -> None:
                self._checked = checked
                if checked.ok:
                    self._pin("These are the rules.", body=sign.PASSWORD_HINT, lines=checked.lines, buttons=(SIGN, CLOSE))
                else:
                    self._pin("These rules cannot be signed.", lines=checked.lines, buttons=(CLOSE,), tone="warn")

            return show

        self._work("check", job)

    def _sign(self) -> None:
        checked = self._checked
        if checked is None or not checked.ok:
            return
        self._pin("The password window is open.", body=f"{sign.PASSWORD_HINT} Look for its window.")

        def job() -> Callable[[], None]:
            outcome = self.parts.install(checked, run=self.window)
            lines = tuple(self.parts.doctor())

            def show() -> None:
                self._checked, self._seen = None, None
                loads = self.parts.installed()[0]
                first = (SWITCH_ON,) if outcome.ok and loads and not self._wanted() else ()
                self._pin(outcome.text, lines=lines, buttons=(*first, CLOSE), tone="calm" if outcome.ok else "warn")

            return show

        self._work("sign", job)

    def _switch_on(self) -> None:
        self._let_go()  # the switch refuses while a window holds the console
        self._pin("Switching unattended mode on.", tone="run")

        def job() -> Callable[[], None]:
            result = self.parts.switch(True)

            def show() -> None:
                self._seen = None
                self._last_lines = tuple(result.lines)
                if result.code == 0:
                    self._await_keeper()
                elif self._wanted():
                    self._silent(self._last_lines)
                else:
                    self._claim(False)
                    self._pin(NOT_ON, lines=self._last_lines, buttons=(CLOSE,), tone="warn")

            return show

        self._work("switch", job)

    def _await_keeper(self) -> None:
        self._wait_until = self._clock() + WAIT_KEEPER_S
        self._pin("Waiting for unattended mode.", tone="run")

    def _silent(self, lines: tuple[str, ...]) -> None:
        self._pin(KEEPER_SILENT, lines=lines, buttons=(TRY_AGAIN, SWITCH_OFF), tone="warn")

    def _switch_off(self) -> None:
        self._pin("Switching unattended mode off.")

        def job() -> Callable[[], None]:
            result = self.parts.switch(False)

            def show() -> None:
                self._seen = None
                if not self._claimed():
                    self._claim(False)
                self._pin("Unattended mode is off." if result.code == 0 else "Unattended mode was NOT switched off.",
                          lines=tuple(result.lines), buttons=(CLOSE,), tone="calm" if result.code == 0 else "warn")  # fmt: skip

            return show

        self._work("switch", job)

    def _give_back(self) -> None:
        self._seen = None
        if not self._wanted():
            self.sheet = None
            return
        self._let_go()
        self._last_lines = ()
        self._await_keeper()

    def _full_off(self) -> None:
        """Never waits for the worker: what an older one says no longer counts."""
        self._generation += 1
        self._busy, self._wait_until, self._checked = "", None, None
        self._pin("Turning full control off.")

        def job() -> Callable[[], None]:
            outcome = self.parts.off(run=self.window)
            result = self.parts.switch(False)

            def show() -> None:
                self._seen = None
                if not self._claimed():
                    self._claim(True)
                lines = () if result.code == 0 else tuple(result.lines)
                body = "" if outcome.ok else "Full control is STILL in the rules."
                self._pin(outcome.text, body=body, lines=lines, buttons=(CLOSE,), tone="calm" if outcome.ok else "warn")

            return show

        self._work("off", job)

    def _take_after_stop(self) -> None:
        if self._claimed() or self._claim(True):
            buttons = (GO_ON, *((FULL_OFF,) if self.full_on() else ()))
            self._pin(STOPPED, body=SENT_RESTART, buttons=buttons, tone="warn", first=True)
        else:
            self._pin("Stopped, but the console was NOT taken.", body="Press Stop again, or POWER on the console.",
                      buttons=(CLOSE,), tone="locked")  # fmt: skip
