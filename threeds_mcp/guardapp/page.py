"""The switches page of the guard app (docs/rosalina-mcp/TOGGLES-PLAN.md section 6): state in, rows out; button id in, new
positions out. It reads no file and writes none; ``pagefiles`` gathers the state and carries out what a click asks for.

A button that lets chats do more (toward On, more time, more chats, a yes) has ``yes`` set: it takes a real click by
hand, a second after it showed. A button that lets them do less works at once.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from threeds_mcp.guard import clean_text
from threeds_mcp.guardapp.pages import name_of
from threeds_mcp.unattended import positions as pos
from threeds_mcp.unattended.policy import Policy

PAGE_ID = 2_000_000_000  # the "card" of a click on the page
HAND_OVER = frozenset({"full_on", "full_off", "renew", "tests"})  # ids the app's other acts take (``Flows.act``)
NOT_COUNTED = "NOT COUNTED. That button does nothing now."
WILL_FINISH = "A copy, stream or recording that runs will finish."
MAX_ENDED = 100  # ended chats kept in the file
ASK_TEXT = 1200  # characters of a question's own words that are shown
ASK_LINE = 200  # and of one line of them
_LEVELS = (pos.OFF, pos.ASK, pos.ON)
_LEVEL_WORDS = {pos.OFF: "Off", pos.ASK: "Ask me", pos.ON: "On"}
_ORDER = {level: rank for rank, level in enumerate(_LEVELS)}
_HOUR_S = 3600
_DEFAULT_HOURS = ("08:00", "23:00")
# headlines that say only that nothing happens here: what the page knows takes their place
QUIET_HEADLINES = frozenset({"Ready. Nobody has time on the console.", "Nobody has time on the console."})
KEPT_HEADLINE = "Unattended mode has the console."  # it gives way only to a chat that works
_PROOF_NOTES = {"restart_open": "Without you: only after its test.",
                "wifi": "Without you: only after its test, in a later sitting.",
                "debugger": "Without you: only after its test, in a later sitting."}

Row = dict[str, Any]


@dataclass(frozen=True)
class State:
    """Everything the page is drawn from. ``app_holds``: the app has the console (the person gives minutes; no time, no
    limit of chats). ``full``: full control is in the installed rules; ``policy`` and ``expires`` (their last day) are
    only looked at then. ``waiting``: the waiting marks. ``changed_at``: when something else wrote the switches file."""

    positions: pos.Positions
    now: float
    app_holds: bool = True
    full: bool = False
    offer_on: bool = False
    renew_due: bool = False
    expires: date | None = None
    policy: Policy | None = None
    consoles: Sequence[str] = ()
    seats: Sequence[Mapping[str, Any]] = ()
    waiting: Sequence[Mapping[str, Any]] = ()
    asks: Sequence[Mapping[str, Any]] = ()
    changed_at: float | None = None
    quick: tuple[str, float | None] | None = None  # the last time button clicked ("day" for a date) and what it wrote

    @property
    def stopped(self) -> bool:
        """True when the file stops the chats: it is damaged, or full control has none yet."""
        return self.positions.state == pos.BROKEN or (self.full and self.positions.state == pos.MISSING)


@dataclass(frozen=True)
class Click:
    """What a counted click asks for. ``positions``: the new file, None for no change. ``drop``: a question to delete.
    ``press_off``: pressing went Off. ``ended``: the chat that was ended."""

    ok: bool
    text: str
    positions: pos.Positions | None = None
    drop: str = ""
    press_off: bool = False
    ended: str = ""
    quick: tuple[str, float | None] | None = None


# ------------------------------------------------------------------------------------------------ small words
def _button(ident: str, label: str, *, yes: bool = False, picked: bool = False, off: bool = False) -> Row:
    return {"id": ident, "label": label, "yes": yes and not off, "picked": picked, "off": off}


def _row(kind: str, text: str, buttons: Sequence[Row] = ()) -> Row:
    return {"kind": kind, "text": text, "buttons": list(buttons)}


def _clock(stamp: float) -> str:
    return f"{datetime.fromtimestamp(stamp):%H:%M}"


def _day(day: date) -> str:
    return f"{day.day} {day:%B}"


def _midnight(day: date) -> float:
    """The start of ``day``, local time."""
    return datetime.combine(day, datetime.min.time()).timestamp()


def _and(words: Sequence[str]) -> str:
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


def _level(positions: pos.Positions, key: str) -> str:
    """Where Guy's click stands; a key the file does not name counts as at most Ask me."""
    click = positions.levels.get(key)
    return click if click is not None else min(pos.SWITCHES[key].start, pos.ASK, key=_ORDER.__getitem__)


# ------------------------------------------------------------------------------------------------ time
def _end(until: float | None) -> float:
    return math.inf if until is None else until


def _rules_end(state: State) -> float:
    return math.inf if state.expires is None else _midnight(state.expires + timedelta(days=1))


def _capped(state: State, until: float) -> float | None:
    """``until`` as the file keeps it: None at or past the end of the rules."""
    return None if until >= _rules_end(state) else until


def _times(state: State) -> dict[str, float | None]:
    tonight = _midnight(datetime.fromtimestamp(state.now).date() + timedelta(days=1))
    return {"1h": _capped(state, state.now + _HOUR_S), "4h": _capped(state, state.now + 4 * _HOUR_S),
            "night": _capped(state, tonight), "end": None}


def _until_words(state: State) -> str:
    until = state.positions.until
    if until is None:
        return "Until the end" if state.expires is None else f"Until the end of {_day(state.expires)}"
    if state.now >= until:
        return f"The time ended at {_clock(until)}"
    today = datetime.fromtimestamp(state.now).date()
    moment = datetime.fromtimestamp(until)
    if until == _midnight(today + timedelta(days=1)):
        return "Until tonight (24:00)"
    if moment.date() == today:
        return f"Until {moment:%H:%M} today"
    if (moment.hour, moment.minute) == (0, 0):
        return f"Until the end of {_day(moment.date() - timedelta(days=1))}"
    return f"Until {moment:%H:%M} on {_day(moment.date())}"


def _day_step(state: State, step: int) -> tuple[bool, float | None]:
    """``(possible, new until)`` of one day more or less than the last day."""
    until = state.positions.until
    last = state.expires if until is None else datetime.fromtimestamp(until - 1).date()
    if last is None:
        return False, None
    new = last + timedelta(days=step)
    today = datetime.fromtimestamp(state.now).date()
    if new < today or (step > 0 and state.expires is not None and last >= state.expires):
        return False, until
    return True, _capped(state, _midnight(new + timedelta(days=1)))


def _last_day_words(state: State) -> str:
    until = state.positions.until
    last = state.expires if until is None else datetime.fromtimestamp(until - 1).date()
    return "Last day: not set" if last is None else f"Last day: {_day(last)}"


def _minutes(hour: str) -> int:
    return int(hour[:2]) * 60 + int(hour[3:])


def _open_minutes(daily: tuple[str, str] | None) -> frozenset[int]:
    if daily is None or daily[0] == daily[1]:
        return frozenset(range(24 * 60))
    start, end = _minutes(daily[0]), _minutes(daily[1])
    return frozenset(m for m in range(24 * 60) if (start <= m < end if start < end else m >= start or m < end))


def _hour_step(daily: tuple[str, str], which: int, step: int) -> tuple[str, str] | None:
    """The daily hours with their start (``which`` 0) or end (1) moved by ``step`` hours; None when both would be the
    same time, which would mean all day."""
    minute = (_minutes(daily[which]) + step * 60) % (24 * 60)
    moved = f"{minute // 60:02d}:{minute % 60:02d}"
    new = (moved, daily[1]) if which == 0 else (daily[0], moved)
    return None if new[0] == new[1] else new


def _more_hours(state: State, daily: tuple[str, str] | None) -> bool:
    return state.stopped or not _open_minutes(daily) <= _open_minutes(state.positions.daily)


def _marked(state: State) -> str:
    """The time button that is the choice now; "" with daily hours, a date chosen by hand or a time that is over."""
    until, daily = state.positions.until, state.positions.daily
    if state.stopped or (daily and daily[0] != daily[1]) or (until is not None and state.now >= until):
        return ""
    if until is None:
        return "end"
    if state.quick is not None and state.quick[1] == until:
        return state.quick[0]
    return "night" if until == _times(state)["night"] else ""


def _time_rows(state: State) -> list[Row]:
    positions = state.positions
    current = _end(positions.until)
    rows = []
    closed = pos.time_says(positions, state.now, 0)
    if closed:
        rows.append(_row("alert", closed + " Chats cannot work now."))
    last = "Until the last day" if state.expires is None else f"Until {_day(state.expires)}"
    labels = {"1h": "1 hour", "4h": "4 hours", "night": "Until tonight", "end": last}
    marked = _marked(state)
    buttons = [_button(f"time:{name}", labels[name], picked=name == marked,
                       yes=state.stopped or _end(until) > current) for name, until in _times(state).items()]
    words = _until_words(state)
    if positions.daily and positions.daily[0] != positions.daily[1]:
        words += f", each day {positions.daily[0]} to {positions.daily[1]}"
    rows.append(_row("buttons", words, buttons))
    days = []
    for step, label in ((-1, "−"), (1, "+")):
        possible, until = _day_step(state, step)
        days.append(_button(f"day:{step}", label, off=not possible, yes=state.stopped or _end(until) > current))
    rows.append(_row("buttons", _last_day_words(state), days))
    daily = positions.daily if positions.daily and positions.daily[0] != positions.daily[1] else None
    if daily is None:
        rows.append(_row("buttons", "Daily hours: all day",
                         [_button("from:1", "Set hours", yes=_more_hours(state, _DEFAULT_HOURS)),
                          _button("hours:all", "All day", picked=not state.stopped, yes=state.stopped)]))
        return rows
    for which, (prefix, words) in enumerate((("from", "Chats may start at"), ("to", "Chats must stop at"))):
        buttons = []
        for step, label in ((-1, "−"), (1, "+")):
            new = _hour_step(daily, which, step)
            buttons.append(_button(f"{prefix}:{step}", label, off=new is None,
                                   yes=new is not None and _more_hours(state, new)))
        if which == 1:
            buttons.append(_button("hours:all", "All day", yes=_more_hours(state, None)))
        rows.append(_row("buttons", f"{words} {daily[which]}", buttons))
    return rows


# ------------------------------------------------------------------------------------------------ chats
def _chat_rank(limit: int) -> float:
    return math.inf if limit == 0 else limit


def _chat_line(state: State, seat: Mapping[str, Any], place: int, waits: str) -> Row:
    limit = state.positions.chats
    where = _and([name_of(c) for c in seat.get("consoles") or []]) if seat.get("consoles") else "the consoles"
    if seat.get("old"):
        return _row("chat", f"A chat opened before the update uses {where}.\nIt does not know the switches: "
                            "close that chat.")
    chat, name = seat["chat"], f"The chat opened at {_clock(seat.get('opened', seat['since']))}"
    if chat in state.positions.ended:
        doing = clean_text(str(seat.get("open") or ""))
        words = f"{name} is finishing: {doing}." if doing else f"{name} was ended."
        return _row("chat", words + "\nTo use it again, close that chat and open it anew.")
    end = [_button(f"end:{chat}", "End", yes=False)]
    if limit and place >= limit and not state.app_holds:
        return _row("chat", f"{name} is not let in: too many chats.", end)
    if seat.get("consoles"):
        return _row("chat", f"{name} uses {where}", end)
    return _row("chat", f"{name} waits for {name_of(waits)}" if waits else f"{name} may use the consoles", end)


def _chat_rows(state: State) -> list[Row]:
    limit = state.positions.chats
    buttons = [_button(f"chats:{n}", str(n) if n else "No limit", picked=not state.stopped and n == limit,
                       yes=state.stopped or _chat_rank(n) > _chat_rank(limit)) for n in (1, 2, 3, 0)]
    words = "Chats take turns on a console."
    if state.app_holds:
        words += " While you give minutes, only one chat can work."
    rows = [_row("buttons", "Chats at once", buttons), _row("text", words)]
    waits = {mark["chat"]: mark["console"] for mark in state.waiting}
    rows += [_chat_line(state, seat, place, waits.get(seat.get("chat"), "")) for place, seat in enumerate(state.seats)]
    seated = {seat.get("chat"): seat for seat in state.seats}
    for mark in state.waiting:
        seat = seated.get(mark["chat"])
        if seat is not None and not seat.get("consoles"):
            continue  # its own line says it waits
        when = seat.get("opened", mark["first"]) if seat else mark.get("opened", mark["first"])
        rows.append(_row("chat", f"The chat opened at {_clock(when)} waits for {name_of(mark['console'])}"))
    if not state.seats and not state.waiting:
        rows.append(_row("text", "No chat uses the consoles now."))
    return rows


# ------------------------------------------------------------------------------------------------ questions
def _keys(ask: Mapping[str, Any]) -> list[str]:
    keys = ask.get("keys")
    return [key for key in keys if key in pos.SWITCHES] if isinstance(keys, list) else []


def _ask_row(ask: Mapping[str, Any]) -> Row:
    nonce, keys = ask["nonce"], _keys(ask)
    opened = ask.get("opened")
    who = f"The chat opened at {_clock(opened)}" if isinstance(opened, int | float) else "A chat"
    lines = [f"{who} asks, for {name_of(clean_text(str(ask.get('console', ''))))}:"]
    if not ask.get("proof"):  # a proof question ("is it off?") asks for no leave: no switch is named
        lines += [pos.SWITCHES[key].label for key in keys] or ["Something this app does not know"]
    detail = str(ask.get("text", ""))
    if detail:
        lines += [clean_text(line, ASK_LINE) for line in detail[:ASK_TEXT].split("\n")]
        if len(detail) > ASK_TEXT:
            lines.append("... and more that does not fit here.")
    buttons = [_button(f"ask:{nonce}:yes", "Yes", yes=True)]
    if keys and not ask.get("once") and all(pos.SWITCHES[key].hour for key in keys):
        buttons.append(_button(f"ask:{nonce}:hour", "Yes for 1 hour", yes=True))
    buttons.append(_button(f"ask:{nonce}:no", "No"))
    return _row("ask", "\n".join(lines), buttons)


# ------------------------------------------------------------------------------------------------ switches
def _top(state: State, key: str) -> str:
    """The highest level ``key`` can have without the person, over every console."""
    levels = [pos.ceiling(state.policy, console, key, True)[0] for console in state.consoles]
    return min(levels, key=_ORDER.__getitem__, default=pos.ON)


def _switch_rows(state: State, key: str) -> list[Row]:
    level = _level(state.positions, key)
    buttons = []
    for choice in _LEVELS:
        buttons.append(_button(f"sw:{key}:{choice}", _LEVEL_WORDS[choice], off=key == "update" and choice != pos.OFF and not state.full,
                               picked=not state.stopped and choice == level,
                               yes=state.stopped or _ORDER[choice] > _ORDER[level]))
    note, more = "", []
    if key == "press":
        note = "When On, a chat can also press Save in a game."
    if key == "update":
        if not state.full:
            note = "Only with full control."
        elif state.policy is not None and state.policy.module_update != "auto":
            note = "The signed rules do not let a chat do this."
    elif state.full and state.policy is not None and level != pos.OFF:
        top = _top(state, key)
        if key in _PROOF_NOTES and top != pos.ON:
            note = _PROOF_NOTES[key]
            if key == "restart_open":
                more.append(_row("buttons", "", [_button("tests", "Show the tests")]))
        elif key == "kit" and level == pos.ON:
            note = "Without you it asks each time."
        elif top == pos.OFF:
            note = "Without you it is off: your signed rules do not allow it."
        elif top == pos.ASK and level == pos.ON and key != "kit":
            note = "Without you it asks first."
    if key == "power_off" and level == pos.ON and not note:
        note = "On is your yes beforehand: a chat may switch a console off without asking, never while an app is open. Only you can switch it on again."
    label = pos.SWITCHES[key].label
    return [_row("switch", f"{label}\n{note}" if note else label, buttons), *more]


# ------------------------------------------------------------------------------------------------ the page
def _full_row(state: State) -> Row:
    if state.positions.state == pos.BROKEN:  # the big On is the one button that writes a new settings file
        if state.full:  # already in the rules: nothing to install, only the settings to write
            return _row("big", "Full control is ON", [_button("fresh", "Turn it on", yes=True), _button("full_off", "Turn it off")])
        ident = "full_on" if state.offer_on else "fresh"
        return _row("big", "Full control is OFF", [_button(ident, "Turn it on", yes=True)])
    if state.full:
        renew = [_button("renew", "Renew", yes=True)] if state.renew_due else []
        return _row("big", "Full control is ON", [*renew, _button("full_off", "Turn it off")])
    if state.offer_on:
        return _row("big", "Full control is OFF", [_button("full_on", "Turn it on")])
    return _row("big", "Full control is OFF\nTo turn it on, check the rules and pass the tests first.")


def _file_rows(state: State) -> list[Row]:
    rows = []
    if state.positions.state == pos.BROKEN:
        first = "turns full control on and writes" if state.offer_on and not state.full else "writes"
        rows.append(_row("alert", "The settings file is damaged, so chats are stopped. End and No still work. "
                                  f"Turn it on {first} new settings: the usual ones. What you chose before is lost."))
    elif state.positions.state == pos.MISSING:
        rows.append(_row("alert", "The switches file is missing. Everything is as it was before you set switches. "
                                  "Unattended chats stay stopped until you click a switch.")
                    if state.full else _row("text", "These switches count from your first click."))
    if state.changed_at is not None:
        rows.append(_row("alert", f"Changed outside this app at {_clock(state.changed_at)}."))
    return rows


def rows(state: State) -> list[Row]:
    """The page from top to bottom: questions, full control, time, chats, then the switches by group."""
    page = [_ask_row(ask) for ask in state.asks]
    page += _file_rows(state)
    page.append(_full_row(state))
    if state.full:
        if state.policy is None:
            page.append(_row("alert", "Your signed rules do not load, so chats cannot work while you are away."))
        page += _time_rows(state)
    page += _chat_rows(state)
    group = ""
    for key, switch in pos.SWITCHES.items():
        if switch.group != group:
            group = switch.group
            page.append(_row("head", group))
        page += _switch_rows(state, key)
    if state.positions.state == pos.BROKEN:
        for row in page:
            row["buttons"] = [b if _works_damaged(b["id"]) else {**b, "off": True, "yes": False} for b in row["buttons"]]
    return page


def _works_damaged(ident: str) -> bool:
    """The buttons that work with a damaged file: the big On and Off, the tests, and the two that only take away."""
    return ident in ("fresh", "full_on", "full_off", "tests") or ident.startswith("end:") or ident.endswith(":no")


def headline(state: State) -> tuple[str, str, bool]:
    """``(words, tone, urgent)`` for the top of the window: a question first, else who works, else that nothing waits.
    ``urgent`` words stand in place of any headline but a locked one; the others only of the ``QUIET_HEADLINES``."""
    if state.asks:
        return "A chat asks you something.", "warn", True
    if state.stopped:
        return "Chats are stopped. See below.", "warn", True
    working = [seat for seat in state.seats
               if seat.get("consoles") and not seat.get("old") and seat.get("chat") not in state.positions.ended]
    if len(working) > 1:
        return f"{len(working)} chats are working.", "run", False
    if working:
        where = _and([name_of(c) for c in working[0]["consoles"]])
        return f"The chat opened at {_clock(working[0].get('opened', working[0]['since']))} uses {where}.", "run", False
    return "Nothing waits for you.", "calm", False


def takes_over(shown: str, top: tuple[str, str, bool]) -> bool:
    """True when ``top`` (of ``headline``) stands in place of the window's headline ``shown``."""
    _words, tone, urgent = top
    return urgent or shown in QUIET_HEADLINES or (shown == KEPT_HEADLINE and tone == "run")


# ------------------------------------------------------------------------------------------------ clicks
def base_positions(positions: pos.Positions) -> pos.Positions:
    """What a change starts from: the file, or the start values when it is missing or damaged. Ended chats and refusals
    stay."""
    return positions if positions.state == pos.SET else pos.Positions(ended=positions.ended, no=positions.no)


def _answer(state: State, base: pos.Positions, nonce: str, word: str) -> Click:
    ask = next(ask for ask in state.asks if ask["nonce"] == nonce)
    told = "Thank you. The chat is told." if ask.get("proof") else ""
    if word == "no":
        return Click(True, told or "No. The chat is told.", replace(base, no={**base.no, ask["call"]: state.now}), drop=nonce)
    new = replace(base, yes={**base.yes, nonce: state.now + pos.YES_S})
    if word == "yes":
        return Click(True, told or "Yes, once. The chat can make that call now.", new)
    grants = [{"chat": str(ask.get("chat", "")), "key": key, "console": str(ask.get("console", "")),
               "until": state.now + _HOUR_S} for key in _keys(ask)]
    return Click(True, "Yes, for 1 hour.", replace(new, grants=(*base.grants, *grants)))


def click(state: State, button: str) -> Click:
    """What the click on ``button`` does. A button that is not on the page as ``state`` draws it, or is greyed, does
    nothing; so do the ids of ``HAND_OVER``, which are not this page's to act on."""
    shown = any(b["id"] == button and not b["off"] for row in rows(state) for b in row["buttons"])
    if not shown or button in HAND_OVER:
        return Click(False, NOT_COUNTED)
    base = base_positions(state.positions)
    word, _, rest = button.partition(":")
    if word == "fresh":
        return Click(True, "New settings are written.", base)
    if word == "sw":
        key, level = rest.split(":")
        new = replace(base, levels={**base.levels, key: level})
        press_off = key == "press" and level == pos.OFF
        text = f"{pos.SWITCHES[key].label}: {_LEVEL_WORDS[level]}."
        return Click(True, f"{text} {WILL_FINISH}" if press_off else text, new, press_off=press_off)
    if word == "time":
        new = replace(base, until=_times(state)[rest])
        return Click(True, _until_words(replace(state, positions=new)) + ".", new, quick=(rest, new.until))
    if word == "day":
        new = replace(base, until=_day_step(state, int(rest))[1])
        return Click(True, _until_words(replace(state, positions=new)) + ".", new, quick=("day", new.until))
    if word in ("from", "to", "hours"):
        daily = state.positions.daily
        if word == "hours":
            daily = None
        elif daily is None or daily[0] == daily[1]:
            daily = _DEFAULT_HOURS
        else:
            daily = _hour_step(daily, 0 if word == "from" else 1, int(rest))
        text = "Daily hours: all day." if daily is None else f"Daily hours: {daily[0]} to {daily[1]}."
        return Click(True, text, replace(base, daily=daily))
    if word == "chats":
        limit = int(rest)
        return Click(True, f"Chats at once: {limit or 'no limit'}.", replace(base, chats=limit))
    if word == "end":
        ended = (*base.ended, rest)[-MAX_ENDED:]
        return Click(True, f"That chat is ended. {WILL_FINISH}", replace(base, ended=ended), ended=rest)
    nonce, _, answer = rest.partition(":")
    return _answer(state, base, nonce, answer)


def prune(positions: pos.Positions, now: float) -> tuple[pos.Positions, tuple[str, ...]]:
    """``positions`` without the answers and grants that are used up, and the questions (nonces) whose yes ran out: their
    files go too, else they would wait for an answer again."""
    gone = tuple(nonce for nonce, end in positions.yes.items() if end <= now)
    new = replace(positions, yes={n: end for n, end in positions.yes.items() if end > now},
                  no={call: said for call, said in positions.no.items() if now - said < pos.NO_S},
                  grants=tuple(g for g in positions.grants if g["until"] > now), ended=positions.ended[-MAX_ENDED:])
    return new, gone


def after_full_on(positions: pos.Positions, save_folders: Sequence[str]) -> pos.Positions:
    """After the big On or a Renew: the time runs to the end of the rules again, everything else is kept, and the rules'
    save folders are copied."""
    return replace(base_positions(positions), until=None, saves=tuple(save_folders))
