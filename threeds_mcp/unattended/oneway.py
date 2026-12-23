"""A look before each press outside an app (brief UN-U2d; UNATTENDED-PLAN revision 4, 3.6 and 6.1 row W2).

A few taps from HOME lie things nobody can take back: an update notice, the wireless switch, a format. Under a keeper a touch or
an A outside a listed app is played only when the lower screen is still the one the agent was last shown and is not a saved
one-way screen. Anything unknown is a refusal, before any input. The gate asks here only while the guard's status says
``unattended``. There is no link here: the screen and the running title come through the ``look`` callable the gate hands over.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Sequence

import anyio.to_thread

from threeds_mcp.screens.image import SCREEN_SIZES, Pixels, Region, encode_png, mean_abs_diff
from threeds_mcp.screens.templates import TemplateError, TemplateStore, matches
from threeds_mcp.script import Step
from threeds_mcp.server.gate import GateSession, Look, LookRefused
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.unattended.policy import Policy, PolicyError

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


class OneWay:
    """One per console: what the agent was last shown, and which listed app this server saw arrive in front."""

    def __init__(self, load: Callable[[], Policy], store: TemplateStore, clock: Callable[[], float] = time.monotonic) -> None:
        self._load = load
        self._store = store
        self._clock = clock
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

    async def before_play(self, session: GateSession, steps: Sequence[Step], look: LookFn) -> None:
        """Let the script play, or raise ``Refused`` before any input. The first rule that fits wins."""
        protected = _holds(steps, _touches) + _holds(steps, lambda step: "A" in step.buttons)
        home = any("HOME" in step.buttons for step in steps)
        if not protected:
            if home:
                self._saw_home()
            return
        if home:
            raise Refused(Reason.BAD_ARGUMENT, "HOME and a touch or A in one script: split it: HOME first, then look")
        try:
            policy = self._load()
        except PolicyError as exc:
            raise Refused(Reason.POLICY_REFUSED, f"{exc.code}: {exc}") from exc
        listed = frozenset(title_id for title in policy.titles.values() for title_id in title.title_ids)
        saved, unusable = await anyio.to_thread.run_sync(self._saved)
        stepped = session.call.tag is not None

        def wants_picture(title: int | None) -> bool:
            return not self._proves(title, listed) and protected == 1 and not stepped and unusable is None

        seen = await look(wants_picture)
        if self._read(None if seen is None else seen.title, listed):
            self._shown = None
            return
        if protected > 1:
            raise Refused(Reason.BAD_ARGUMENT, "outside a listed app one touch or one A per call")
        if stepped:
            raise Refused(Reason.LOOK_FIRST, "a recipe or group step cannot look: do this press as a call of its own")
        if unusable is not None:
            raise Refused(Reason.FIRST_SETUP_MISSING, unusable)
        await self._compare(None if seen is None else seen.pixels, saved)
        self._shown = None  # one look serves one press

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
