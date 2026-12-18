"""The stop's cleanup, in order (MULTI-CONSOLE 4.4): end every stream; send neutral to every console; delete the runner's test files by
their recorded names; release ``heavy.lock``; write the summary line last (with the rule that fired). Every step runs even if an earlier one
raised; the failures are returned, never swallowed."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

STEP_ORDER = ("streams", "neutral", "files", "lock", "summary")


@dataclass(frozen=True)
class CleanupResult:
    order: tuple[str, ...]
    failures: dict[str, str]


def run_cleanup(steps: dict[str, Callable[[], object]], *, order: Sequence[str] = STEP_ORDER) -> CleanupResult:
    """``steps`` must name exactly ``STEP_ORDER``'s steps. Each is called once, in order; an exception is recorded and the next one runs."""
    if set(steps) != set(order):
        raise ValueError(f"cleanup steps must be exactly {list(order)}")
    ran: list[str] = []
    failures: dict[str, str] = {}
    for name in order:
        ran.append(name)
        try:
            steps[name]()
        except Exception as exc:  # noqa: BLE001 - the later steps (the lock, the summary) must still run
            failures[name] = f"{type(exc).__name__}: {exc}"
    return CleanupResult(tuple(ran), failures)
