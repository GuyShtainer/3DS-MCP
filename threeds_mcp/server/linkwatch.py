"""What the server knows about the console link between calls (wiring, WIRING-NOTES lane I and W1 rows).

When the GDB client finds a live connection dead (a console reboot looks like this), the console may have
restarted: the old process's addresses must not stay readable, the context is stale, and nobody has shown that
input still reaches the console. ``LinkWatch.lost`` records that; the gate then refuses every play except the
health tools until one of them returns OK (PLAN 3.4: ir_health "after every reconnect").
"""

from __future__ import annotations

HEALTH_TOOLS = frozenset({"n3ds_ir_health", "n3ds_screenshot"})  # an OK of either proves input arrives again


class LinkWatch:
    """``due`` is why a health check is owed (empty when none). ``events`` counts link losses (for status)."""

    def __init__(self) -> None:
        self.due = ""
        self.events = 0

    def lost(self, why: str) -> None:
        """The link was found dead: a health check is owed before any other input."""
        self.due = why or "the console link was lost"
        self.events += 1

    def owe(self, why: str) -> None:
        """A health check is owed for a reason that is not a loss (the link just armed input: nothing shows yet that packets land)."""
        self.due = why

    def healthy(self, tool: str) -> None:
        """``tool`` returned OK; when it is a health tool, nothing is owed any more."""
        if tool in HEALTH_TOOLS:
            self.due = ""

    def describe(self) -> dict[str, object]:
        """For ``n3ds_status``."""
        return {"health_due": self.due, "link_losses": self.events}
