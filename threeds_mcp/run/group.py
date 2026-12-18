"""The pure parts of ``n3ds_group`` (MULTI-CONSOLE 3.1, R2-B2, R2-N5, R2-N6; MC-3): the clock fit, the times, keep awake's length, the
run-file writer, the script helpers, the evidence reader with its caps, and the group verdict. No I/O, no clock reads, no console: every
function gets what it needs and returns what it makes, so each has its own test (``tests/test_mc3_group_pure.py``).

``threeds_mcp/run/grouptool.py`` calls these; this module imports nothing from the server.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from threeds_mcp.link.frames import KEEP_AWAKE_MAX_MIN, TICKS_PER_SECOND

# ---- the constants of the plan (3.1) --------------------------------------------------------------------------------------------------
P_DEFAULT_S, P_MIN_S, P_MAX_S = 15, 5, 30  # one member's put, launch, detach and keep awake
B_DEFAULT_S, B_MIN_S, B_MAX_S = 5, 2, 15  # the send bound of one member's NET_RELEASE
G_DEFAULT_S, G_MIN_S, G_MAX_S = 60, 20, 120  # the AI's turn between prepare and release
MINUTES_MIN, MINUTES_MAX = 1, 25
FIT_SAMPLES = 5  # STATUS calls per member for the fit
FIT_BUDGET_S = 10  # one member's fit, inside the prepare budget
STATUS_BUDGET_S = 5  # one member's STATUS before its release
SLACK_S = 30  # added to every action's budget
START_LEAD_S = 20  # T0 comes this long after the last put
END_MARGIN_S = 45  # NDM is free this long before any minisoc starts again
LATE_START_S = 10  # a Mac time past T0 - 10 s after the last OK is "late start"
EVIDENCE_FILE_MAX = 256 * 1024
EVIDENCE_LINE_MAX = 4096
OVER_MS_MAX = 30_000  # N-R5 ruling Q5: an app that held local wireless more than this past the end proves nothing
LOSS_PCT_DEFAULT = {"sock": 0.0, "uds": 2.0}  # MC-4 as-built ruling Q4
RUN_FILE_MAX = 4096  # the app refuses a larger run file
TRANSPORTS = ("sock", "uds")
GID_RE = re.compile(r"[A-Za-z0-9_-]{1,32}")
_STEP_ECHO = re.compile(r"echo ([0-9]{1,5}) ([0-9]{1,4})")
_STEP_HOLD = re.compile(r"hold ([0-9]{1,4})")


class GroupError(Exception):
    """A refusal decided by a pure function: ``reason`` is a ``Reason`` member name (``BAD_ARGUMENT``, ``WINDOW_SHORT``)."""

    def __init__(self, reason: str, text: str) -> None:
        super().__init__(text)
        self.reason = reason
        self.text = text


# ---- the clock fit ---------------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class StatusSample:
    """One STATUS call: the Mac's time before the send and after the reply, the console's tick and its boot count."""

    sent_s: float
    back_s: float
    ticks: int
    boot_count: int

    @property
    def round_trip_s(self) -> float:
        return self.back_s - self.sent_s


@dataclass(frozen=True)
class ClockFit:
    """A line from Mac time to console tick: rate fixed (``TICKS_PER_SECOND``), offset measured at the middle of the shortest round trip."""

    fit_tick: int
    mac_s: float
    boot_count: int
    round_trip_s: float

    def tick_at(self, mac_s: float) -> int:
        """The console tick at Mac time ``mac_s`` (never below zero)."""
        return max(0, self.fit_tick + round((mac_s - self.mac_s) * TICKS_PER_SECOND))

    def mac_at(self, tick: int) -> float:
        return self.mac_s + (tick - self.fit_tick) / TICKS_PER_SECOND


def fit_clock(samples: Sequence[StatusSample]) -> ClockFit:
    """Keep the sample with the shortest round trip; the console's tick is taken to be at the middle of it. Samples that disagree on the
    boot count mean the console rebooted during the fit: ``GroupError('BAD_ARGUMENT')``. ``uptime_s`` is the link's, never used here (N7)."""
    if not samples:
        raise GroupError("BAD_ARGUMENT", "the clock fit got no STATUS sample")
    if len({s.boot_count for s in samples}) != 1:
        raise GroupError("BAD_ARGUMENT", "the console restarted during the clock fit (the boot count changed)")
    good = [s for s in samples if s.back_s >= s.sent_s]
    if not good:
        raise GroupError("BAD_ARGUMENT", "every STATUS sample ran backwards in time")
    best = min(good, key=lambda s: s.round_trip_s)
    return ClockFit(best.ticks, (best.sent_s + best.back_s) / 2.0, best.boot_count, best.round_trip_s)


def boot_changed(fit: ClockFit, boot_count: int) -> bool:
    """R2-N6: True when the console's boot count differs from the fit's (it rebooted since)."""
    return boot_count != fit.boot_count


# ---- keep awake and the times ---------------------------------------------------------------------------------------------------------
def keep_awake_minutes(minutes: int, members: int, p_s: int, b_s: int, gap_s: int) -> int:
    """R2-N5: ``m + ceil((members * (P + B) + G) / 60) + 1``, so keep awake outlasts the last member's release."""
    return minutes + math.ceil((members * (p_s + b_s) + gap_s) / 60) + 1


def largest_minutes(members: int, p_s: int, b_s: int, gap_s: int) -> int:
    """The largest ``minutes`` (at most ``MINUTES_MAX``) whose keep awake length stays within ``KEEP_AWAKE_MAX_MIN``; 0 when none fits."""
    best = 0
    for minutes in range(MINUTES_MIN, MINUTES_MAX + 1):
        if keep_awake_minutes(minutes, members, p_s, b_s, gap_s) <= KEEP_AWAKE_MAX_MIN:
            best = minutes
    return best


@dataclass(frozen=True)
class Times:
    """The Mac-time plan of one group run. All ``*_s`` fields are Mac wall seconds (the caller's clock)."""

    transport: str
    members: int
    minutes: int
    p_s: int
    b_s: int
    gap_s: int
    t_write_s: float
    t0_s: float
    end_s: float
    release_deadline_s: float | None  # uds only: ``t_write + members * P + G``
    keep_awake_min: int | None  # uds only

    @property
    def session_s(self) -> float:
        return self.end_s - self.t0_s


def plan_times(*, transport: str, members: int, minutes: int, p_s: int, b_s: int, gap_s: int, t_write_s: float, script_min_s: float) -> Times:
    """T0, the end and the release deadline (3.1 "Predict, then check").

    ``uds``: ``T0 = t_write + members * (P + B) + G + 20``; ``sock``: ``T0 = t_write + members * P + 20``. The end is ``t_write +
    minutes * 60 - 45`` for every member. A session shorter than the script's minimum is REFUSED ``WINDOW_SHORT`` naming the minutes that
    would fit; a keep awake length over 30 is ``BAD_ARGUMENT`` naming the largest ``minutes`` that fits. Nothing is sent by this function."""
    if transport not in TRANSPORTS:
        raise GroupError("BAD_ARGUMENT", "transport is sock or uds")
    for name, value, low, high in (("p_s", p_s, P_MIN_S, P_MAX_S), ("b_s", b_s, B_MIN_S, B_MAX_S), ("gap_s", gap_s, G_MIN_S, G_MAX_S),
                                   ("minutes", minutes, MINUTES_MIN, MINUTES_MAX)):  # fmt: skip
        if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
            raise GroupError("BAD_ARGUMENT", f"{name} is {low} to {high}")
    if members < 2:
        raise GroupError("BAD_ARGUMENT", "a group has two or more members")
    uds = transport == "uds"
    awake = keep_awake_minutes(minutes, members, p_s, b_s, gap_s) if uds else None
    if awake is not None and awake > KEEP_AWAKE_MAX_MIN:
        fits = largest_minutes(members, p_s, b_s, gap_s)
        raise GroupError("BAD_ARGUMENT", f"keep awake would last {awake} min (the limit is {KEEP_AWAKE_MAX_MIN}); the largest minutes that fits is {fits}")
    start_lead = members * (p_s + b_s) + gap_s + START_LEAD_S if uds else members * p_s + START_LEAD_S
    t0 = t_write_s + start_lead
    end = t_write_s + minutes * 60 - END_MARGIN_S
    if end - t0 < script_min_s:
        raise GroupError("WINDOW_SHORT", _window_text(transport, members, p_s, b_s, gap_s, script_min_s, minutes))
    deadline = t_write_s + members * p_s + gap_s if uds else None
    return Times(transport, members, minutes, p_s, b_s, gap_s, t_write_s, t0, end, deadline, awake)


def _window_text(transport: str, members: int, p_s: int, b_s: int, gap_s: int, script_min_s: float, minutes: int) -> str:
    fit = next((m for m in range(minutes + 1, 200) if _session_s(transport, members, p_s, b_s, gap_s, m) >= script_min_s), None)
    where = "" if fit is None else f"; {fit} minutes would fit"
    return f"the window is too short: the script needs {script_min_s:.0f} s and {minutes} minutes leave " \
           f"{_session_s(transport, members, p_s, b_s, gap_s, minutes):.0f} s{where}"  # fmt: skip


def _session_s(transport: str, members: int, p_s: int, b_s: int, gap_s: int, minutes: int) -> float:
    lead = members * (p_s + b_s) + gap_s + START_LEAD_S if transport == "uds" else members * p_s + START_LEAD_S
    return minutes * 60 - END_MARGIN_S - lead


def prepare_budget_s(members: int, p_s: int) -> int:
    """``members * (10 s fit + P) + 30 s``."""
    return members * (FIT_BUDGET_S + p_s) + SLACK_S


def release_budget_s(members: int, b_s: int) -> int:
    """``members * (5 s STATUS + B) + 30 s``."""
    return members * (STATUS_BUDGET_S + b_s) + SLACK_S


def verdict_budget_s(members: int, get_budget_s: int) -> int:
    """``members * (the 256 KiB get's budget) + 30 s``."""
    return members * get_budget_s + SLACK_S


def is_late_release(now_s: float, times: Times) -> bool:
    """R2-B2: a ``release`` call after the deadline is ``GROUP_LATE``."""
    return times.release_deadline_s is not None and now_s > times.release_deadline_s


def is_late_start(now_s: float, times: Times) -> bool:
    """After the last member's OK, a Mac time past ``T0 - 10 s`` makes the run UNPROVEN ("late start")."""
    return now_s > times.t0_s - LATE_START_S


# ---- the script and the run file -------------------------------------------------------------------------------------------------------
@dataclass(frozen=True)
class Step:
    kind: str  # "echo" or "hold"
    a: int  # echo: message count; hold: seconds
    b: int = 0  # echo: message size


def parse_script(script: Iterable[str]) -> tuple[Step, ...]:
    """The script as steps (``"echo <count> <size>"``, ``"hold <seconds>"``); the app's limits (count 1..10000, size 16..1024, hold 1..3600,
    at most 8 steps) are checked here so a bad script is refused before anything is sent."""
    steps: list[Step] = []
    for line in script:
        if not isinstance(line, str):
            raise GroupError("BAD_ARGUMENT", "every script step is a string")
        echo, hold = _STEP_ECHO.fullmatch(line), _STEP_HOLD.fullmatch(line)
        if echo and 1 <= int(echo[1]) <= 10_000 and 16 <= int(echo[2]) <= 1024:
            steps.append(Step("echo", int(echo[1]), int(echo[2])))
        elif hold and 1 <= int(hold[1]) <= 3600:
            steps.append(Step("hold", int(hold[1])))
        else:
            raise GroupError("BAD_ARGUMENT", "a script step is 'echo <count 1-10000> <size 16-1024>' or 'hold <seconds 1-3600>'")
    if not 1 <= len(steps) <= 8:
        raise GroupError("BAD_ARGUMENT", "a script has 1 to 8 steps")
    return tuple(steps)


def script_total_messages(steps: Sequence[Step]) -> int:
    """How many DATA messages one join sends over the whole script."""
    return sum(step.a for step in steps if step.kind == "echo")


def script_min_seconds(steps: Sequence[Step]) -> float:
    """A floor for the session length: holds in full; echoes at one second per hundred messages (plus one second each)."""
    return sum(step.a if step.kind == "hold" else 1 + step.a / 100 for step in steps)


def run_file_text(*, role: str, transport: str, gid: str, fit: ClockFit, start_tick: int, end_tick: int, steps: Sequence[Step],
                  peer: str | None = None, port: int | None = None, scan_s: int | None = None, joins: int | None = None) -> str:  # fmt: skip
    """The run file the app reads (MC-4: one flat JSON object, at most 4096 bytes). The loss limit and every console's id stay out of it
    (ruling Q4, 2.7). ``peer`` is the host's address for a socket join: it goes in this file only and is never copied back (2.7).
    The host's script is the same list; the app never runs it for the host (N4) but its parser wants one."""
    if role not in ("host", "join"):
        raise GroupError("BAD_ARGUMENT", "role is host or join")
    if transport not in TRANSPORTS:
        raise GroupError("BAD_ARGUMENT", "transport is sock or uds")
    if GID_RE.fullmatch(gid) is None:
        raise GroupError("BAD_ARGUMENT", "the group id does not fit the app's form")
    if not fit.fit_tick <= start_tick < end_tick:
        raise GroupError("BAD_ARGUMENT", "the ticks must satisfy fit <= start < end")
    body: dict[str, Any] = {"role": role, "transport": transport, "gid": gid, "fit_tick": fit.fit_tick, "start_tick": start_tick,
                            "end_tick": end_tick, "script": [_step_text(s) for s in steps]}  # fmt: skip
    if peer is not None:
        if role != "join" or transport != "sock":
            raise GroupError("BAD_ARGUMENT", "only a socket join has a peer address")
        body["peer"] = peer
    for key, value in (("port", port), ("scan_s", scan_s), ("joins", joins)):
        if value is not None:
            body[key] = value
    if role == "host" and joins is None:
        raise GroupError("BAD_ARGUMENT", "the host's run file names how many joins to expect")
    text = json.dumps(body, separators=(",", ":"))
    if len(text.encode("utf-8")) > RUN_FILE_MAX:
        raise GroupError("BAD_ARGUMENT", "the run file would be over 4096 bytes")
    return text


def _step_text(step: Step) -> str:
    return f"echo {step.a} {step.b}" if step.kind == "echo" else f"hold {step.a}"


# ---- the evidence reader ---------------------------------------------------------------------------------------------------------------
class EvidenceState(str, Enum):
    OK = "ok"
    MISSING = "missing"
    TORN = "torn"


@dataclass(frozen=True)
class Evidence:
    """One member's evidence file read with its caps. ``lines`` are the parsed JSON objects; ``state`` is ``TORN`` for a file over 256 KiB,
    a line over 4 KiB, a line that does not parse or is not an object, and ``MISSING`` when there is no file (``peer_bad`` may hold the
    app's reason from ``peer-bad.jsonl``, trusted only when its tick lies between the group's fit and end ticks)."""

    state: EvidenceState
    lines: tuple[Mapping[str, Any], ...] = ()
    why: str = ""
    peer_bad: str = ""

    def last(self, ev: str) -> Mapping[str, Any] | None:
        return next((line for line in reversed(self.lines) if line.get("ev") == ev), None)


def read_evidence(data: bytes | None) -> Evidence:
    """N6: more than 256 KiB, a longer line, or a file that does not parse is "torn"; no file is "missing"."""
    if data is None:
        return Evidence(EvidenceState.MISSING, why="no evidence file")
    if len(data) > EVIDENCE_FILE_MAX:
        return Evidence(EvidenceState.TORN, why="the evidence file is over 256 KiB")
    lines: list[Mapping[str, Any]] = []
    for number, raw in enumerate(data.split(b"\n"), start=1):
        if not raw:
            continue
        if len(raw) + 1 > EVIDENCE_LINE_MAX:
            return Evidence(EvidenceState.TORN, why=f"line {number} is over 4 KiB")
        try:
            item = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            return Evidence(EvidenceState.TORN, why=f"line {number} does not parse")
        if not isinstance(item, dict):
            return Evidence(EvidenceState.TORN, why=f"line {number} is not an object")
        lines.append(item)
    if not lines:
        return Evidence(EvidenceState.TORN, why="the evidence file is empty")
    return Evidence(EvidenceState.OK, tuple(lines))


def read_bad_reason(data: bytes | None, fit_tick: int, end_tick: int) -> str:
    """Ruling Q1: ``peer-bad.jsonl`` is trusted only when its ``verdict`` line's tick lies between this group's fit and end ticks.
    Returns the app's reason, or "" when absent, torn or out of range."""
    ev = read_evidence(data)
    if ev.state is not EvidenceState.OK:
        return ""
    line = ev.last("verdict")
    if line is None or not isinstance(line.get("tick"), int) or isinstance(line.get("tick"), bool):
        return ""
    if not fit_tick <= line["tick"] <= end_tick:
        return ""
    reason = line.get("reason")
    return reason if isinstance(reason, str) else ""


# ---- the verdict -----------------------------------------------------------------------------------------------------------------------
class GroupResult(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNPROVEN = "UNPROVEN"  # the test is not shown; nothing is unknown about the console


@dataclass(frozen=True)
class MemberEvidence:
    """What the verdict needs of one member: its id, role and read evidence."""

    console_id: str
    role: str  # "host" or "join"
    evidence: Evidence
    boot_changed: bool = False  # R2-N6, N8: the boot count read at ``verdict`` differs from the fit's


@dataclass(frozen=True)
class GroupVerdict:
    result: GroupResult
    reasons: tuple[str, ...]
    per_member: Mapping[str, str] = field(default_factory=dict)


def _count(line: Mapping[str, Any] | None, key: str) -> int | None:
    value = None if line is None else line.get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def group_verdict(members: Sequence[MemberEvidence], *, gid: str, transport: str, script: Sequence[Step], loss_pct: float | None = None,
                  late_start: bool = False, late_put: bool = False) -> GroupVerdict:  # fmt: skip
    """The Mac's verdict (3.1, MC-4 as-built rulings Q3, Q4, Q5, B1).

    UNPROVEN (the test is not shown): a missing or torn file, a file of another gid, a boot change, a member whose own result is MISSED,
    an app that held local wireless more than 30 s past the end, a late start or late put. FAIL: any member's own result other than PASS
    or MISSED, the host not counting every join, a join's ``sent`` not the script's total (B1's defence in depth), a join's loss over the
    limit, the host's DATA ``recv`` short of the joins' ``sent`` by more than the limit. PASS only when every member's own result is PASS
    and every check agrees. UNPROVEN wins over FAIL for the same group: a test not shown cannot be a result."""
    limit = LOSS_PCT_DEFAULT.get(transport, 0.0) if loss_pct is None else loss_pct
    if not 0.0 <= limit <= 100.0:
        raise GroupError("BAD_ARGUMENT", "loss_pct is 0 to 100")
    unproven: list[str] = []
    failed: list[str] = []
    per: dict[str, str] = {}
    if late_put:
        unproven.append("late put")
    if late_start:
        unproven.append("late start")
    for member in members:
        name, ev = member.console_id, member.evidence
        per[name] = _member_check(member, gid, unproven, failed)
        if ev.state is EvidenceState.OK and member.role == "join" and not _check_join(member, script, limit, failed):
            per[name] = "FAIL"
    hosts = [m for m in members if m.role == "host"]
    joins = [m for m in members if m.role == "join"]
    if len(hosts) != 1 or not joins:
        raise GroupError("BAD_ARGUMENT", "a group has one host and one or more joins")
    _check_host(hosts[0], joins, limit, failed)
    if unproven:
        return GroupVerdict(GroupResult.UNPROVEN, tuple(unproven + failed), per)
    if failed:
        return GroupVerdict(GroupResult.FAIL, tuple(failed), per)
    return GroupVerdict(GroupResult.PASS, (), per)


def _member_check(member: MemberEvidence, gid: str, unproven: list[str], failed: list[str]) -> str:
    name, ev = member.console_id, member.evidence
    if ev.state is not EvidenceState.OK:
        extra = f" ({ev.peer_bad})" if ev.peer_bad else ""
        unproven.append(f"{name}: {ev.why}{extra}")
        return ev.state.value
    if member.boot_changed:
        unproven.append(f"{name}: the console restarted since the clock fit")
        return "UNPROVEN"
    if any(line.get("gid") not in (None, gid) for line in ev.lines):
        unproven.append(f"{name}: the evidence belongs to another group")
        return "UNPROVEN"
    verdict = ev.last("verdict")
    result = None if verdict is None else verdict.get("result")
    if verdict is None or verdict.get("gid") != gid:
        unproven.append(f"{name}: the evidence has no verdict line for this group")
        return "UNPROVEN"
    closed = ev.last("closed")
    over = _count(closed, "over_ms")
    if over is not None and over > OVER_MS_MAX:
        unproven.append(f"{name}: the app held local wireless past the end")
        return "UNPROVEN"
    if result == "MISSED":
        unproven.append(f"{name}: start missed ({verdict.get('reason', '')})")
        return "MISSED"
    if result != "PASS":
        failed.append(f"{name}: {result} ({verdict.get('reason', '')})")
        return str(result)
    return "PASS"


def _check_join(member: MemberEvidence, script: Sequence[Step], limit: float, failed: list[str]) -> bool:
    summary = member.evidence.last("summary")
    sent, lost = _count(summary, "sent"), _count(summary, "lost")
    if sent is None or lost is None:
        failed.append(f"{member.console_id}: no counts in the summary line")
        return False
    total = script_total_messages(script)
    good = True
    if sent != total:
        failed.append(f"{member.console_id}: sent {sent} messages, the script's total is {total}")
        good = False
    if sent and lost * 100.0 > limit * sent:
        failed.append(f"{member.console_id}: lost {lost} of {sent} messages, over the limit of {limit:g} %")
        good = False
    return good


def _check_host(host: MemberEvidence, joins: Sequence[MemberEvidence], limit: float, failed: list[str]) -> None:
    summary = host.evidence.last("summary") if host.evidence.state is EvidenceState.OK else None
    if summary is None:
        return
    seen, recv = _count(summary, "joins_seen"), _count(summary, "recv")
    if seen is None or recv is None:
        failed.append(f"{host.console_id}: no counts in the summary line")
        return
    if seen != len(joins):
        failed.append(f"{host.console_id}: counted {seen} joins, the group has {len(joins)}")
    joined = [_count(j.evidence.last("summary"), "sent") if j.evidence.state is EvidenceState.OK else None for j in joins]
    if any(value is None for value in joined):
        return  # a join's file is missing or torn: already UNPROVEN or FAIL above
    sent_total = sum(v for v in joined if v is not None)
    if recv > sent_total or (sent_total - recv) * 100.0 > limit * sent_total:
        failed.append(f"{host.console_id}: received {recv} of the joins' {sent_total} messages, outside the limit of {limit:g} %")
