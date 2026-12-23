"""What a guard answer means for a manifest accept (item mcp-344, HF-M): only a pressed key is a decline.

The guard answers ``"key n"`` when the human pressed ``n``. Everything else that is not a yes (``timeout``,
``key e``, ``key q``, ``client gone``, a transport error text) is a non-answer: it is not remembered as a no, but
a re-ask is spaced by a gap and capped per (name, digest) in this process.
"""

from __future__ import annotations

from threeds_mcp.server.facade import ConfirmResult, GuardFacade

HUMAN_NO_REASON = "key n"
HUMAN_YES_REASONS = ("", "key y")  # the guard socket sends no reason on a yes (``guard.py`` ``_confirm``); an engine caller sees "key y"
REASK_GAP_S = 30.0
REASK_CAP = 3
UNATTENDED_REASON = "unattended"  # the keeper's answer to every question, given at once
NOBODY = "the console runs unattended: nobody is at the guard window"


def is_human_no(answer: ConfirmResult) -> bool:
    """True only when the human pressed ``n`` (a non-yes whose reason is exactly ``key n``)."""
    return answer.yes is not True and answer.reason == HUMAN_NO_REASON


def is_human_yes(answer: ConfirmResult) -> bool:
    """True only for a yes the key handler gave: ``yes is True`` and no other reason (a standing grant's text is not one)."""
    return answer.yes is True and answer.reason in HUMAN_YES_REASONS


def is_unattended(answer: ConfirmResult) -> bool:
    """True when nobody was asked: a non-yes whose reason is exactly ``unattended``. It is neither a no nor a late answer."""
    return answer.yes is not True and answer.reason == UNATTENDED_REASON


async def under_keeper(guard: GuardFacade | None) -> bool:
    """True when the guard that answers ``status()`` is not the window (an unknown mode counts as a keeper).

    False with no guard, a guard with no ``status`` method, or one that is not reachable: those keep the window's path,
    which still needs a person's yes.
    """
    status_of = getattr(guard, "status", None)
    if status_of is None:
        return False
    status = await status_of()
    return status.reachable and status.mode != "window"


class ReaskBook:
    """Per key: how many non-answers so far and when the last ask was. In memory, one process."""

    def __init__(self, gap_s: float = REASK_GAP_S, cap: int = REASK_CAP) -> None:
        self._gap_s = gap_s
        self._cap = cap
        self._counts: dict[object, int] = {}
        self._last: dict[object, float] = {}

    def check(self, key: object, now: float) -> str | None:
        """A refusal text when ``key`` may not be asked now, else None. A refusal sends no prompt."""
        if self._counts.get(key, 0) >= self._cap:
            return (
                f"asked {self._cap} times with no answer in the guard window: not asking again until the manifest "
                "changes or the server restarts"
            )
        last = self._last.get(key)
        if last is not None and now - last < self._gap_s:
            return f"no answer to the last question: not a no; ask again in {int(self._gap_s - (now - last)) + 1} s"
        return None

    def note_unanswered(self, key: object, now: float) -> None:
        """Record one more non-answer for ``key`` at ``now``."""
        self._counts[key] = self._counts.get(key, 0) + 1
        self._last[key] = now
