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

from threeds_mcp.guardapp import fulltext, pages, proofs, sign
from threeds_mcp.guardapp.cards import Button, Sheet
from threeds_mcp.config import console_state_dir, guard_socket_path
from threeds_mcp.link import client as link
from threeds_mcp.rosalina import approved, install, updatecmds
from threeds_mcp.rosalina.ledger import LedgerError, LedgerStore
from threeds_mcp.unattended import controlcmd, policycmd
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended import switch as switch_module
from threeds_mcp.unattended.caller import Caller

WAIT_KEEPER_S = 30.0
TELL_FIRST_S = 1.5  # Off waits this long for the keeper to be told, before it goes on
LOOK_AGAIN_S = 2.0  # how long what the files say (wanted, installed) is kept
TEST_TICK_S = 0.5  # how often a running test reads the keeper
FULL_DAYS = pol.MAX_TERM_DAYS
RENEW_DAYS = 14  # from this many days before the end the home card offers Renew
PROOF_CONSOLE = proofs.CONSOLE
NEEDED_ROWS = ("STOP-FRONT", "STOP-KILL", "STOP-WIFI")
# the consoles that can take an update over the link: the ones whose running build is worth recording
RECORD_CONSOLES = tuple(cid for cid in pages.NAMES if install.self_update_problem(cid) is None)
RECORD_SAID_BY = "3ds-mcp rosalina update --record-running: "

CHECK = Button("check_rules", "Check the rules")
SIGN = Button("sign", "Sign these rules", True)
CLOSE = Button("close", "Close", place="second")
SWITCH_ON = Button("switch_on", "Switch unattended mode on", True)
TRY_AGAIN = Button("try_again", "Try again", True)
SWITCH_OFF = Button("switch_off", "Switch it off")
GIVE_BACK = Button("give_back", "Let the chats go on", True)
GO_ON = Button("go_on", "Let the chats go on", True)
MORE = Button("more", "More", place="second")
FULL_OFF = Button("full_off", "Turn full control off", place="alone")
FULL_ON = Button("full_on", "Turn full control on", place="second")
RENEW = Button("renew", "Renew", True)
TURN_ON = Button("sign", "Turn it on", True)
TESTS = Button("tests", "Tests on purpose", place="second")
SAVE_PAGE = Button("save_page", "Save a wireless page", place="second")
PAGE_BUTTONS = {f"page_{ident}": ident for ident in pages.NAMES}
RECORD = Button("record", "Record a console's build")
RECORD_YES = Button("yes", "Record it", True)
RECORD_NO = Button("no", "No", place="second")

KEEPER_SILENT = "Unattended mode is wanted but does not run."
NOT_ON = "Unattended mode was NOT switched on."
STOPPED = "Stopped. Nobody can press."
SENT_RESTART = "A restart that was already sent cannot be called back."
STAYS_ACCEPTED = "A manifest accepted under full control stays accepted."
MAY_FINISH = "A play, folder copy or stream that runs now may still finish."
NEEDS_TESTS = "Full control needs the three tests first."
REPEAT_TESTS = "Repeat the three tests."


def _installed_rules() -> tuple[bool, bool]:
    """(the installed rules load, full control is on in them)."""
    try:
        pol.load_installed(today=date.today())
        loads = True
    except pol.PolicyError:
        loads = False
    raw = _raw_rules()
    try:
        full = raw.get("full_control") is True and sign.off_path().stat().st_size == 0
    except OSError:
        full = False
    return loads, full


def _only_off() -> bool:
    """The installed rules are refused for one reason: full control was switched off."""
    try:
        pol.load_installed(today=date.today())
    except pol.PolicyError as error:
        return error.code == "full_control_off"
    return False


def _raw_rules() -> dict[str, Any]:
    """The installed file as written, also when it is refused; empty when it cannot be read."""
    try:
        return tomllib.loads(pol.REAL_FS.read_bytes(pol.POLICY_PATH).decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        return {}


def _days_left() -> int | None:
    expires = _raw_rules().get("expires")
    return (expires - date.today()).days if type(expires) is date else None


def _doctor_lines() -> list[str]:
    out = io.StringIO()
    policycmd.doctor(today=date.today(), out=out)
    return out.getvalue().splitlines()


def _installed_policy() -> pol.Policy | None:
    """The installed rules as the keeper loads them; None when they do not load."""
    try:
        return pol.load_installed(today=date.today())
    except pol.PolicyError:
        return None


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
    only_off: Callable[[], bool] = _only_off
    draft: Callable[[], Path] = field(default_factory=lambda: draft_path)
    window: Callable[[], sign.PasswordWindow] = field(default_factory=lambda: sign.PasswordWindow)
    days_left: Callable[[], int | None] = field(default_factory=lambda: _days_left)
    proofs: Callable[[], proofs.Proofs] = field(default_factory=lambda: proofs.current)
    rows: Callable[[], dict[str, Any]] = field(default_factory=lambda: proofs.rows)
    build: Callable[[str], int | None] = field(default_factory=lambda: policycmd._running_build)  # noqa: SLF001
    today: Callable[[], date] = field(default_factory=lambda: date.today)
    ask: Callable[[], Any] = field(default_factory=lambda: lambda: controlcmd.ask(Path(guard_socket_path())))
    save_page: Callable[..., pages.Outcome] = field(default_factory=lambda: pages.save)
    keep_page: Callable[[str], bool] = field(default_factory=lambda: pages.keep)
    drop_page: Callable[[str, bool], bool] = field(default_factory=lambda: pages.drop)
    policy: Callable[[], pol.Policy | None] = field(default_factory=lambda: _installed_policy)
    listed: Callable[[], tuple[approved.Approved, ...]] = field(default_factory=lambda: approved.load)
    record: Callable[..., int] = field(default_factory=lambda: updatecmds.run_record_running)
    target: Callable[[str], link.LinkTarget | None] = field(default_factory=lambda: link.default_link_target)
    link_factory: Callable[[link.LinkTarget], link.Link] = field(default_factory=lambda: updatecmds.default_link_factory)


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
        self._tests_serial: int | None = None  # the sheet that shows the tests, so it follows what the test says
        self._tests_view: tuple = ()
        self._record: tuple[str, approved.Approved, Path] | None = None  # what the record card asks about
        self._offer: tuple[Button, ...] = ()  # "Turn full control on": rules load, the three tests passed, it is not on
        self._due: tuple[Button, ...] = ()  # "Renew": full control ends within RENEW_DAYS or has ended
        self._ticked = 0.0
        self._ticking = False
        self._page = ""  # the console whose page was saved last
        self._shown: tuple[str, bool] | None = None  # the picture asked about: its console, and True while it waits
        self._left: int | None = None  # days until full control ends
        self._policy: pol.Policy | None = None  # the installed rules, while full control is on
        self.full_installed: Callable[[], None] = lambda: None  # told when the big On or a Renew was installed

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
        self.cancel_tests()
        self.window.close()

    def cancel_tests(self) -> None:
        """Stop, Off, Take over and Quit: a running test writes no row."""
        self.parts.proofs().cancel()

    def _files(self) -> tuple[bool, tuple[bool, bool]]:
        """(wanted, (rules load, full control)), read again every ``LOOK_AGAIN_S``."""
        now = self._clock()
        if self._seen is None or now - self._seen[0] >= LOOK_AGAIN_S:
            self._seen = (now, self._wanted(), self.parts.installed())
            loads, full = self._seen[2]
            # After an Off the rules do not load, but On signs the whole file again: it may be offered then too.
            can = not full and (loads or self.parts.only_off())
            rows = self.parts.rows() if can else {}
            left = self._left = self.parts.days_left() if full else None
            self._policy = self.parts.policy() if full else None
            self._offer = (FULL_ON,) if can and all(row in rows for row in NEEDED_ROWS) else ()
            self._due = (RENEW,) if left is not None and left <= RENEW_DAYS else ()
        return self._seen[1], self._seen[2]

    def full_on(self) -> bool:
        return self._files()[1][1]

    # -- what the switches page shows --------------------------------------------------
    @property
    def offer_on(self) -> bool:
        """"Turn it on" may be offered: the rules load or were only switched off, the tests passed, full control is not on."""
        self._files()
        return bool(self._offer)

    @property
    def renew_due(self) -> bool:
        self._files()
        return bool(self._due)

    @property
    def days(self) -> int | None:
        """Days until full control ends; None when it is not on or the rules do not say."""
        self._files()
        return self._left

    @property
    def policy(self) -> pol.Policy | None:
        self._files()
        return self._policy

    def home(self) -> Sheet:
        """The card of the app's own acts: the pinned one, else the small one for a quiet time."""
        if self.sheet is not None:
            return self.sheet
        wanted, (loads, full) = self._files()
        first = (GIVE_BACK,) if wanted else (SWITCH_ON,) if loads else ()
        buttons = (*first, CHECK, MORE)  # full control's On, Renew and Off stand on the switches page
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
        self._follow_tests()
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
        if button in (FULL_ON.id, RENEW.id):
            return self._start_later(self._check_full, "Checking the rules.")
        if button == TESTS.id:
            self._show_tests()
            return True, ""
        if button.startswith("test_") or button in ("proof_yes", "proof_no", "cancel"):
            answer = self.parts.proofs().click(button)
            self._show_tests()
            return answer
        if button == SAVE_PAGE.id:
            self._pin("Save which wireless page?", body="Open the wireless page on that console first.",
                      buttons=(*(Button(ident, f"Save {pages.name_of(console)}", True) for ident, console in PAGE_BUTTONS.items()),
                               CLOSE))  # fmt: skip
            return True, ""
        if button in PAGE_BUTTONS:
            self._page = PAGE_BUTTONS[button]
            return self._start_later(self._save_page, "Saving the page.")
        if button == "save_again" and self._page:
            return self._start_later(lambda: self._save_page(replace=True), "Saving the page.")
        if button in ("page_ok", "page_no"):
            return self._answer_page(button == "page_ok")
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
            self._pin("Unattended mode", buttons=(*first, CHECK, *self._offer, *self._due, TESTS,
                                                  SAVE_PAGE, *((RECORD,) if self._has_approved() else ()),
                                                  *((FULL_OFF,) if full else ()), CLOSE))  # fmt: skip
            return True, ""
        if button == RECORD.id:
            return self._start_later(self._look_record, "Asking the consoles.")
        if button == RECORD_YES.id and self._record is not None:
            asked = self._record
            answer = self._start_later(lambda: self._write_record(*asked), "Recording.")
            if answer[0]:
                self._record = None
            return answer
        if button == RECORD_NO.id and self._record is not None:
            self.sheet, self._record = None, None
            return True, "Nothing was recorded."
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
        self.cancel_tests()
        self._generation += 1
        self._busy, self._wait_until = "", None
        # an Off that was clicked and not yet started stays, behind the Stop
        self._pending = [self._take_after_stop, *(s for s in self._pending if s in (self._full_off, self._switch_off))]

    # -- the acts ----------------------------------------------------------------------
    def _pin(self, title: str, *, body: str = "", lines: tuple[str, ...] = (), buttons: tuple[Button, ...] = (),
             headline: str = "", tone: str = "calm", first: bool = False, picture: str | None = None) -> None:  # fmt: skip
        self._serial += 1
        self._record = None  # a new card: the old question is gone
        self.sheet = Sheet(self._serial, title, body, lines, buttons, headline=headline or title, tone=tone, act=self.act,
                           first=first, picture=picture)  # fmt: skip

    # -- the tests on purpose ----------------------------------------------------------
    def _tests_now(self) -> tuple[str, str, tuple[str, ...], tuple[Button, ...]]:
        view = self.parts.proofs().view()
        buttons = view["buttons"]
        if self.parts.proofs().phase == "idle":
            buttons = (*buttons, CLOSE)
        return view["title"], view["body"], tuple(view["lines"]), tuple(buttons)

    def _show_tests(self) -> None:
        title, body, lines, buttons = self._tests_view = self._tests_now()
        self._pin(title, body=body, lines=lines, buttons=buttons)
        self._tests_serial = self._serial

    def _follow_tests(self) -> None:
        """While a test runs: read the keeper every ``TEST_TICK_S`` from a worker, and keep its card current."""
        tests = self.parts.proofs()
        now = self._clock()
        if tests.phase != "idle" and not self._ticking and now - self._ticked >= TEST_TICK_S:
            self._ticked, self._ticking = now, True

            def run() -> None:
                try:
                    tests.tick(self.parts.ask())  # a tick may run a program: never on the click thread
                except Exception:  # noqa: BLE001 - the thread boundary: the next tick reads again
                    pass
                finally:
                    self._ticking = False

            threading.Thread(target=run, name="guardapp-test", daemon=True).start()
        if self.sheet is not None and self.sheet.serial == self._tests_serial and self._tests_now() != self._tests_view:
            self._show_tests()

    # -- the wireless page -------------------------------------------------------------
    def _save_page(self, replace: bool = False) -> None:
        console = self._page
        self._pin("Saving the page.")

        def job() -> Callable[[], None]:
            outcome = self.parts.save_page(console, replace=replace)

            def show() -> None:
                view = pages.view(console, outcome)
                self._shown = (console, outcome.code == "saved") if outcome.picture else None
                self._pin(view["title"], body=view["body"], buttons=(*view["buttons"], CLOSE), picture=view["picture"],
                          tone="calm" if outcome.ok or outcome.picture else "warn")  # fmt: skip

            return show

        self._work("page", job)

    def _answer_page(self, yes: bool) -> tuple[bool, str]:
        shown, self._shown = self._shown, None
        self.sheet = None
        if shown is None:
            return False, "NOT COUNTED. That button does nothing now."
        console, pending = shown
        if not yes:
            done = self.parts.drop_page(console, pending)
            return (True, "Deleted.") if done else (False, "NOT deleted. Tell the chat.")
        if pending and not self.parts.keep_page(console):
            return False, "NOT kept. Save the page again."
        return True, "Kept."

    # -- "this console runs build N" --------------------------------------------------
    def _has_approved(self) -> bool:
        try:
            return bool(self.parts.listed())
        except approved.ApprovedError:
            return False

    def _run_record(self, cid: str, entry: approved.Approved, folder: Path,
                    ask: Callable[[str], str]) -> tuple[int, list[str]]:  # fmt: skip
        """``rosalina update --record-running`` itself, so the card checks and writes exactly what the Terminal does; ``ask``
        stands for the typed digits. Returns its exit code and what it said."""
        out, err = io.StringIO(), io.StringIO()
        try:
            code = self.parts.record(out, err, target=self.parts.target(cid), set_name=entry.set_name, build_dir=folder,
                                     console_id=cid, ask=ask, is_tty=True, link_factory=self.parts.link_factory)  # fmt: skip
        except (link.LinkError, OSError):
            return 1, ["the console could not be reached"]
        return code, [line.removeprefix(RECORD_SAID_BY) for line in (*out.getvalue().splitlines(), *err.getvalue().splitlines())]

    def _look_record(self) -> None:
        """The first console that runs an approved build this Mac has not recorded gets the card."""
        self._pin("Asking the consoles what they run.")

        def job() -> Callable[[], None]:
            said: list[str] = []
            for cid in RECORD_CONSOLES:
                name = pages.name_of(cid)
                for entry in sorted(self.parts.listed(), key=lambda row: row.build, reverse=True):
                    held = approved.folders(entry)
                    if len(held) != 1 or str((held[0][1].manifest or {}).get("frozen_key", "")).lower() != entry.frozen_key:
                        said.append(f"Build {entry.build}: its folder under out/sets is missing, doubled or has another key.")
                        continue
                    if updatecmds.recorded(cid, entry.sha256):
                        said.append(f"{name}: build {entry.build} is recorded already.")
                        continue
                    asked: list[str] = []
                    _, lines = self._run_record(cid, entry, held[0][0], lambda prompt, seen=asked: seen.append(prompt) or "")
                    if asked:  # every check passed: it stopped only at the digits
                        return lambda: self._ask_record(cid, entry, held[0][0])
                    said.extend(f"{name}: {line}" for line in lines)
            return lambda: self._pin("Nothing to record.", lines=tuple(dict.fromkeys(said)), buttons=(CLOSE,))

        self._work("record", job)

    def _ask_record(self, cid: str, entry: approved.Approved, folder: Path) -> None:
        lines = (f"Console: {pages.name_of(cid)} ({cid}).", f"Build {entry.build}, set {entry.set_name}.",
                 f"First 8 digits: {entry.sha256[:8]}.", "A later update starts from what is recorded here.", *self._open_line(cid, entry))  # fmt: skip
        self._pin(f"This console now runs build {entry.build}. Record it?", lines=lines, buttons=(RECORD_YES, RECORD_NO))
        self._record = (cid, entry, folder)

    def _open_line(self, cid: str, entry: approved.Approved) -> tuple[str, ...]:
        """What Yes does to an update that is still open on this console: ``LedgerStore.add_running`` closes it."""
        try:
            opened = LedgerStore(console_state_dir(cid)).read().open
        except (LedgerError, OSError):
            return ()
        if opened is None:
            return ()
        end = "it worked" if opened.new.sha256 == entry.sha256 else "it went back (one rollback is counted)"
        return (f"The update to build {opened.new.build} is still open. Yes also closes it as: {end}.",)

    def _write_record(self, cid: str, entry: approved.Approved, folder: Path) -> None:
        self._pin("Recording.")

        def job() -> Callable[[], None]:
            # the console is read again; a folder that now holds another file does not match the digits
            code, lines = self._run_record(cid, entry, folder, lambda _: entry.sha256[:8])
            title = "Recorded." if code == 0 else "Nothing was recorded."
            return lambda: self._pin(title, lines=tuple(lines), buttons=(CLOSE,), tone="calm" if code == 0 else "warn")

        self._work("record", job)

    # -- full control ------------------------------------------------------------------
    def _check_full(self) -> None:
        """On and Renew: the draft judged again, the tests' rows added, the whole card shown before the password."""
        self._checked = None
        self._pin("Checking the rules.")
        path = self.parts.draft()
        today = self.parts.today()

        def refused(title: str, lines: tuple[str, ...] = (), *, tests: bool = False) -> Callable[[], None]:
            return lambda: self._pin(title, lines=lines, buttons=(*((TESTS,) if tests else ()), CLOSE), tone="warn")

        def job() -> Callable[[], None]:
            checked = self.parts.check(path)
            if not checked.ok:
                return refused("These rules cannot be signed.", checked.lines)
            rows = self.parts.rows()
            if not all(row in rows for row in NEEDED_ROWS):
                return refused(NEEDS_TESTS, tests=True)
            build = self.parts.build(PROOF_CONSOLE)
            if build is not None and any(rows[row]["build"] != build for row in NEEDED_ROWS):
                return refused(REPEAT_TESTS, ("The console's module was updated since the tests.",), tests=True)
            full = sign.full(checked, rows, FULL_DAYS, today=today)
            if not full.ok:
                return refused("These rules cannot be signed.", full.lines)
            lines = fulltext.on_lines(checked, full, today=today)
            if build is None:
                lines = (f"The module build now on {pages.name_of(PROOF_CONSOLE)} is not known here.", *lines)

            def show() -> None:
                self._checked = full
                self._pin("Turn full control on?", body=sign.PASSWORD_HINT, lines=lines, buttons=(TURN_ON, CLOSE), tone="warn")

            return show

        self._work("check", job)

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
        self.window.arm()

        def job() -> Callable[[], None]:
            outcome = self.parts.install(checked, run=self.window)
            lines = tuple(self.parts.doctor())

            def show() -> None:
                self._checked, self._seen = None, None
                loads, full = self.parts.installed()
                if full and outcome.ok:
                    self.full_installed()
                if full and outcome.ok and outcome.text == sign.INSTALLED and not self._wanted():
                    self._switch_on()  # full control: the plan's third step follows by itself
                    return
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
        self.cancel_tests()
        self.window.end()  # a running On or Renew password window: it installs nothing from here on
        self._generation += 1
        self._busy, self._wait_until, self._checked = "", None, None
        self._pin("Turning full control off.")

        def job() -> Callable[[], None]:
            # The keeper is told to stop first, before any password window. A switch that does not return never holds Off.
            failed: list[str] = []
            telling = threading.Thread(target=self._tell_keeper_off, args=(failed,), name="guardapp-off-keeper", daemon=True)
            telling.start()
            telling.join(TELL_FIRST_S)
            outcome = self.parts.off(run=self.window)
            telling.join()

            def show() -> None:
                self._seen = None
                if not self._claimed():
                    self._claim(True)
                body = f"{STAYS_ACCEPTED} {MAY_FINISH}" if outcome.ok else "Full control is STILL in the rules."
                self._pin(outcome.text, body=body, lines=tuple(failed), buttons=(CLOSE,), tone="calm" if outcome.ok else "warn")

            return show

        self._work("off", job)

    def _tell_keeper_off(self, failed: list[str]) -> None:
        """Switch unattended mode off; what went wrong goes into ``failed``."""
        try:
            result = self.parts.switch(False)
        except Exception as exc:  # Off goes on whatever the switch did
            failed.append(f"Unattended mode was NOT switched off ({type(exc).__name__}).")
            return
        if result.code != 0:
            failed.extend(result.lines)

    def _take_after_stop(self) -> None:
        if self._claimed() or self._claim(True):
            buttons = (GO_ON, *((FULL_OFF,) if self.full_on() else ()))
            self._pin(STOPPED, body=SENT_RESTART, buttons=buttons, tone="warn", first=True)
        else:
            self._pin("Stopped, but the console was NOT taken.", body="Press Stop again, or POWER on the console.",
                      buttons=(CLOSE,), tone="locked")  # fmt: skip
