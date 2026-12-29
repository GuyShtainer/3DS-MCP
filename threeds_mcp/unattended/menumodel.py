"""What the menu bar icon says, from facts that were read elsewhere (UNATTENDED-SWITCH-PLAN 1.3 and 1.4).

The rule: the icon never says something that is not so. Where a fact cannot be seen, the line says so. No clock and no
files of its own, with one exception: ``controlcmd.refusal_sentence`` reads the time of the kept refusal.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from threeds_mcp.guard import clean_text
from threeds_mcp.unattended import controlcmd
from threeds_mcp.unattended.menuline import Line, Row, wrap

WARN_DAYS = 3  # the rules file is mentioned from here on
SHAPES = {1: "busy", 2: "off", 3: "off", 4: "needs", 5: "needs", 6: "unknown", 7: "unknown", 8: "on", 9: "on",
          10: "needs", 11: "needs"}  # by the state's number in the plan's table
SWITCH_TEXT = "Unattended mode"
AGENTS_TEXT = "Agents may use this switch"
ONLY_SWITCH = "Only the switch, not the console."
NOT_CHECKED = "Not checked: whether the console is on."
UPDATE_APP = "Run 3ds-mcp menubar to update this icon."
QUIT_TEXT = "Quit this icon (the keeper goes on)"
NOT_KNOWN = "Not known: the program could not look."


@dataclass(frozen=True)
class Facts:
    """Everything one menu is made of. ``here`` holds ``controlcmd.console_here`` by id; ``clicked`` the kept refused
    click while it still counts; ``failing`` the ids whose sends fail now, ``failed_before`` those with old errors."""

    answer: controlcmd.Answer | None = None
    keeper_locked: bool = False
    window_locked: bool = False
    switching: bool = False
    wanted: bool = False
    here: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    policy_code: str = ""
    days_left: int | None = None
    refusal: str | None = None
    agents_allowed: bool = True
    agents_problem: str = ""
    last: Mapping[str, Any] | None = None
    clicked: Mapping[str, Any] | None = None
    failing: tuple[str, ...] = ()
    failed_before: tuple[str, ...] = ()
    app_old: bool = False


def _reply_ids(answer: controlcmd.Answer | None) -> Mapping[str, Mapping[str, Any]] | None:
    """The consoles of a reply; None when the reply does not hold them as it should."""
    ids = answer.reply.get("ids") if answer is not None else None
    if isinstance(ids, dict) and all(isinstance(entry, dict) for entry in ids.values()):
        return ids
    return None


def _is_keeper(facts: Facts) -> bool:
    return facts.answer is not None and facts.answer.is_keeper and _reply_ids(facts.answer) is not None


def window_open(facts: Facts) -> bool:
    """True when a guard window holds its lock or answers."""
    return facts.window_locked or (facts.answer is not None and facts.answer.is_window)


def _needs_hand(entry: Mapping[str, Any]) -> bool:
    """A park that waits for a person. A pause until midnight does not, nor does a console the rules leave out."""
    park = entry.get("park")
    return isinstance(park, dict) and bool(park.get("parked")) and park.get("reason") != "recover_cap"


def _playing(facts: Facts) -> list[str]:
    return [ident for ident, entry in (_reply_ids(facts.answer) or {}).items() if entry.get("playing")]


def state(facts: Facts) -> int:
    """The number of the row of the plan's table 1.3 that is true; the first of 1, 4 to 7, 10, 11, 9, 8, 2, 3."""
    if facts.switching:
        return 1
    if not _is_keeper(facts):
        if facts.wanted and not facts.keeper_locked:
            return 4
        if facts.keeper_locked and window_open(facts):
            return 5
        if facts.answer is not None and not facts.answer.is_window:
            return 7
        if facts.keeper_locked:
            return 6
        return 3 if window_open(facts) else 2
    if facts.failing:
        return 10
    if facts.policy_code or any(_needs_hand(entry) for entry in _reply_ids(facts.answer).values()):
        return 11
    return 9 if _playing(facts) else 8


def _names(idents: list[str] | tuple[str, ...]) -> str:
    return ", ".join(clean_text(ident) for ident in idents)


def _head(number: int, facts: Facts) -> tuple[str, list[str]]:
    """The first line of state ``number`` and its details."""
    match number:
        case 1:
            return "Switching.", []
        case 2:
            return "Off.", []
        case 3:
            return "Off. A guard window is open.", []
        case 4:
            kept = [controlcmd.refusal_sentence(facts.refusal)] if facts.refusal else []
            return "Switched on, but not running.", kept
        case 5:
            return "On, but it waits until the guard window closes.", []
        case 6:
            return controlcmd.NOT_ANSWERING, []
        case 7:
            return controlcmd.NOT_UNDERSTOOD, []
        case 8:
            return "On. Nothing is playing.", []
        case 9:
            return f"On. Playing on {_names(_playing(facts))}.", []
        case 10:
            return f"On, but nothing can be sent to {_names(facts.failing)}.", [controlcmd.NETWORK_HINT]
        case _:
            return "On, but it needs you.", []


def _texts(text: str, kind: str = "text") -> list[Row]:
    return [Row(kind, part) for part in wrap(text)]


def _console_rows(facts: Facts) -> list[Row]:
    """One line per console that is not simply fine, in the words of ``status``."""
    if _is_keeper(facts):
        entries = dict(_reply_ids(facts.answer))
    else:  # as `status`: a window's own entry over what the folder says
        window = _reply_ids(facts.answer) if facts.answer is not None and facts.answer.is_window else None
        ids = window if window is not None else facts.here
        entries = {ident: {**facts.here.get(ident, {}), **ids[ident]} for ident in ids}
    rows = []
    for ident, entry in entries.items():
        line = controlcmd.console_line(ident, entry)
        if line != f"{clean_text(ident)}: not latched, not parked":
            rows += _texts(line)
    return rows


def _rules_row(facts: Facts) -> list[Row]:
    if facts.policy_code:
        code = clean_text(facts.policy_code)
        return _texts(f"Rules file cannot be used ({code}); see: 3ds-mcp policy doctor")
    if facts.days_left is None or facts.days_left > WARN_DAYS:
        return []
    if facts.days_left <= 0:
        return _texts("Rules file: today is its last day.")
    return _texts(f"Rules file: {facts.days_left} day{'' if facts.days_left == 1 else 's'} left.")


def _last_text(last: Mapping[str, Any]) -> str:
    folder = clean_text(last.get("folder"))
    by = {"app": "from the guard app", "menu": "from this menu", "terminal": "in a terminal",
          "agent": f"by an agent in {folder}" if folder else "by an agent"}.get(last["by"], "by an unknown caller")  # fmt: skip
    try:
        when = time.strftime("%Y-%m-%d %H:%M", time.localtime(last["at"]))
    except (OverflowError, ValueError, OSError):
        when = "at a time not known"
    return f"Last switched: {'on' if last['on'] else 'off'}, {by}, {when}."


def _switch_rows(number: int, facts: Facts) -> list[Row]:
    """The two clicks and what belongs under them."""
    tick = facts.wanted or facts.keeper_locked or _is_keeper(facts)
    run = ("unattended", "off" if tick or number == 1 else "on", "--by", "menu")  # off never waits behind a switch
    allowed = facts.agents_allowed
    rows = [
        Row("click", SWITCH_TEXT, tick, run),
        Row("click", AGENTS_TEXT, allowed, ("unattended", "agents", "forbid" if allowed else "allow", "--by", "menu")),
        Row("note", ONLY_SWITCH),
    ]
    if facts.agents_problem:
        rows += _texts(clean_text(facts.agents_problem), "note")
    if facts.last is not None:
        rows += _texts(_last_text(facts.last))
    if facts.app_old:
        rows += _texts(UPDATE_APP)
    return rows


def build(facts: Facts) -> Line:
    """The whole menu for ``facts``. A refused click turns any state but a running switch into "needs you"."""
    number = state(facts)
    first, details = _head(number, facts)
    shape, says = SHAPES[number], f"3ds-mcp unattended: {first}"
    rows = _texts(first)
    if facts.clicked is not None and number != 1:
        shape, says = "needs", f"{says} The last click was refused."
        for line in facts.clicked["lines"]:
            rows += _texts(clean_text(line))
    for detail in details:
        rows += _texts(detail)
    if number in (8, 9, 10, 11):
        if number == 8:
            rows.append(Row("note", NOT_CHECKED))
        if facts.failed_before:
            rows += _texts(f"Some sends to {_names(facts.failed_before)} failed earlier.", "note")
    rows += _console_rows(facts) + _rules_row(facts)
    rows += [Row("sep"), *_switch_rows(number, facts), Row("sep"), Row("quit", QUIT_TEXT)]
    return Line(shape, says, tuple(rows))


def lost() -> Line:
    """The menu when the facts could not be read at all: not known, and nothing to click."""
    return Line("unknown", f"3ds-mcp unattended: {NOT_KNOWN}", (*_texts(NOT_KNOWN), Row("sep"), Row("quit", QUIT_TEXT)))
