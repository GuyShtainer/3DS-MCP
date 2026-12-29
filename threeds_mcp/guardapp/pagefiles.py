"""The files behind the switches page, for the app's host: it gathers ``page.State`` and carries a click out. The host is
the only writer of ``positions.json``. Called from the host's main loop only."""

from __future__ import annotations

import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from datetime import timedelta
from typing import Any

from threeds_mcp.config import state_dir
from threeds_mcp.guardapp import page
from threeds_mcp.guardapp.flows import Flows
from threeds_mcp.unattended import positions as pos
from threeds_mcp.unattended import seats

LOOK_S = 1.0  # how often the files are read again when nothing was clicked
TIDY_S = 60.0  # how often old answers and dead questions are removed
NOTE_S = 4.0  # how long the result of a click stands
NOT_SAVED = "NOT COUNTED. The switches could not be saved."


class PageFiles:
    """One per host."""

    def __init__(self, flows: Flows, consoles: Callable[[], Sequence[str]], *, clock: Callable[[], float],
                 wall: Callable[[], float]) -> None:  # fmt: skip
        self._flows = flows
        self._consoles = consoles
        self._clock, self._wall = clock, wall
        self._line: dict[str, Any] | None = None
        self._looked = 0.0
        self._tidied: float | None = None
        self._note = ""
        self._note_until = 0.0
        self._known = self._bytes()  # the file as this app last saw or wrote it
        self._changed_at: float | None = None
        self._quick: tuple[str, float | None] | None = None  # the last time button, so that it stays marked
        self.headline: tuple[str, str, bool] = ("", "calm", False)  # ``page.headline`` of the last look

    # -- reading ------------------------------------------------------------------------
    def _bytes(self) -> bytes | None:
        try:
            with open(state_dir() / pos.POSITIONS_FILE, "rb") as handle:
                return handle.read(pos.MAX_BYTES + 1)
        except FileNotFoundError:
            return None
        except OSError:
            return b""

    def _state(self, app_holds: bool) -> page.State:
        found = self._bytes()
        if found != self._known:
            self._known, self._changed_at = found, self._wall()
        full = self._flows.full_on()
        consoles = tuple(self._consoles())
        try:
            seated = seats.seats()
            waiting = [mark for console in consoles if (mark := seats.next_waiting(console)) is not None]
        except OSError as exc:
            seated, waiting = [], []
            print(f"host: the list of chats cannot be read (error {exc.errno})", file=sys.stderr)
        days = self._flows.days if full else None
        return page.State(
            positions=pos.load(), now=self._wall(), app_holds=app_holds, full=full, offer_on=self._flows.offer_on,
            renew_due=self._flows.renew_due,
            expires=None if days is None else self._flows.parts.today() + timedelta(days=days),
            policy=self._flows.policy if full else None, consoles=consoles, seats=seated, waiting=waiting,
            asks=pos.asks(), changed_at=self._changed_at, quick=self._quick)

    def line(self, app_holds: bool) -> dict[str, Any]:
        """The ``page`` of a state line."""
        now = self._clock()
        if self._tidied is None or now - self._tidied >= TIDY_S:
            self._tidied = now
            self.tidy()
        if self._line is None or now - self._looked >= LOOK_S:
            self._looked = now
            state = self._state(app_holds)
            self.headline = page.headline(state)
            self._line = {"id": page.PAGE_ID, "note": "", "rows": page.rows(state)}
        note = self._note if now < self._note_until else ""
        return {**self._line, "note": note}

    def say(self, text: str) -> None:
        """Show ``text`` under the page for a moment, and read the files again."""
        self._note, self._note_until = text, self._clock() + NOTE_S
        self._line = None

    # -- writing ------------------------------------------------------------------------
    def _drop(self, nonce: str) -> None:
        for suffix in (".json", ".taken"):
            (state_dir() / pos.ASKS_DIR / f"{nonce}{suffix}").unlink(missing_ok=True)

    def _save(self, new: pos.Positions) -> None:
        """Write ``new``, without what is used up. Raises ``OSError`` or ``ValueError``."""
        new, gone = page.prune(new, self._wall())
        pos.save(replace(new, state=pos.SET))
        self._known = self._bytes()
        for nonce in gone:
            self._drop(nonce)

    def click(self, button: str, app_holds: bool) -> page.Click:
        """Carry out a click on the page; the files are read anew for it."""
        state = self._state(app_holds)
        done = page.click(state, button)
        if done.ok and done.positions is not None and state.positions.state != pos.SET and button.partition(":")[0] != "fresh" \
                and (done.ended or done.drop):  # End and No: they only take away, and write no settings
            try:
                pos.say(done.positions.ended, done.positions.no)
                if done.drop:
                    self._drop(done.drop)
            except (OSError, ValueError):
                return page.Click(False, NOT_SAVED)
        elif done.ok and done.positions is not None:
            new = done.positions
            if state.positions.state != pos.SET:
                new = replace(new, saves=self._save_folders())  # a new file takes them from the rules, as "On" does
            try:
                self._save(new)
                if done.drop:
                    self._drop(done.drop)
            except (OSError, ValueError):
                return page.Click(False, NOT_SAVED)
            self._changed_at = None
            self._quick = done.quick or self._quick
        return done

    def _save_folders(self) -> tuple[str, ...]:
        policy = self._flows.policy
        return tuple(title.save_folder for title in policy.titles.values() if title.save_folder) if policy else ()

    def full_is_on(self) -> None:
        """The big On or a Renew was installed."""
        try:
            self._save(page.after_full_on(pos.load(), self._save_folders()))
        except (OSError, ValueError):
            self.say("The switches could not be saved.")
        self._line = None

    def seen(self) -> None:
        """Guy opened or clicked the app: the keeper may send its next message."""
        try:
            folder = state_dir() / pos.ASKS_DIR
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            (folder / pos.SEEN_FILE).touch(mode=0o600)
        except OSError as exc:
            print(f"host: cannot note that the app was used (error {exc.errno})", file=sys.stderr)

    def tidy(self) -> None:
        """Remove questions of chats that are gone and answers that are used up."""
        try:
            pos.drop_dead_asks(self._wall())
            now = pos.load()
            if pos.clock_behind(now.written, self._wall()):
                return  # a write would take today's wrong time as the last write, and nobody asked for one
            if now.state == pos.SET and page.prune(now, self._wall())[0] != now:
                self._save(now)
        except (OSError, ValueError) as exc:
            print(f"host: the switches' old entries cannot be removed ({type(exc).__name__})", file=sys.stderr)
