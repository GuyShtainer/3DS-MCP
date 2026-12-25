"""The line by which Python tells the menu bar app what to draw (UNATTENDED-SWITCH-PLAN 1.2). Python decides every word.

``{"v":1,"shape":…,"says":…,"rows":[…]}``, or ``ALIVE``. A row is ``{"kind","text","tick"}``, and on a ``click`` that
can be clicked also ``run``: the arguments after ``3ds-mcp``. A click without ``run`` is greyed out.
"""

from __future__ import annotations

import json
import textwrap
from dataclasses import dataclass

V = 1
SHAPES = ("on", "off", "needs", "busy", "unknown")
KINDS = ("text", "note", "click", "sep", "quit")


def _compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"))


ALIVE = _compact({"v": V, "alive": True})


@dataclass(frozen=True)
class Row:
    """One row of the menu; ``tick`` is None for a row that has none."""

    kind: str
    text: str = ""
    tick: bool | None = None
    run: tuple[str, ...] = ()


@dataclass(frozen=True)
class Line:
    """The whole menu: the icon's ``shape``, what it ``says`` (for VoiceOver) and its rows."""

    shape: str
    says: str
    rows: tuple[Row, ...]

    def dumps(self) -> str:
        """One line of JSON. Raises ``ValueError`` for an unknown shape or kind, and for ``run`` on no click."""
        if self.shape not in SHAPES:
            raise ValueError(f"unknown shape {self.shape!r}")
        rows = []
        for row in self.rows:
            if row.kind not in KINDS:
                raise ValueError(f"unknown kind {row.kind!r}")
            if row.run and row.kind != "click":
                raise ValueError(f"a {row.kind!r} row cannot run anything")
            entry = {"kind": row.kind, "text": row.text, "tick": row.tick}
            if row.run:
                entry["run"] = list(row.run)
            rows.append(entry)
        return _compact({"v": V, "shape": self.shape, "says": self.says, "rows": rows})


def wrap(text: str, width: int = 60) -> list[str]:
    """``text`` in lines of at most ``width`` characters, broken at spaces only (a longer word keeps its own line)."""
    return textwrap.wrap(text, width, break_long_words=False, break_on_hyphens=False)
