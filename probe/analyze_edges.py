"""Align a seeded press sequence to the test app's edges.csv and bound the error rates.

``edges.csv`` rows are ``ms,frame,input,edge`` (edge is ``down`` or ``up``).  ``frames.csv`` is the
test app's per-second histogram: ``ms,frames,lt15ms,lt17_5ms,lt20ms,lt25ms,lt33_5ms,lt50ms,ge50ms,
max_us,ring_dropped,hist_dropped,io_errors,scan_truncated,resumes,event``.  A second is an app-side
drop when ``ge50ms > 0`` or ``max_us`` exceeds ``FRAME_DROP_US``; a row whose ``event`` is
``resume`` (a HOME suspend over 1 s) is never booked as a drop.  ``edges.csv`` ``ms`` is the full
64-bit osGetTime.
"""
from __future__ import annotations

import csv
import io
import math
import random
from dataclasses import dataclass, field

FRAME_DROP_US = 33_500
DEFAULT_INPUTS = ("A", "B", "X", "Y", "L", "R", "UP", "DOWN", "LEFT", "RIGHT")


@dataclass(frozen=True)
class Press:
    """One planned press: which input, how long it is held, the neutral gap after it."""

    input: str
    hold_ms: int
    gap_ms: int


def gen_sequence(seed: int, count: int, hold_ms: int, gap_ms: int,
                 inputs: tuple[str, ...] = DEFAULT_INPUTS) -> list[Press]:
    """A reproducible press sequence; consecutive presses of one input are allowed."""
    rng = random.Random(seed)
    return [Press(rng.choice(inputs), hold_ms, gap_ms) for _ in range(count)]


def chunk_sequence(presses: list[Press], max_ms: int = 10_000) -> list[list[Press]]:
    """Split a sequence into scripts whose total time stays <= ``max_ms``."""
    chunks: list[list[Press]] = []
    current: list[Press] = []
    total = 0
    for press in presses:
        cost = press.hold_ms + press.gap_ms
        if current and total + cost > max_ms:
            chunks.append(current)
            current, total = [], 0
        current.append(press)
        total += cost
    if current:
        chunks.append(current)
    return chunks


def parse_edges_csv(text: str) -> list[tuple[int, int, str, str]]:
    """Rows of (ms, frame, input, edge); a header line and blank lines are skipped."""
    rows = []
    for record in csv.reader(io.StringIO(text)):
        if len(record) < 4 or not record[0].strip().lstrip("-").isdigit():
            continue
        rows.append((int(record[0]), int(record[1]), record[2].strip(), record[3].strip()))
    return rows


def down_inputs(rows: list[tuple[int, int, str, str]]) -> list[str]:
    """The observed sequence: the input of every ``down`` edge, in file order."""
    return [row[2] for row in rows if row[3] == "down"]


@dataclass
class Event:
    """One discrepancy: kind is loss, duplicate, reorder or substitution."""

    kind: str
    expected_index: int | None
    observed_index: int | None
    detail: str = ""


@dataclass
class Alignment:
    """Result of aligning expected presses to observed down edges."""

    expected: int
    observed: int
    events: list[Event] = field(default_factory=list)

    def count(self, kind: str) -> int:
        return sum(1 for e in self.events if e.kind == kind)


def align(expected: list[str], observed: list[str]) -> Alignment:
    """Optimal-string-alignment (Damerau-Levenshtein) with a backtrace that names each error.

    A missing expected press is a ``loss``; an observed press that repeats the previous observed
    input is a ``duplicate``, any other extra is a ``spurious``; two swapped neighbours are a
    ``reorder``; a wrong input in place of the expected one is a ``substitution``.
    """
    n, m = len(expected), len(observed)
    dist = [[0] * (m + 1) for _ in range(n + 1)]
    for i in range(n + 1):
        dist[i][0] = i
    for j in range(m + 1):
        dist[0][j] = j
    for i in range(1, n + 1):
        for j in range(1, m + 1):
            cost = 0 if expected[i - 1] == observed[j - 1] else 1
            best = min(dist[i - 1][j] + 1, dist[i][j - 1] + 1, dist[i - 1][j - 1] + cost)
            if (i > 1 and j > 1 and expected[i - 1] == observed[j - 2]
                    and expected[i - 2] == observed[j - 1] and expected[i - 1] != expected[i - 2]):
                best = min(best, dist[i - 2][j - 2] + 1)
            dist[i][j] = best
    result = Alignment(n, m)
    i, j = n, m
    while i > 0 or j > 0:
        if i > 0 and j > 0 and expected[i - 1] == observed[j - 1] and dist[i][j] == dist[i - 1][j - 1]:
            i, j = i - 1, j - 1
        elif (i > 1 and j > 1 and expected[i - 1] == observed[j - 2] and expected[i - 2] == observed[j - 1]
              and expected[i - 1] != expected[i - 2] and dist[i][j] == dist[i - 2][j - 2] + 1):
            result.events.append(Event("reorder", i - 2, j - 2, f"{expected[i - 2]}{expected[i - 1]}"))
            i, j = i - 2, j - 2
        elif i > 0 and j > 0 and dist[i][j] == dist[i - 1][j - 1] + 1:
            result.events.append(Event("substitution", i - 1, j - 1,
                                       f"{expected[i - 1]}->{observed[j - 1]}"))
            i, j = i - 1, j - 1
        elif j > 0 and dist[i][j] == dist[i][j - 1] + 1:
            repeats = (j > 1 and observed[j - 1] == observed[j - 2]) or (j < m and observed[j - 1] == observed[j])
            kind = "duplicate" if repeats else "spurious"
            result.events.append(Event(kind, i - 1 if i else None, j - 1, observed[j - 1]))
            j -= 1
        else:
            result.events.append(Event("loss", i - 1, j - 1 if j else None, expected[i - 1]))
            i -= 1
    result.events.reverse()
    return result


def drop_seconds(frames_csv: str) -> list[int]:
    """Start times (ms) of seconds in which the app itself dropped frames."""
    reader = csv.DictReader(io.StringIO(frames_csv))
    drops = []
    for row in reader:
        try:
            start = int(row.get("ms", "-1"))
            if (row.get("event") or "").strip() == "resume":
                continue
            bad = int(row.get("ge50ms", "0") or 0) > 0 or int(row.get("max_us", "0") or 0) > FRAME_DROP_US
        except ValueError:
            continue
        if bad:
            drops.append(start)
    return drops


def mark_app_drops(events_ms: list[int], drop_starts: list[int]) -> list[bool]:
    """For each event time, True if it falls inside an app-side drop second."""
    return [any(start <= t < start + 1000 for start in drop_starts) for t in events_ms]


def rule_of_three(trials: int) -> float:
    """95 % upper bound on a rate after ``trials`` trials with ZERO events: 3 / n."""
    if trials <= 0:
        raise ValueError("trials must be positive")
    return min(1.0, 3.0 / trials)


def _binomial_cdf(k: int, n: int, p: float) -> float:
    if p <= 0.0:
        return 1.0
    if p >= 1.0:
        return 1.0 if k >= n else 0.0
    total = 0.0
    for i in range(k + 1):
        log_term = (math.lgamma(n + 1) - math.lgamma(i + 1) - math.lgamma(n - i + 1)
                    + i * math.log(p) + (n - i) * math.log1p(-p))
        total += math.exp(log_term)
    return min(1.0, total)


def clopper_pearson_upper(events: int, trials: int, confidence: float = 0.95) -> float:
    """One-sided Clopper-Pearson upper bound: the p with P(X <= events | p) = 1 - confidence."""
    if trials <= 0 or not 0 <= events <= trials:
        raise ValueError("need 0 <= events <= trials and trials > 0")
    if events == trials:
        return 1.0
    low, high = events / trials, 1.0
    for _ in range(100):
        mid = (low + high) / 2
        if _binomial_cdf(events, trials, mid) > 1.0 - confidence:
            low = mid
        else:
            high = mid
    return (low + high) / 2


def upper_bound(events: int, trials: int) -> tuple[float, str]:
    """The rule of three for zero events, otherwise Clopper-Pearson; returns (bound, method)."""
    if events == 0:
        return rule_of_three(trials), "rule-of-three"
    return clopper_pearson_upper(events, trials), "clopper-pearson-95"


def summarize(expected: list[str], rows: list[tuple[int, int, str, str]],
              segments: list[tuple[str, int]] | None = None) -> dict:
    """Align and report loss, duplicate, reorder rates with bounds; ``segments`` is a list of
    (label, press count) in sequence order, to attribute events per timing pair."""
    observed = down_inputs(rows)
    alignment = align(expected, observed)
    trials = len(expected)
    report: dict = {"presses": trials, "observed_downs": len(observed)}
    for kind in ("loss", "duplicate", "reorder", "substitution", "spurious"):
        count = alignment.count(kind)
        bound, method = upper_bound(count, trials)
        report[kind] = {"count": count, "rate": count / trials if trials else 0.0,
                        "upper95": bound, "method": method}
    if segments:
        edges = []
        start = 0
        for label, size in segments:
            edges.append((label, start, start + size))
            start += size
        per = {label: {"presses": hi - lo, "events": 0} for label, lo, hi in edges}
        for event in alignment.events:
            index = event.expected_index if event.expected_index is not None else 0
            for label, lo, hi in edges:
                if lo <= max(index, 0) < hi:
                    per[label]["events"] += 1
                    break
        report["per_segment"] = per
    report["events"] = [vars(e) for e in alignment.events]
    return report
