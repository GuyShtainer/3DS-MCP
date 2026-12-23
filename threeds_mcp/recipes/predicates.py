"""The recipe checks (PLAN 4.9): a closed set of predicates over a step tool's OK result, evaluated on the host.

Nothing here touches the console, the gate or a file other than the bytes it is handed. A false check is a
``CheckResult(ok=False, ...)``; the runner turns it into FAILED ``EXPECT_FAILED``. No regular expressions in a recipe's checks.

Log regions (PLAN 4.9, review B5): ``mark`` records a file's size ``n`` and the SHA-1 of its bytes. ``since = "mark"`` then
checks only the bytes after ``n`` and first proves the first ``n`` bytes are unchanged. Decisions where the plan is silent (also
in RN-BUILD-NOTES.md):

* ``lines`` counts the complete lines of the region as they are (a header line in the region counts);
* ``csv_count`` takes its header from the first line of the WHOLE file, and drops the region's first line as the header only
  when the region starts at byte 0;
* a mark that ended inside a line makes the region start mid-line: that partial first line is dropped and noted.
"""

from __future__ import annotations

import csv
import hashlib
import math
import io
import operator
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

OPS: Mapping[str, Callable[[Any, Any], bool]] = {
    "==": operator.eq, "!=": operator.ne, "<": operator.lt, "<=": operator.le, ">": operator.gt, ">=": operator.ge,
}  # fmt: skip
BUILD_ID_RE = re.compile(r"[0-9A-Za-z._+-]{1,64}")
REWRITTEN = "the log was rewritten since the mark"


@dataclass(frozen=True)
class CheckResult:
    """The outcome of one check: ``ok``, what was seen, what was expected, a sentence."""

    ok: bool
    observed: Any
    expected: Any
    text: str = ""
    notes: tuple[str, ...] = ()

    def as_dict(self) -> dict[str, Any]:
        return {"ok": self.ok, "observed": self.observed, "expected": self.expected, "text": self.text, "notes": list(self.notes)}


@dataclass(frozen=True)
class Mark:
    """A ``mark`` step's baseline of one log: its size and the SHA-1 of its bytes (size 0 for a missing file)."""

    path: str
    size: int
    sha1: str
    saved: str = ""  # the copy in the run folder, if any


def sha1_hex(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()  # noqa: S324 - an identity checksum, not security


def _is_nan(*values: Any) -> bool:
    return any(isinstance(value, float) and math.isnan(value) for value in values)


def _nan_note(*values: Any) -> str:
    return " (not a number)" if _is_nan(*values) else ""


def compare(op: str, observed: Any, expected: Any) -> bool:
    """``observed <op> expected``; a type mismatch that Python cannot order is False, never an exception."""
    fn = OPS.get(op)
    if fn is None:
        raise ValueError(f"unknown comparison {op!r}")
    if _is_nan(observed, expected):
        return False  # NaN is not equal to itself, so "!=" would pass a broken value
    try:
        return bool(fn(observed, expected))
    except TypeError:
        return False


# ---- memory --------------------------------------------------------------------------------------
def peek_value(data: Mapping[str, Any], symbol: str) -> Any:
    """The decoded value of ``symbol`` in an ``n3ds_peek`` OK result (``values[symbol]["value"]``); ``KeyError`` when absent."""
    entry = data["values"][symbol]
    return entry["value"] if isinstance(entry, Mapping) else entry


def check_memory(check: Mapping[str, Any], first: Any, second: Any = None) -> CheckResult:
    """``expect_memory``'s check: ``{op, value}`` on one peek, or ``{op: "advances", gap_ms}`` on two."""
    op = str(check.get("op", ""))
    if op == "advances":
        ok_ = isinstance(first, (int, float)) and isinstance(second, (int, float)) and second > first
        return CheckResult(ok_, [first, second], "second > first", "" if ok_ else f"did not advance ({first!r} then {second!r})")
    expected = check.get("value")
    if isinstance(first, str) != isinstance(expected, str) and op not in ("==", "!="):
        return CheckResult(False, first, f"{op} {expected!r}", f"cannot order {type(first).__name__} against {type(expected).__name__}")
    ok_ = compare(op, first, expected)
    return CheckResult(ok_, first, f"{op} {expected!r}", "" if ok_ else f"observed {first!r}, expected {op} {expected!r}{_nan_note(first, expected)}")


def check_samples(check: Mapping[str, Any], samples: Any) -> CheckResult:
    """``hold``'s check ``{symbol, op, value?}`` on the tool's sample records. Only a record with ``during`` true and no
    error counts. ``changed``/``same`` compare the first and the last of those; a numeric operator uses the last."""
    symbol, op = str(check.get("symbol", "")), str(check.get("op", ""))
    seen: list[Any] = []
    for record in samples or ():
        if record.get("during") is True and not record.get("error") and symbol in (record.get("values") or {}):
            seen.append(peek_value(record, symbol))
    pair = op in ("changed", "same")
    expected = f"{symbol} {op}" if pair else f"{symbol} {op} {check.get('value')!r}"
    if len(seen) < (2 if pair else 1):
        return CheckResult(False, seen, expected, f"no sample inside the hold ({len(seen)} of {2 if pair else 1} needed hold {symbol})")
    if pair:
        observed: Any = [seen[0], seen[-1]]
        ok_ = not _is_nan(*observed) and (seen[0] == seen[-1]) is (op == "same")
    else:
        value, observed = check.get("value"), seen[-1]
        ok_ = isinstance(observed, str) is isinstance(value, str) and compare(op, observed, value)
    return CheckResult(ok_, observed, expected, "" if ok_ else f"observed {observed!r}, expected {expected}{_nan_note(*(seen[0], seen[-1]) if pair else (observed, check.get('value')))}")


def check_probe(check: Mapping[str, Any], data: Mapping[str, Any]) -> CheckResult:
    """``expect_probe``'s check: ``{field, op, value}`` with a dotted field of the probe tool's result data."""
    path = str(check.get("field", ""))
    node: Any = data
    for part in path.split("."):
        if isinstance(node, Mapping) and part in node:
            node = node[part]
        else:
            return CheckResult(False, None, path, f"field {path!r} is not in the probe result")
    op, expected = str(check.get("op", "")), check.get("value")
    ok_ = compare(op, node, expected)
    return CheckResult(ok_, node, f"{op} {expected!r}", "" if ok_ else f"{path} = {node!r}, expected {op} {expected!r}{_nan_note(node, expected)}")


# ---- build ids -----------------------------------------------------------------------------------
def build_id_from_peek(entry: Mapping[str, Any] | str) -> tuple[str | None, str]:
    """``(id, "")`` or ``(None, why)`` from one ``values[...]`` entry of ``n3ds_peek`` (PLAN 4.3 "Decoding", review M7).

    ``char[n]`` arrives decoded (text up to the first NUL); ``bytes`` arrives as hex and is decoded here up to the first NUL.
    The id must match ``[0-9A-Za-z._+-]{1,64}``."""
    value: Any = entry["value"] if isinstance(entry, Mapping) else entry
    kind = entry.get("type", "") if isinstance(entry, Mapping) else ""
    if kind == "bytes" or (isinstance(value, str) and kind and not str(kind).startswith("char[")):
        try:
            value = bytes.fromhex(str(value)).split(b"\0", 1)[0].decode("ascii")
        except (ValueError, UnicodeDecodeError):
            return None, "unreadable build id"
    if not isinstance(value, str) or not BUILD_ID_RE.fullmatch(value):
        return None, "unreadable build id"
    return value, ""


# ---- log regions ---------------------------------------------------------------------------------
@dataclass(frozen=True)
class Region:
    """The part of a log a check reads."""

    text: str = ""  # complete lines only, joined as read (decoded UTF-8 with replacement)
    header: str | None = None  # the whole file's first line, when it is complete
    offset: int = 0
    error: str = ""  # non-empty: the region cannot be trusted (the check is FAILED with this)
    notes: list[str] = field(default_factory=list)

    @property
    def lines(self) -> list[str]:
        return self.text.split("\n")[:-1] if self.text else []


def log_region(data: bytes, since: str, mark: Mark | None) -> Region:
    """The region of ``data`` after ``mark`` (``since="mark"``) or the whole file (``since="file"``)."""
    notes: list[str] = []
    offset = 0
    if since == "mark":
        if mark is None:
            return Region(error="no mark of this log in the run")
        offset = mark.size
        if len(data) < offset or sha1_hex(data[:offset]) != mark.sha1:
            return Region(error=REWRITTEN, offset=offset)
    elif since != "file":
        return Region(error=f"unknown since {since!r}")
    head_end = data.find(b"\n")
    header = data[:head_end].decode("utf-8", "replace").rstrip("\r") if head_end >= 0 else None
    tail = data[offset:]
    if offset > 0 and data[offset - 1 : offset] != b"\n":
        cut = tail.find(b"\n")
        notes.append("the mark ended inside a line; its remainder is left out")
        tail = b"" if cut < 0 else tail[cut + 1 :]
    last = tail.rfind(b"\n")
    if len(tail) > last + 1:
        notes.append("the last line has no newline; it is left out")
    complete = tail[: last + 1] if last >= 0 else b""
    return Region(complete.decode("utf-8", "replace"), header, offset, "", notes)


def check_log(check: Mapping[str, Any], region: Region) -> CheckResult:
    """Evaluate ``contains`` / ``absent`` / ``lines`` / ``csv_count`` / ``number`` on ``region``. Exactly one key is given (the planner checked)."""
    notes = tuple(region.notes)
    if region.error:
        return CheckResult(False, None, None, region.error, notes)
    lines = region.lines
    if "contains" in check:
        needle = str(check["contains"])
        hit = any(needle in line for line in lines)
        return CheckResult(hit, hit, True, "" if hit else f"no line contains {needle!r}", notes)
    if "absent" in check:
        needle = str(check["absent"])
        bad = [line for line in lines if needle in line]
        return CheckResult(not bad, len(bad), 0, "" if not bad else f"{len(bad)} line(s) contain {needle!r}", notes)
    if "lines" in check:
        spec = check["lines"]
        n, op, value = len(lines), str(spec.get("op", "")), spec.get("value")
        ok_ = compare(op, n, value)
        return CheckResult(ok_, n, f"{op} {value!r}", "" if ok_ else f"{n} complete line(s), expected {op} {value!r}", notes)
    if "csv_count" in check:
        return _csv_count(check["csv_count"], region, notes)
    if "number" in check:
        return _number(check["number"], lines, notes)
    return CheckResult(False, None, None, "the check names no known key", notes)


def _csv_count(spec: Mapping[str, Any], region: Region, notes: tuple[str, ...]) -> CheckResult:
    op, value = str(spec.get("op", "")), spec.get("value")
    where: Mapping[str, Any] = spec.get("where") or {}
    if region.header is None:
        return CheckResult(False, None, f"{op} {value!r}", "the file has no complete header line", notes)
    header = next(csv.reader([region.header]), [])
    missing = [col for col in where if col not in header]
    if missing:
        return CheckResult(False, None, f"{op} {value!r}", f"column(s) {missing} are not in the header {header}", notes)
    rows = region.lines[1:] if region.offset == 0 else region.lines  # the header line is not a row
    count = 0
    for row in csv.reader(io.StringIO("\n".join(rows))):
        if len(row) != len(header):
            continue  # a short or long row cannot be matched to the header
        cells = dict(zip(header, row, strict=True))
        if all(cells[col] == str(want) for col, want in where.items()):
            count += 1
    ok_ = compare(op, count, value)
    return CheckResult(ok_, count, f"{op} {value!r}", "" if ok_ else f"{count} matching row(s), expected {op} {value!r}", notes)


NUMBER_RE = re.compile(r"-?[0-9]+(\.[0-9]+)?")
NUMBER_MAX_CHARS = 40  # a longer figure is not a reading of an app
_MORE_RE = re.compile(r"[A-Za-z0-9_-]|[.,][0-9]")  # what right behind the figure would make it another number or a word


def _plain_number(line: str, start: int) -> re.Match[str] | None:
    """The figure at ``start`` when it is a plain number: not longer than ``NUMBER_MAX_CHARS`` and not followed by a letter, digit, ``_``,
    ``-`` (``0x2``, ``1e5``, ``29abc``, ``5-30``) or a ``.`` or ``,`` with a digit behind it (``1.2.3``, ``30,5``). ``None`` otherwise."""
    match = NUMBER_RE.match(line, start)
    if match is None or len(match.group()) > NUMBER_MAX_CHARS or _MORE_RE.match(line, match.end()):
        return None
    return match


def _number(spec: Mapping[str, Any], lines: list[str], notes: tuple[str, ...]) -> CheckResult:
    """The figure right after ``after`` in each line that holds it, minus the first ``skip_first`` and last ``skip_last`` of those lines.
    Fewer than ``min_lines`` left is false."""
    after, op, value = str(spec.get("after", "")), str(spec.get("op", "")), spec.get("value")
    which, first, last = str(spec.get("which", "all")), int(spec.get("skip_first", 0)), int(spec.get("skip_last", 0))
    expected = f"{which} {op} {value!r}"
    held = [line for line in lines if after and after in line]
    if not held:
        return CheckResult(False, None, expected, f"no line contains {after!r}", notes)
    kept = held[first : len(held) - last] if last else held[first:]
    if not kept:
        return CheckResult(False, None, expected, f"nothing left of {len(held)} line(s) after skipping {first} and {last}", notes)
    least = int(spec.get("min_lines", 1))
    if len(kept) < least:
        return CheckResult(False, len(kept), expected, f"{len(kept)} line(s) left, {least} needed", notes)
    numbers: list[float] = []
    for line in kept:
        at = line.index(after) + len(after)
        match = _plain_number(line, at)
        if match is None:
            what = "is not a plain number" if NUMBER_RE.match(line, at) else "has no number"
            return CheckResult(False, None, expected, f"a line {what} after {after!r} (a unit needs a space before it): {line[:80]!r}", notes)
        text = match.group()
        numbers.append(float(text) if "." in text else int(text))
    if which == "last":
        deciding = numbers[-1]
        ok_ = compare(op, deciding, value)
    elif which == "any":
        hits = [n for n in numbers if compare(op, n, value)]
        ok_ = bool(hits)
        deciding = hits[0] if hits else numbers[0]
    else:
        bad = [n for n in numbers if not compare(op, n, value)]
        ok_ = not bad
        deciding = bad[0] if bad else numbers[0]
    text = "" if ok_ else f"{which}: {deciding!r} is not {op} {value!r} (of {len(numbers)} value(s))"
    return CheckResult(ok_, deciding, expected, text, notes)
