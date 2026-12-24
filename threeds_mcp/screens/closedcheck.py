"""``ClosedCheck`` providers: is the Rosalina menu closed and the app running again? (PLAN 3.7, R2-M6)

* ``g_frame``  two reads of the test app's frame counter 100 ms apart through ``console.gdb.read``
  (each one attach, read, detach unless ``gdb_read_running``: that is the GDB client's job). It also
  serves as the *proof* that an app runs after a failed shot.
* ``confirm``  the guard asks the human: "Is the Rosalina menu closed?". No answer is no.
* ``deferred`` (Phase 2) says "cannot tell, and do not ask": the menu stays *deferred* until an effect proves it
  closed (PLAN 3.1). Used for every FBI context and the HOME close prompt; no human is asked after each shot.
* ``camera``   a stub that always says ``unknown`` until ``camera_closed_check`` is built and proven.

A chain asks its providers in order; the first definite answer (yes or no) wins, ``unknown`` falls
through to the next, and all-unknown stays unknown.
"""

from __future__ import annotations

import struct
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from enum import Enum
from typing import Protocol

import anyio

from threeds_mcp.screens.consent import guard_words
from threeds_mcp.screens.timing import CONFIRM_MARGIN_S, G_FRAME_GAP_MS, GDB_CALL_TIMEOUT_S
from threeds_mcp.server.answers import NOBODY, is_unattended
from threeds_mcp.server.facade import GdbFacade, GuardFacade
from threeds_mcp.server.results import Reason, Refused

CLOSED_QUESTION = "Is the Rosalina menu closed?"
Sleep = Callable[[float], Awaitable[None]]
# What a provider swallows as "could not tell": a dead link, a stalled read, a refused attach.
# NotImplementedError (an unbuilt lane) is a RuntimeError.
PROVIDER_ERRORS = (OSError, TimeoutError, RuntimeError, ValueError, KeyError)


class Verdict(str, Enum):
    """A closed check's answer."""

    YES = "yes"
    NO = "no"
    UNKNOWN = "unknown"
    DEFERRED = "deferred"  # a definite "unproven for now": the chain stops here; the menu state becomes deferred


@dataclass(frozen=True)
class CheckResult:
    """One answer, who gave it and why."""

    verdict: Verdict
    provider: str
    detail: str = ""


class ClosedCheck(Protocol):
    """A provider of "the menu is closed"."""

    name: str

    async def check(self, tool: str) -> CheckResult:
        """Answer for ``tool`` (the tool name the guard shows in a confirmation)."""
        ...


class GFrameCheck:
    """Two frame-counter reads 100 ms apart: advancing means the app runs, equal means it is frozen."""

    name = "g_frame"

    def __init__(self, gdb: GdbFacade, target: str, symbol: str, sleep: Sleep) -> None:
        self._gdb, self._target, self._symbol, self._sleep = gdb, target, symbol, sleep

    async def read_frame(self) -> int:
        """Read the counter once (a little-endian u32)."""
        with anyio.fail_after(GDB_CALL_TIMEOUT_S):  # inside the macro's shield: every call has its own bound
            raw = await self._gdb.read(self._target, self._symbol, 4)
        if len(raw) < 4:
            raise ValueError("short g_frame read")
        return struct.unpack("<I", raw[:4])[0]

    async def advancing(self, gap_ms: int = G_FRAME_GAP_MS) -> bool | None:
        """True when the counter moved between two reads ``gap_ms`` apart, False when it did not, None when a read failed."""
        try:
            first = await self.read_frame()
            await self._sleep(gap_ms / 1000.0)
            second = await self.read_frame()
        except PROVIDER_ERRORS:
            return None
        return second != first

    async def check(self, tool: str) -> CheckResult:
        """Yes when the counter advances, no when it is frozen, unknown when a read failed."""
        moved = await self.advancing()
        if moved is None:
            return CheckResult(Verdict.UNKNOWN, self.name, "g_frame could not be read")
        if moved:
            return CheckResult(Verdict.YES, self.name, "g_frame advancing")
        return CheckResult(Verdict.NO, self.name, "g_frame frozen")


class ConfirmCheck:
    """The guard window asks the human; only an explicit ``y`` is yes."""

    name = "confirm"

    def __init__(self, guard: GuardFacade, question: str = CLOSED_QUESTION, bound_s: float | None = None,
                 *, in_macro: bool = False) -> None:
        self._guard, self._question = guard, question
        self._in_macro = in_macro  # after the macro's plays a refusal would skip the latch: "unattended" is a no there
        self._bound_s = bound_s  # the longest the human may take (+ margin); None: only the caller's bound applies

    async def check(self, tool: str) -> CheckResult:
        """Yes on ``y``, no on anything else (a timeout included), unknown when the guard cannot ask.

        Under a keeper nobody was asked: ``Refused`` ``needs_human``, except inside the macro, where it is a no."""
        try:
            if self._bound_s is None:
                answer = await self._guard.confirm(self._question, tool)
            else:
                with anyio.fail_after(self._bound_s + CONFIRM_MARGIN_S):
                    answer = await self._guard.confirm(self._question, tool)
        except PROVIDER_ERRORS as exc:
            return CheckResult(Verdict.UNKNOWN, self.name, f"guard could not ask: {type(exc).__name__}")
        if is_unattended(answer) and not self._in_macro:
            raise Refused(Reason.NEEDS_HUMAN, f"{NOBODY}, so the question cannot be answered: {self._question}")
        if answer.yes:
            return CheckResult(Verdict.YES, self.name, "confirmed by the user")
        return CheckResult(Verdict.NO, self.name, guard_words(answer.reason) or "not confirmed")


class CameraCheck:
    """The camera classifier stub: always ``unknown`` until ``camera_closed_check`` is built (Phase 2)."""

    name = "camera"

    async def check(self, tool: str) -> CheckResult:
        """Say unknown."""
        return CheckResult(Verdict.UNKNOWN, self.name, "the camera classifier is not built")


class DeferredCheck:
    """Always ``deferred``: the closed check of a context where nothing can prove the menu closed (FBI, PLAN 3.1)."""

    name = "deferred"

    async def check(self, tool: str) -> CheckResult:
        """Say deferred."""
        return CheckResult(Verdict.DEFERRED, self.name, "the menu stays unproven until a later effect settles it")


class ChainCheck:
    """Ask providers in order; the first definite answer wins."""

    def __init__(self, providers: Sequence[ClosedCheck]) -> None:
        if not providers:
            raise ValueError("a closed check needs at least one provider")
        self._providers = tuple(providers)

    @property
    def names(self) -> tuple[str, ...]:
        """The provider names, in asking order."""
        return tuple(p.name for p in self._providers)

    async def check(self, tool: str) -> CheckResult:
        """Return the first definite answer (yes, no or deferred); else the last unknown."""
        last = CheckResult(Verdict.UNKNOWN, "none", "no provider")
        for provider in self._providers:
            last = await provider.check(tool)
            if last.verdict is not Verdict.UNKNOWN:
                return last
        return last
