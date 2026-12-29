"""Once a day the keeper says what it did (UNATTENDED-PLAN 4.3): counts per console, read from the evidence on disk.

``note_park`` leaves the one record of a park that lasts: ``parked.json`` is removed when the park ends. ``digest-sent.json``
holds the last day that was said and the second its span ended; the keeper decides when (``Keeper.look_at_digest``). ``collect`` only reads
and changes nothing. A source that cannot be read gives ``None`` (not known), never 0; a missing file is 0. The text names only
whether full control is on and until when, console ids, counts, code words (the common ones in plain words), proof row
names and the days the policy has left: never an app, a title id, a path, an
address or a latch's words.
"""

from __future__ import annotations

import json
import math
import os
import stat
import tempfile
import time
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import closing
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

from threeds_mcp.rosalina.ledger import LedgerError, LedgerStore
from threeds_mcp.run.transcript import MAX_LINE_BYTES, NORUN_FILE, NORUN_MAX_BYTES, TRANSCRIPT
from threeds_mcp.server.latchlog import HistoryUnreadable, read_history
from threeds_mcp.server.results import Reason, ResultClass
from threeds_mcp.unattended import policy as pol
from threeds_mcp.unattended.park import HAND_STEPS, read_park

PARK_LOG = "park-log.jsonl"
INSTALL_LOG = "unattended-installs.log"  # the name server/wiring.py gives it
SENT_FILE = "digest-sent.json"
MAX_TEXT = 600
CUT_MARK = " ..."  # ends a text that was cut
MAX_CODES = 3
OTHERS = "others"  # an empty or unknown code, and every code after the first ``MAX_CODES``
# The common code words as a person says them; a code that is not here is said as it is.
REFUSAL_WORDS = {
    "needs_human": "needed you", "parked": "console parked", "busy": "console busy", "latch_set": "waiting for your unlock",
    "policy_refused": "not allowed by the rules", "switched_off": "switched off by you", "asked": "waiting for your yes",
    "time_over": "time was over", "app_not_listed": "app not in the rules",
}
PARK_WORDS = {
    "app_open": "an app was open", "console_silent": "no answer from the console", "debugger_stopped": "debugger stopped",
    "boot_paused": "link not started after a restart", "recover_failed": "recovery check failed",
    "recover_cap": "paused until midnight", "latched_wait": "a result is unclear",
    "module_update_open": "a module update is not settled", "park_file_unreadable": "park file unreadable",
}
_REASON_CODES = frozenset(reason.value for reason in Reason)
_STAMP = "%Y-%m-%dT%H:%M:%SZ"
# The side log drops its older half when it is full: a file of this size may have been cut (``run.transcript``).
_CUT_LOG_BYTES = NORUN_MAX_BYTES // 2 - MAX_LINE_BYTES
_PAUSE_LINES, _PAUSE_S = 50, 0.001  # the guard's 60 Hz tick shares this process: let it run while a big file is read


class Stopped(Exception):
    """The reader was told to stop between two files: there are no counts."""


@dataclass(frozen=True)
class Counts:
    """What one console did in a span; ``None`` where the source could not be read. ``parks`` and ``refusals`` are
    ``{code word: number}``. ``parked`` is the code word of the park that stands now, "" without one."""

    recoveries: int | None
    parks: Mapping[str, int] | None
    answers: int | None
    refusals: Mapping[str, int] | None
    parked: str = ""


def note_park(folder: Path, reason: str, since: float) -> None:
    """Append ``{"t": since, "reason": reason}`` to the console's park log, 0600 and durable. Raises ``OSError``.

    The same park may be noted twice (a keeper restart); the reader counts each ``(t, reason)`` once. A torn last line stays
    as it is: the new line starts on its own.
    """
    line = json.dumps({"t": since, "reason": reason}).encode("utf-8") + b"\n"
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(folder / PARK_LOG, os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise OSError(f"{PARK_LOG} is not a regular file")
        if info.st_size and os.pread(fd, 1, info.st_size - 1) != b"\n":
            line = b"\n" + line
        if os.write(fd, line) != len(line):
            raise OSError(f"{PARK_LOG}: short write")
        os.fsync(fd)
    finally:
        os.close(fd)


def _lines(path: Path) -> Iterator[dict]:
    """The objects of a JSON-lines file, one by one; a line that is not a JSON object is skipped, a missing file is empty.
    Raises ``OSError`` when the file cannot be read; a link is not followed."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError("not a regular file")
        for raw in handle:
            try:
                entry = json.loads(raw.decode("utf-8"))
            except (ValueError, RecursionError):  # UnicodeDecodeError is a ValueError
                continue
            if isinstance(entry, dict):
                yield entry


def read_sent(folder: Path) -> tuple[date, float] | None:
    """``(day, until)`` of the last digest, or None when the file is missing, cannot be read or is damaged."""
    try:
        with closing(_lines(folder / SENT_FILE)) as lines:
            entry = next(lines, {})
        day, until = date.fromisoformat(entry["day"]), entry["until"]
    except (OSError, KeyError, TypeError, ValueError):
        return None
    return (day, until) if isinstance(until, int | float) and math.isfinite(until) else None


def write_sent(folder: Path, day: date, until: float) -> None:
    """Replace the mark whole (a 0600 temp file, fsync, rename). Raises ``OSError``."""
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f"{SENT_FILE}.", suffix=".part", dir=folder)
    temp = Path(name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"day": day.isoformat(), "until": until}) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, folder / SENT_FILE)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise


def _within(value: object, since: float, until: float) -> bool:
    return isinstance(value, int | float) and since <= value < until


def _stamped(value: object) -> float | None:
    """Epoch seconds of a ``YYYY-MM-DDTHH:MM:SSZ`` text, or None."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, _STAMP).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


def _code(value: object, known: Mapping[str, object] | frozenset[str]) -> str:
    """``value`` when it is one of the ``known`` code words, else ``OTHERS``: no other text of a file is ever passed on."""
    return value if isinstance(value, str) and value in known else OTHERS


def _recoveries(folder: Path, since: float, until: float) -> int | None:
    try:
        events = read_history(folder)
    except HistoryUnreadable:
        return None
    return sum(1 for e in events if e.get("event") == "clear" and e.get("by") == "maint_recover" and _within(e.get("t"), since, until))


def _parks(folder: Path, since: float, until: float) -> Mapping[str, int] | None:
    try:
        seen = {(e["t"], _code(e.get("reason"), HAND_STEPS)) for e in _lines(folder / PARK_LOG) if _within(e.get("t"), since, until)}
    except OSError:
        return None
    return Counter(reason for _, reason in seen)


def _answers(folder: Path, since: float, until: float) -> int | None:
    try:
        return sum(1 for e in _lines(folder / INSTALL_LOG) if _within(_stamped(e.get("time")), since, until))
    except OSError:
        return None


def _transcripts(folder: Path) -> list[Path]:
    """Every transcript of the console's runs, and the side log. A run folder that is a link is left out. Raises ``OSError``."""
    runs = folder / "runs"
    try:
        if not stat.S_ISDIR(os.lstat(runs).st_mode):
            raise OSError("runs is not a folder")
    except FileNotFoundError:
        return []
    with os.scandir(runs) as entries:
        return [Path(e.path) if e.name == NORUN_FILE else Path(e.path) / TRANSCRIPT
                for e in entries if e.name == NORUN_FILE or e.is_dir(follow_symlinks=False)]


def _cut_in_span(path: Path, first: float | None, since: float) -> bool:
    """True when ``path`` is the side log, its first line is already inside the span and it is big enough to have been cut:
    lines of the span may be gone. A young file that was never cut can be taken for one, which is the safe side."""
    return path.name == NORUN_FILE and first is not None and first >= since and os.lstat(path).st_size >= _CUT_LOG_BYTES


def _refusals(folder: Path, since: float, until: float, stopped: Callable[[], bool]) -> Mapping[str, int] | None:
    """REFUSED lines by reason code, of the files changed since ``since``; None also when the side log lost lines of the span."""
    found: Counter[str] = Counter()
    try:
        for path in _transcripts(folder):
            if stopped():
                raise Stopped
            try:
                changed = os.lstat(path).st_mtime
            except FileNotFoundError:
                continue
            if changed < since:
                continue
            for number, entry in enumerate(_lines(path)):
                stamp = _stamped(entry.get("_t"))
                if number == 0 and _cut_in_span(path, stamp, since):
                    return None
                if number % _PAUSE_LINES == _PAUSE_LINES - 1:
                    time.sleep(_PAUSE_S)
                if entry.get("class") == ResultClass.REFUSED.value and _within(stamp, since, until):
                    found[_code(entry.get("reason"), _REASON_CODES)] += 1
    except OSError:
        return None
    return found


def _parked(folder: Path) -> str:
    """The code word of the park that stands for the console of ``folder``, "" without one."""
    record = read_park(folder)
    return "" if record is None else _code(record.reason, HAND_STEPS)


def collect(folder: Path, since: float, until: float, stopped: Callable[[], bool] = lambda: False) -> Counts:
    """What the console of state folder ``folder`` did with ``since <= t < until`` (epoch seconds), and whether it is parked
    now. Reads only.

    ``stopped`` is asked between two files; when it says yes, ``Stopped`` is raised.
    """
    return Counts(_recoveries(folder, since, until), _parks(folder, since, until), _answers(folder, since, until),
                  _refusals(folder, since, until, stopped), _parked(folder))


def running_build(folder: Path) -> int | None:
    """The module build this Mac last saw on the console of ``folder`` (its update ledger), or None."""
    try:
        row = LedgerStore(folder).read().running
    except (LedgerError, OSError, ValueError):
        return None
    return None if row is None else row.build


def _number(count: int | None, one: str, many: str) -> str:
    return f"{many} not known" if count is None else f"{count} {one if count == 1 else many}"


def _coded(found: Mapping[str, int] | None, one: str, many: str, words: Mapping[str, str]) -> str:
    """``14 refusals (needed you 9, console parked 5)``: the most frequent codes first, then ``others``."""
    if not found:
        return _number(None if found is None else 0, one, many)
    total = sum(found.values())
    named = sorted((code for code in found if code != OTHERS), key=lambda code: (-found[code], code))[:MAX_CODES]
    parts = [(code, found[code]) for code in named]
    rest = total - sum(number for _, number in parts)
    if rest:
        parts.append((OTHERS, rest))
    said = [(words.get(code, code), number) for code, number in parts]
    codes = said[0][0] if total == 1 else ", ".join(f"{code} {number}" for code, number in said)
    return f"{_number(total, one, many)} ({codes})"


def _console(counts: Counts) -> str:
    """One console's part. A park that stands comes first: it may have begun before the span."""
    if not counts.parked:
        return _counted(counts)
    return f"parked now ({PARK_WORDS.get(counts.parked, counts.parked)}), {_counted(counts)}"


def _counted(counts: Counts) -> str:
    if (counts.recoveries, counts.answers, counts.parks, counts.refusals) == (0, 0, {}, {}):
        return "nothing"
    return ", ".join((_number(counts.recoveries, "recovery", "recoveries"), _coded(counts.parks, "park", "parks", PARK_WORDS),
                      _number(counts.answers, "question answered by the rules", "questions answered by the rules"),
                      _coded(counts.refusals, "refusal", "refusals", REFUSAL_WORDS)))


def _full_control(policy: pol.Policy, ends: float | None, now: float) -> str:
    """Whether full control is on and until when; ``ends`` is the end time set on the switches page, if any."""
    if not policy.full_control:
        return "full control is off"
    if ends is not None:
        if ends <= now:
            return "full control is off: the end time you set has passed"
        moment = datetime.fromtimestamp(ends)
        if moment.date() <= policy.expires:
            return f"full control is on until {moment.day} {moment:%B %H:%M}"
    return f"full control is on until the end of {policy.expires.day} {policy.expires:%B}"


def text(day: date, per_console: Mapping[str, Counts], policy: pol.Policy, builds: Mapping[str, int | None], *,
         ends: float | None = None, now: float = 0.0) -> str:  # fmt: skip
    """The message of ``day``: whether full control is on (at ``now``, with the set end time ``ends``), a part per console, then the policy's end when it is near and the proof rows that passed
    on another build than ``builds`` names (an unknown build says nothing). At most ``MAX_TEXT`` characters; a longer text is
    cut between two words and ends with ``CUT_MARK``."""
    parts = [_full_control(policy, ends, now), *(f"{ident}: {_console(counts)}" for ident, counts in per_console.items())]
    if pol.warns(policy, day):
        days = pol.days_left(policy, day)
        parts.append("policy ends today" if days == 0 else f"policy ends in {_number(days, 'day', 'days')}")
    for ident in per_console:
        build = builds.get(ident)
        if build is None or ident not in policy.proofs.consoles:
            continue
        other = pol.proofs_on_other_build(policy, build)
        if other:
            parts.append(f"on {ident}, tests passed on another module build (repeat them): {', '.join(other)}")
    message = f"3ds-mcp daily: {'; '.join(parts)}"
    if len(message) <= MAX_TEXT:
        return message
    # One character more than fits: a space there means the last word is whole.
    return message[: MAX_TEXT - len(CUT_MARK) + 1].rsplit(" ", 1)[0].rstrip(",;") + CUT_MARK


__all__ = ["INSTALL_LOG", "PARK_LOG", "SENT_FILE", "Counts", "Stopped", "collect", "note_park", "read_sent", "running_build",
           "text", "write_sent"]
