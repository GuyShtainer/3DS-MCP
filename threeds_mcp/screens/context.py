"""The context state machine (PLAN 3.7, R2-M7) and, from Phase 2, the deferred menu state (PLAN 3.1).

Contexts. Phase 1 has two:

* ``test_app``: bootstrapped without a shot (``g_frame`` advancing, or a guard confirm). Every input
  keeps it except ``HOME``; touch keeps it.
* ``home``: exists only behind the ``home_navigation`` flag, bootstrapped by a guard confirm. Only
  d-pad moves keep it.

Phase 2 adds ``no_app``, ``ftpd``, ``app:<manifest>`` and the FBI contexts (``fbi_*``, ``home_close_prompt``).
An FBI context is left by any input that is not the shot macro's own (the next step calls ``expect``).
Any other input, and any latch, sets the context to ``unknown``; a shot in ``unknown`` is refused.

The menu state (``closed`` / ``deferred``) is separate from the context and outlives a tool call: after a shot
whose closed check cannot tell (every FBI context), at server start and after every latch the Rosalina menu is
*deferred*: only the moves of table 3.1 are allowed (``admit``) until a settling effect (``settle_menu``).
``admit`` raises ``Refused(MENU_UNPROVEN)`` before any packet.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from threeds_mcp.server.facade import ContextState, Origin
from threeds_mcp.server.results import Reason, Refused

UNKNOWN = "unknown"
TEST_APP = "test_app"
HOME = "home"
CONTEXT_NAMES = (TEST_APP, HOME)

NO_APP = "no_app"
FTPD = "ftpd"
FBI_MAIN_0 = "fbi_main_0"
FBI_MAIN_11 = "fbi_main_11"
FBI_REMOTE_INSTALL_0 = "fbi_remote_install_0"
FBI_RECEIVE_URLS = "fbi_receive_urls"
FBI_INSTALL_PROMPT = "fbi_install_prompt"
FBI_INSTALLING = "fbi_installing"
FBI_DONE = "fbi_done"
FBI_MAIN_6 = "fbi_main_6"
FBI_TITLES = "fbi_titles"
FBI_TITLE_ACTION = "fbi_title_action"
FBI_LAUNCH_PROMPT = "fbi_launch_prompt"
HOME_CLOSE_PROMPT = "home_close_prompt"
FBI_CONTEXTS: tuple[str, ...] = (
    FBI_MAIN_0, FBI_MAIN_11, FBI_REMOTE_INSTALL_0, FBI_RECEIVE_URLS, FBI_INSTALL_PROMPT, FBI_INSTALLING,
    FBI_DONE, FBI_MAIN_6, FBI_TITLES, FBI_TITLE_ACTION, FBI_LAUNCH_PROMPT,
)  # fmt: skip
SETTABLE = (TEST_APP, HOME, NO_APP, FTPD, FBI_MAIN_0)  # set() accepts these and app:<name>; the rest via expect / prove
APP_PREFIX = "app:"

ARole = Literal["intended", "inert", "none"]
MenuState = Literal["closed", "deferred"]
TEMPLATE_MAX_AGE_S = 30.0  # a template mark older than this no longer admits an A-probe
SettleEffect = Literal["get", "launch", "close", "frame", "guard", "arm"]

# PLAN 4.1 "A here is": intended = the step's own A, inert = A does nothing there (A24), none = no A is ever sent.
# An app:<manifest> context is "none" (a macro there while deferred is refused; the census can widen this later).
A_ROLE: Mapping[str, ARole] = {
    UNKNOWN: "none", HOME: "none", NO_APP: "none", FTPD: "none", TEST_APP: "inert",
    FBI_MAIN_0: "none", FBI_MAIN_11: "intended", FBI_REMOTE_INSTALL_0: "intended", FBI_RECEIVE_URLS: "inert",
    FBI_INSTALL_PROMPT: "intended", FBI_INSTALLING: "inert", FBI_DONE: "none", FBI_MAIN_6: "intended",
    FBI_TITLES: "intended", FBI_TITLE_ACTION: "intended", FBI_LAUNCH_PROMPT: "intended",
    HOME_CLOSE_PROMPT: "intended",
}  # fmt: skip

DPAD = frozenset({"UP", "DOWN", "LEFT", "RIGHT"})
_NEVER_KEEPS_TEST_APP = frozenset({"HOME"})


def app_context(manifest_name: str, process_name: str) -> str:
    """The context name of an app: the test app is ``test_app``, any other is ``app:<manifest name>``."""
    from threeds_mcp.testapp import TEST_APP_NAME  # noqa: PLC0415 - kept local: testapp imports little, but stay cycle-safe

    if process_name == TEST_APP_NAME:
        return TEST_APP
    return APP_PREFIX + manifest_name


def is_context_name(name: str) -> bool:
    """True for a context this tracker knows (``unknown`` is the absence of one)."""
    if name in (TEST_APP, HOME, NO_APP, FTPD, HOME_CLOSE_PROMPT, *FBI_CONTEXTS):
        return True
    return name.startswith(APP_PREFIX) and len(name) > len(APP_PREFIX)


def a_role(name: str) -> ARole:
    """What a lone A does in context ``name`` (``none`` for an unknown or app context)."""
    return A_ROLE.get(name, "none")


def keeps(context: str, buttons: Sequence[str]) -> bool:
    """True when an input made of ``buttons`` leaves ``context`` unchanged.

    An empty input (a neutral step) never changes anything. ``unknown`` is kept by everything: only a
    verified bootstrap leaves it.
    """
    pressed = set(buttons)
    if not pressed or context == UNKNOWN:
        return True
    if context == TEST_APP:
        return not pressed & _NEVER_KEEPS_TEST_APP
    if context == HOME:
        return pressed <= DPAD
    return False


@dataclass(frozen=True)
class TemplateMark:
    """A template match attempt: which context, which template, matched or not, and the input count when noted."""

    context: str
    template_id: str
    matched: bool
    mono: float
    inputs_at: int


@dataclass(frozen=True)
class AProbeMark:
    """An A-probe result: the context the A was sent from, whether a BMP appeared, the input count when noted."""

    context: str
    bmp: bool
    inputs_at: int


@dataclass(frozen=True)
class MenuStatus:
    """The Rosalina menu as far as the server can prove: ``closed`` or ``deferred`` (unproven), since when, why."""

    state: MenuState
    since_mono: float
    reason: str


@dataclass(frozen=True)
class _InputRec:
    names: tuple[str, ...]
    origin: str
    context: str  # the context the input was sent from (before the input dropped it)
    count: int  # the input counter after this input
    template_ok: bool  # a matched template mark for ``context`` was the latest input-free fact when it was sent


class ContextTracker:
    """Implements ``ContextFacade``. ``home_allowed`` says whether ``home_navigation`` is cleared.

    ``menu_initial`` is ``deferred`` for a real server (nothing proves the menu closed at start); Phase 1 fixtures
    that need a settled menu pass ``closed``. ``inert_keys`` returns the ``menu_inert_keys`` flag's keys (None =
    flag off); ``new_process_frame_ok`` is the ``vrun_under_menu_pauses`` flag.
    """

    def __init__(
        self,
        mono: Callable[[], float],
        home_allowed: Callable[[], bool] = lambda: False,
        *,
        menu_initial: MenuState = "deferred",
        inert_keys: Callable[[], frozenset[str] | None] = lambda: None,
        new_process_frame_ok: Callable[[], bool] = lambda: False,
    ) -> None:
        self._mono = mono
        self._home_allowed = home_allowed
        self._inert_keys = inert_keys
        self._frame_ok = new_process_frame_ok
        self._state = ContextState()
        self._menu = MenuStatus(menu_initial, 0.0, "start" if menu_initial == "deferred" else "initial")
        self._inputs = 0  # inputs noted since the process started (neutral steps do not count)
        self._tmpl: TemplateMark | None = None
        self._aprobe: AProbeMark | None = None
        self._last: _InputRec | None = None
        self._tail = False
        self._proc_launched = False  # the last process change was this server's launch ...
        self._proc_deferred = False  # ... made while the menu was deferred

    # ---- the context (Phase 1) -------------------------------------------------------------------
    def current(self) -> ContextState:
        """Return the current context (never raises)."""
        return self._state

    def note_input(self, buttons: Sequence[str], origin: Origin = "tool") -> None:
        """Record an input; it keeps the context only by this module's rules, else the context drops to unknown.

        Origin ``macro`` (the shot macro's own scripts) keeps the context: the macro proves the result itself."""
        names = tuple(buttons)
        context, before = self._state.name, self._inputs
        if names:
            template_ok = bool(
                self._tmpl and self._tmpl.matched and self._tmpl.context == context and self._tmpl.inputs_at == before
            )
            self._inputs += 1
            self._last = _InputRec(names, origin, context, self._inputs, template_ok)
            if self._tail and origin == "macro" and names == ("B",):
                self._tail = False  # the B tail is one play
        if context == UNKNOWN:
            return
        if (origin == "macro" and names) or keeps(context, names):
            if names:
                self._state = ContextState(
                    context, self._state.how, self._state.set_mono, self._state.inputs_since + 1, self._state.proven
                )
            return
        self.invalidate()

    def set(self, name: str, how: str) -> None:
        """Set a verified context. ``home`` needs ``home_navigation``; a name outside ``SETTABLE`` / ``app:*`` is an error."""
        if name != UNKNOWN and name not in SETTABLE and not is_app(name):
            raise ValueError(f"unknown context name {name!r}")
        if name == HOME and not self._home_allowed():
            raise ValueError("the home context needs the home_navigation flag")
        self._state = ContextState(name, how, self._mono(), 0)

    def invalidate(self) -> None:
        """Drop to ``unknown`` (a latch, an input that does not keep the context). The menu state is untouched."""
        self._tail = False
        self._state = ContextState(UNKNOWN, "none", self._mono(), 0)

    def expect(self, name: str) -> None:
        """Enter ``name`` as expected, not proven: the step's own effect has not been shown yet."""
        if not is_context_name(name):
            raise ValueError(f"unknown context name {name!r}")
        self._state = ContextState(name, "expected", self._mono(), 0, False)

    def note_process_change(self, name: str, appeared: bool, *, launched_here: bool = False) -> None:
        """A process appeared or left: the context becomes unknown, or ``no_app`` when told the last app left
        (``name == NO_APP`` and not ``appeared``). The menu state is untouched; the launch is remembered for ``frame``."""
        if launched_here and appeared:  # only a newer launch replaces the memory; other changes never clear it
            self._proc_launched = True
            self._proc_deferred = self._menu.state == "deferred"
        if name == NO_APP and not appeared:
            self._state = ContextState(NO_APP, "process", self._mono(), 0)
        else:
            self.invalidate()

    # ---- templates --------------------------------------------------------------------------------
    def note_template(self, name: str, template_id: str, matched: bool) -> None:
        """Record a template match attempt for context ``name`` (at the current input count)."""
        self._tmpl = TemplateMark(name, template_id, matched, self._mono(), self._inputs)

    def last_template(self) -> TemplateMark | None:
        """The latest template mark, or None."""
        return self._tmpl

    def prove(self, name: str, template_id: str) -> None:
        """After a matched mark for ``name`` / ``template_id`` (and no input since): the context is proven by the template."""
        mark = self._tmpl
        if mark is None or not mark.matched or mark.context != name or mark.template_id != template_id:
            raise ValueError(f"no matched template mark for {name!r} / {template_id!r}")
        if self._state.name != name:
            raise ValueError(f"the current context is {self._state.name!r}, not {name!r}")
        self._state = ContextState(name, "template", self._mono(), 0, True)

    # ---- the menu state (PLAN 3.1) ------------------------------------------------------------------
    def menu(self) -> MenuStatus:
        """The menu state: closed or deferred, since when, why."""
        return self._menu

    def defer(self, reason: str) -> None:
        """The Rosalina menu may be open until a settle effect says otherwise."""
        self._tail = False
        self._menu = MenuStatus("deferred", self._mono(), reason)

    def require_closed(self) -> None:
        """Raise ``Refused(MENU_UNPROVEN)`` when the menu is deferred."""
        if self._menu.state == "deferred":
            raise Refused(Reason.MENU_UNPROVEN, self._why("this move needs a proven-closed Rosalina menu"))

    def disarm_tail(self) -> None:
        """Drop an unused tail (the call that armed it is over)."""
        self._tail = False

    def arm_tail(self) -> None:
        """Allow one B-only macro play: the B tail of a BMP this call's macro or A-probe found (PLAN 3.1 d)."""
        self._tail = True

    def note_aprobe(self, bmp: bool) -> None:
        """Record the A-probe's result for the last input (the context it was sent from)."""
        if self._last is None:
            raise ValueError("no input to attach an A-probe result to")
        self._aprobe = AProbeMark(self._last.context, bmp, self._inputs)

    def settle_menu(self, effect: SettleEffect, *, launched_here: bool = False) -> bool:
        """Settle a deferred menu. ``get`` / ``launch`` / ``close`` need the last input to be a lone A from an
        A-probe that saw no BMP, with nothing sent since; ``frame`` settles unless this server launched that process
        while the menu was deferred and ``vrun_under_menu_pauses`` is off; ``guard`` always settles, and so does ``arm`` (the
        console's own answer to an ARM; the gate defers again after one play, so the launch memory is kept). False leaves it deferred."""
        if self._menu.state == "closed":
            return True
        if effect in ("get", "launch", "close"):
            last, probe = self._last, self._aprobe
            clear = bool(
                last and probe and last.origin == "a_probe" and last.names == ("A",)
                and not probe.bmp and probe.inputs_at == self._inputs == last.count
            )  # fmt: skip
            if not clear:
                return False
        elif effect == "frame":
            if launched_here or self._proc_launched:
                was_deferred = self._proc_deferred if self._proc_launched else True  # unrecorded launch: deferred now
                if was_deferred and not self._frame_ok():
                    return False
        elif effect not in ("guard", "arm"):
            raise ValueError(f"unknown settle effect {effect!r}")
        self._menu = MenuStatus("closed", self._mono(), effect)
        if effect != "arm":
            self._proc_launched = self._proc_deferred = False  # a successful settle ends the memory
        return True

    def admit(self, buttons: Sequence[str], origin: Origin = "tool") -> None:
        """Raise ``Refused(MENU_UNPROVEN)`` unless this input is allowed in the menu state (PLAN 3.1 rows a-e).

        Closed menu: everything is allowed (Phase 1 rules apply). Deferred: no input at all (e); origin ``macro``:
        the open script (a, role intended or inert, other keys inside ``menu_inert_keys``), a lone B in the test app
        (c) or with the tail armed (d); origin ``a_probe``: a lone A (b, b'). Everything else is refused."""
        if self._menu.state == "closed":
            return
        names = set(buttons)
        if not names:
            return
        if origin == "macro":
            if names == {"B"} and (self._tail or self._state.name == TEST_APP):
                return
            if "A" in names and a_role(self._state.name) in ("intended", "inert"):
                allowed = self._inert_keys()
                if allowed is not None and names - {"A"} <= allowed:
                    return
        elif origin == "a_probe" and names == {"A"} and (self._admit_b() or self._admit_b_prime()):
            return
        raise Refused(
            Reason.MENU_UNPROVEN,
            self._why(f"{'+'.join(sorted(names))} from {origin} in context {self._state.name} is not allowed"),
        )

    def _admit_b(self) -> bool:
        """Row (b): the last template mark is matched, for this context, with no input since; A here is intended or inert."""
        mark = self._tmpl
        return bool(
            mark and mark.matched and mark.context == self._state.name and mark.inputs_at == self._inputs
            and self._mono() - mark.mono <= TEMPLATE_MAX_AGE_S
            and a_role(self._state.name) in ("intended", "inert")
        )  # fmt: skip

    def _admit_b_prime(self) -> bool:
        """Row (b'): a lone A in ``fbi_title_action`` (never shot) right after a lone A from a matched ``fbi_titles``
        whose A-probe saw no BMP, and nothing since."""
        last, probe = self._last, self._aprobe
        return bool(
            self._state.name == FBI_TITLE_ACTION and last and probe
            and last.names == ("A",) and last.origin == "a_probe" and last.context == FBI_TITLES and last.template_ok
            and probe.context == FBI_TITLES and not probe.bmp and probe.inputs_at == self._inputs == last.count
        )  # fmt: skip

    def _why(self, what: str) -> str:
        return (
            f"{what}; the Rosalina menu is unproven ({self._menu.reason}). "
            "Run n3ds_context to answer the guard question, or use a step that proves it"
        )


def is_app(name: str) -> bool:
    """True for an ``app:<manifest>`` context name."""
    return name.startswith(APP_PREFIX) and len(name) > len(APP_PREFIX)
