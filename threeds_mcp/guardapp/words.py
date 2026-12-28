"""What to tell a person to do at the guard: one wording for each guard that may answer.

The guard is either the guard app (buttons) or the terminal window of ``3ds-mcp guard`` (keys). Its ``status`` reply says
which: the app sends ``front: "app"``, the terminal window sends neither that nor the keeper's ``mode``. When neither can
be told apart, the words name both.
"""

from __future__ import annotations

from collections.abc import Mapping

APP, WINDOW, UNKNOWN = "app", "window", ""
UNLOCK_BUTTON = '"I looked. Unlock" in the guard app'


def front_of(reply: Mapping[str, object]) -> str:
    """Which guard sent this ``status`` reply."""
    if reply.get("front") == APP:
        return APP
    return WINDOW if reply.get("ok") is True and "mode" not in reply else UNKNOWN


def give_time(front: str, minutes: int, pick: str = "") -> str:
    """How a person gives ``minutes`` of time to a test run; ``pick`` is its name in the terminal window's chooser."""
    app = 'click "Allow 2 hours" (or "Give it to this test run") in the guard app'
    keys = f"press g for at least {minutes} min" + (f" (pick {pick} if the chooser opens)" if pick else "")
    if front == APP:
        return app
    return keys if front == WINDOW else f"{app}, or {keys} in the guard window"


def stress_time(front: str) -> str:
    """How a person gives a stress run its time: it waits, and says nothing about how long."""
    app = 'click "Allow 2 hours" (or "Give it to this test run") in the guard app'
    keys = "bind this runner (b), then grant the lease (g)"
    if front == APP:
        return app
    return keys if front == WINDOW else f"{app}, or {keys} in the guard window"


def unlock(front: str) -> str:
    """How a person clears a latch."""
    app, keys = f"click {UNLOCK_BUTTON}", "clear it with c in the guard window"
    if front == APP:
        return app
    return keys if front == WINDOW else f"{app}, or {keys}"


UNLOCK = unlock(UNKNOWN)  # for a text written where nobody has asked which guard answers
GIVE_LEASE = 'click "Allow 2 hours" in the guard app, or press g in the guard window'


def allow_client(front: str) -> str:
    """The refusal to a client the guard does not have bound."""
    app = 'click "Allow" in the guard app'
    keys = "press b in the guard window and pick this server's code"
    how = app if front == APP else keys if front == WINDOW else f"{app}, or {keys}"
    return f"{how} (n3ds_status shows it)"
