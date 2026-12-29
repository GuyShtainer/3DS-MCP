"""A look before each press outside an app (brief UN-U2d; UNATTENDED-PLAN revision 4, 3.6 and 6.1 row W2).

A few taps from HOME lie things nobody can take back: an update notice, the wireless switch, a format. Under a keeper a touch or
an A outside a listed app is played only when the lower screen is still the one the agent was last shown and is not a saved
one-way screen. Anything unknown is a refusal, before any input. The gate asks here only while the guard's status says
``unattended``. There is no link here: the screen and the running title come through the ``look`` callable the gate hands over.

Apps the policy does not list get no input at all: while such an app runs or is suspended (the running title names it in both
cases) only HOME is played. A title that cannot be read refuses nothing by this rule; the look rule for a touch and an A still holds.

An app's ``never_keys`` combinations are never played while it is the running title. When the title cannot be trusted (not
read, or read too soon after HOME or a launch) the combinations of every listed app count.

Each script that may play also gets one word for the transcript, where it started: ``app`` (a listed app proven in front),
``home`` (no title running), ``other`` (any other title, or a listed app not proven to be in front) or ``unknown``. The word
refuses nothing, sends nothing and holds no title id and no name.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable, Sequence

import anyio.to_thread

from threeds_mcp.screens.image import SCREEN_SIZES, Pixels, Region, encode_png, mean_abs_diff
from threeds_mcp.screens.templates import TemplateError, TemplateStore, matches
from threeds_mcp.script import Step
from threeds_mcp.server.gate import GateSession, Look, LookRefused
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.unattended.policy import Policy, PolicyError, Title

LOG = logging.getLogger(__name__)

STORE_FOLDER = "oneway"  # in a console's state folder; tools/oneway_save.py writes it
SAME_MAX = 12.0  # the largest mean difference per channel in one block that still counts as the same screen
BLOCK_PX = 20
HOME_WAIT_S = 6.0  # STATUS may be 5 s old: a title read this soon after HOME is used for nothing
LOWER_WIDTH, LOWER_HEIGHT = SCREEN_SIZES["bottom"]
WHOLE_LOWER = Region(0, 0, LOWER_WIDTH, LOWER_HEIGHT)

LookFn = Callable[[Callable[[int | None], bool]], Awaitable[Look | None]]


def worst_block(a: Pixels, b: Pixels) -> float:
    """The largest mean difference per channel (0..255) over the ``BLOCK_PX`` squares of two same-size images.

    A mean over the whole screen would miss a small notice. ``ImageError`` when the sizes differ."""
    worst = 0.0
    for top in range(0, a.height, BLOCK_PX):
        for left in range(0, a.width, BLOCK_PX):
            block = Region(left, top, min(BLOCK_PX, a.width - left), min(BLOCK_PX, a.height - top))
            worst = max(worst, mean_abs_diff(a.crop(block), b.crop(block)))
    return worst


def _holds(steps: Sequence[Step], held: Callable[[Step], bool]) -> int:
    """How many separate holds the script has: steps in a row that keep holding are one (a swipe is one)."""
    count, before = 0, False
    for step in steps:
        now = held(step)
        count += now and not before
        before = now
    return count


def _touches(step: Step) -> bool:
    return step.touch is not None or "TOUCH" in step.buttons


def _more_than_home(step: Step) -> bool:
    """True when the step holds anything but the HOME button."""
    return step.touch is not None or step.cpad is not None or step.cstick is not None or any(b != "HOME" for b in step.buttons)


def _unlisted(title: int | None, listed: frozenset[str]) -> bool:
    """True for a title that is known, is not the HOME menu (0) and is not one of the policy's apps."""
    return bool(title) and f"{title:016X}" not in listed


def _refuse_unlisted(title: int | None, listed: frozenset[str]) -> None:
    if _unlisted(title, listed):
        raise Refused(Reason.APP_NOT_LISTED, "an app that the policy does not list runs or is suspended: only HOME is sent")


def _moments(steps: Sequence[Step]) -> list[tuple[str, frozenset[str]]]:
    """What can be down together, named by step: each step alone, then each two steps that follow one another (stricter than
    the packets, which replace each other whole: a key let go as the next goes down still counts as held with it)."""
    from threeds_mcp.input._rules import held_set  # not at the top: an import cycle

    held = [held_set(step) for step in steps]
    alone = [(f"step {i}", keys) for i, keys in enumerate(held)]
    return alone + [(f"steps {i} and {i + 1}", held[i] | held[i + 1]) for i in range(len(held) - 1)]


def _never_hit(titles: Sequence[Title], moments: list[tuple[str, frozenset[str]]]) -> tuple[str, str] | None:
    """The first moment that holds every key of a combination of one of ``titles`` (extra keys do not excuse it)."""
    from threeds_mcp.input._rules import to_dpad  # as in ``_moments``

    combos = [(combo, to_dpad(combo.split("+"))) for title in titles for combo in title.never_keys]
    return next(((where, combo) for where, held in moments for combo, keys in combos if keys <= held), None)


def _listed(policy: Policy) -> frozenset[str]:
    """The title ids of every app the policy lists."""
    return frozenset(title_id for title in policy.titles.values() for title_id in title.title_ids)


class OneWay:
    """One per console: what the agent was last shown, and which listed app this server saw arrive in front."""

    def __init__(self, load: Callable[[], Policy], store: TemplateStore, clock: Callable[[], float] = time.monotonic,
                 recent_title: Callable[[], int | None] = lambda: None) -> None:  # fmt: skip
        self._load = load
        self._store = store
        self._clock = clock
        self._recent_title = recent_title  # the running title of a fresh STATUS already read, for a script that takes no look
        # today's copy of a listed app's save folder, or ``Refused``; the wiring sets it (None: no link route, no copy to take)
        self.keep_copy: Callable[[GateSession, int], Awaitable[None]] | None = None
        self.forget()

    def forget(self) -> None:
        """Know nothing: no screen was shown, no title was read, no app is in front."""
        self._shown: Pixels | None = None
        self._last_title: int | None = None
        self._in_front: int | None = None
        self._home_at: float | None = None
        self._launched = False

    def note_launch(self) -> None:
        """An OK ``n3ds_launch``, ``n3ds_restart`` or ``n3ds_home_and_back``: the next reading may name the app it opened."""
        self._home_at = None
        self._launched = True

    def note_shown(self, lower: Pixels) -> None:
        """The agent was handed this picture of the lower screen. A smaller copy is not a look."""
        if (lower.width, lower.height) == (LOWER_WIDTH, LOWER_HEIGHT):
            self._shown = lower

    def _saw_home(self) -> None:
        self._in_front = self._last_title = None
        self._launched = False
        self._home_at = self._clock()

    def _waiting(self) -> bool:
        return self._home_at is not None and self._clock() - self._home_at < HOME_WAIT_S

    def _proves(self, title: int | None, listed: frozenset[str]) -> bool:
        """True when this reading proves a listed app in front: it was proven already, or this server saw it arrive (the title
        changed between two readings, or a launch of ours was the last thing since any HOME). The title alone says only that the
        app exists: it stays set behind HOME. Changes nothing."""
        if title is None or self._waiting() or f"{title:016X}" not in listed:
            return False
        arrived = self._last_title is not None and self._last_title != title
        return title == self._in_front or self._launched or arrived

    def _place(self, title: int | None) -> str:
        """The transcript's word for where a script starts, from one reading of the running title. Changes nothing. A note
        only, so anything that goes wrong here is ``unknown`` and never a refusal."""
        try:
            if title is None or self._waiting():
                return "unknown"
            if title == 0:
                return "home"
            return "app" if self._proves(title, _listed(self._load())) else "other"
        except PolicyError:
            return "unknown"
        except Exception as exc:  # noqa: BLE001 - a note must never stop a script; the type only, a message could name a title
            LOG.warning("the place of a script was not read: %s", type(exc).__name__)
            return "unknown"

    def _place_without_look(self) -> str:
        try:
            title = self._recent_title()
        except Exception as exc:  # noqa: BLE001 - as in ``_place``
            LOG.warning("the place of a script was not read: %s", type(exc).__name__)
            return "unknown"
        return self._place(title)

    def _read(self, title: int | None, listed: frozenset[str]) -> bool:
        """Take one reading of the running title and return whether a listed app is proven in front."""
        if self._waiting():
            return False
        front = self._proves(title, listed)
        self._in_front = title if front else None
        self._last_title = title
        self._launched = False
        return front

    def _saved(self) -> tuple[list[tuple[str, Pixels]], str | None]:
        """The saved one-way screens, and why they cannot be used (None when they can). A damaged one is never skipped."""
        strays = self._store.strays()
        if strays:
            return [], f"{len(strays)} one-way screen file(s) cannot be used: a person saves it again (sitting row OW-1)"
        names = self._store.names()
        if not names:
            return [], "no one-way screen is saved for this console: a person saves them (sitting row OW-1)"
        screens: list[tuple[str, Pixels]] = []
        for name in names:
            try:
                template = self._store.load(name)
            except TemplateError as exc:
                return [], f"{exc}: a person saves it again (sitting row OW-1)"
            size = (template.pixels.width, template.pixels.height)
            if template.screen != "bottom" or template.region != WHOLE_LOWER or size != (LOWER_WIDTH, LOWER_HEIGHT):
                return [], f"the saved one-way screen {name!r} is not the whole lower screen: a person saves it again (sitting row OW-1)"
            screens.append((name, template.pixels))
        return screens, None

    def _policy_now(self) -> Policy:
        try:
            return self._load()
        except PolicyError as exc:
            raise Refused(Reason.POLICY_REFUSED, f"{exc.code}: {exc}") from exc

    def _listed_now(self) -> frozenset[str]:
        return _listed(self._policy_now())

    async def _wall_never_keys(self, steps: Sequence[Step], look: LookFn) -> None:
        """Refuse a script that holds a combination the running app's table says is never sent. The title is read only when
        some app's combination is in the script, or the policy cannot be read."""
        if not any(_more_than_home(step) for step in steps):
            return  # HOME alone always leaves an app
        moments = _moments(steps)
        try:
            titles = list(self._load().titles.values())
        except PolicyError:
            titles = None
        if titles is not None and _never_hit(titles, moments) is None:
            return
        seen = await look(lambda _title: False)
        title = None if seen is None else seen.title
        if title == 0 and not self._launched and not self._waiting():
            return  # the HOME menu
        if titles is None:
            self._policy_now()  # raises: what must never be sent is not known
            return
        if title and not self._waiting():
            titles = [t for t in titles if f"{title:016X}" in t.title_ids]
        hit = _never_hit(titles, moments)
        if hit is not None:
            raise Refused(Reason.NEVER_KEYS, f"{hit[0]}: holds {hit[1]}, which the policy says is never sent; refused")

    def _refuse_front(self, title: int | None, listed: frozenset[str]) -> None:
        """``_refuse_unlisted``, leaving the note the guard app's front test waits for."""
        try:
            _refuse_unlisted(title, listed)
        except Refused:
            from threeds_mcp.guardapp import proofs  # noqa: PLC0415 - late: the app's module, needed only at a refusal

            proofs.note_refused(self._store.directory.parent)
            raise

    async def _copy_for(self, session: GateSession, title: int | None) -> None:
        """Before more than HOME goes to a listed app (in front, or possibly so): the day's copy of its save folder."""
        if self.keep_copy is not None and title and not _unlisted(title, self._listed_now()):
            await self.keep_copy(session, title)

    async def _wall_unlisted(self, steps: Sequence[Step], look: LookFn) -> int | None:
        """For a script with no touch and no A: it needs no picture, only the running title, and only when it holds more than HOME.
        Returns the title read (None: not read)."""
        if not any(_more_than_home(step) for step in steps):
            return None
        seen = await look(lambda _title: False)
        if seen is not None and seen.title:  # the HOME menu and an unknown title need no list, so no policy is read for them
            self._refuse_front(seen.title, self._listed_now())
        return None if seen is None else seen.title

    async def before_play(self, session: GateSession, steps: Sequence[Step], look: LookFn) -> str:
        """Let the script play and return where it starts (``app``, ``home``, ``other`` or ``unknown``), or raise ``Refused``
        before any input. The first rule that fits wins."""
        protected = _holds(steps, _touches) + _holds(steps, lambda step: "A" in step.buttons)
        home = any("HOME" in step.buttons for step in steps)
        if not protected:
            place = self._place_without_look()
            await self._wall_never_keys(steps, look)
            title = await self._wall_unlisted(steps, look)
            await self._copy_for(session, title)
            if home:
                self._saw_home()  # after the word: it says where the script started
            return place
        if home:
            raise Refused(Reason.BAD_ARGUMENT, "HOME and a touch or A in one script: split it: HOME first, then look")
        listed = self._listed_now()  # an unreadable policy stops here, before any look
        await self._wall_never_keys(steps, look)
        saved, unusable = await anyio.to_thread.run_sync(self._saved)
        stepped = session.call.tag is not None or session.call.joint is not None

        def wants_picture(title: int | None) -> bool:
            return not _unlisted(title, listed) and not self._proves(title, listed) and protected == 1 and not stepped and unusable is None

        seen = await look(wants_picture)
        title = None if seen is None else seen.title
        front = self._read(title, listed)
        place = self._place(title)
        self._refuse_front(title, listed)
        await self._copy_for(session, title)
        if front:
            self._shown = None
            return place
        if protected > 1:
            raise Refused(Reason.BAD_ARGUMENT, "outside a listed app one touch or one A per call")
        if stepped:
            raise Refused(Reason.LOOK_FIRST, "a recipe, group or n3ds_together step cannot look: do this press as a call of its own")
        if unusable is not None:
            raise Refused(Reason.FIRST_SETUP_MISSING, unusable)
        await self._compare(None if seen is None else seen.pixels, saved)
        self._shown = None  # one look serves one press
        return place

    async def _compare(self, pixels: dict[str, Pixels] | None, saved: list[tuple[str, Pixels]]) -> None:
        lower = None if pixels is None else pixels.get("bottom")
        if lower is None or (lower.width, lower.height) != (LOWER_WIDTH, LOWER_HEIGHT):
            raise Refused(Reason.LOOK_FIRST, "the screen could not be read")
        shown = self._shown

        def compare() -> tuple[str | None, float | None]:
            name = next((name for name, screen in saved if matches(lower, screen)), None)
            return name, None if shown is None else worst_block(lower, shown)

        name, worst = await anyio.to_thread.run_sync(compare)
        if name is not None:
            raise Refused(Reason.ONE_WAY_SCREEN, f"the lower screen is the saved one-way screen {name!r}")
        if worst is not None and worst <= SAME_MAX:
            return
        why = "no picture of the lower screen was shown yet" if worst is None else (
            f"the lower screen changed since it was shown (worst block {worst:.1f}, at most {SAME_MAX:.1f})")
        images = tuple((screen, encode_png(pixels[screen])) for screen in ("top", "bottom") if screen in pixels)
        raise LookRefused(Reason.LOOK_FIRST, f"{why}: look at these pictures, then press again", images)


__all__ = ["OneWay", "SAME_MAX", "STORE_FOLDER", "WHOLE_LOWER", "worst_block"]
