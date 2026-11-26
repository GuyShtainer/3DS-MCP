"""The callables every ``Runner`` now requires (K7-2b review S6): a test binds the quiet ones here and overrides the one it is about."""

from __future__ import annotations

from typing import Any


async def no_catch() -> str:
    return "none"


def bound(plan: Any, **over: Any) -> dict[str, Any]:
    """Every required keyword of ``Runner``, bound to "nothing is on, nothing is wrong"; ``over`` replaces any of them."""
    kw: dict[str, Any] = {
        "digest_now": lambda: plan.digest, "catch_state": no_catch, "left_on": lambda: (), "overrides_left": lambda: (),
        "state_check": lambda: None, "ledger_tags": lambda: (), "emulator": False,
    }
    kw.update(over)
    return kw
