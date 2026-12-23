"""``n3ds_group``'s orchestration (MULTI-CONSOLE 3.1, R2-B2; MC-3): ``prepare``, ``release`` and ``verdict`` over a ``MemberOps`` per member.

This module holds the order of the steps, the bounds (P per member in ``prepare``, B per ``NET_RELEASE``, the gap G, the deadline) and every
outcome of a release. It never touches a console itself: each member is reached through ``MemberOps``, whose real adapter (part 2) calls the
existing tool bodies on that member's slot with the dispatcher's one fence token. Tests use fakes (``tests/test_mc3_grouptool.py``).

The pure arithmetic and the verdict live in ``threeds_mcp/run/group.py``.
"""

from __future__ import annotations

import contextlib
import inspect
import logging
from collections.abc import Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, AbstractContextManager
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Protocol

import anyio

from threeds_mcp.run import group as g
from threeds_mcp.server.results import APP_MAY_STILL_RUN_TEXT, Reason, ResultClass, ToolResult, failed, ok, refused, unknown

LOG = logging.getLogger("threeds_mcp.server")
STOP_SHIELD_S = 30.0  # the stop sequence of a cancelled prepare may run this long under its shield
EVIDENCE_NAME = "peer-{gid}.jsonl"
BAD_NAME = "peer-bad.jsonl"
RUN_NAME = "peer-run.json"
_REASON = {"BAD_ARGUMENT": Reason.BAD_ARGUMENT, "WINDOW_SHORT": Reason.WINDOW_SHORT}


class ReleaseOutcome(str, Enum):
    OK = "ok"  # the console agreed within B
    REFUSED = "refused"
    FAILED = "failed"
    NO_REPLY = "no_reply"  # nothing within B: UNKNOWN


class Busy(Exception):
    """A member's mutex is taken (``hold`` raises it, naming the member)."""

    def __init__(self, member: str) -> None:
        super().__init__(member)
        self.member = member


class MemberOps(Protocol):
    """Everything the group tool needs of one member, as plain calls. Each ``step`` call returns a ``ToolResult`` (a refusal from the slot's
    gate comes back as a REFUSED result and nothing has been sent to that member)."""

    console_id: str

    async def precheck(self) -> str | None: ...  # text of why the member cannot join (held by hand, armed, radio off); None when fine
    async def status_sample(self) -> g.StatusSample: ...
    async def boot_count(self) -> int: ...  # a fresh STATUS (bounded) read
    async def clear_stale(self) -> None: ...  # delete peer-run.json and peer-bad.jsonl (ruling Q2)
    async def put_run_file(self, text: str) -> ToolResult: ...
    async def launch(self) -> ToolResult: ...
    async def detach(self) -> ToolResult: ...
    async def keep_awake(self, minutes: int) -> ToolResult: ...
    async def close_app(self) -> None: ...  # n3ds_kill's body; never raises for an app that is not running
    async def delete_run_file(self) -> None: ...
    async def peer_address(self) -> str | None: ...  # host members: the address a socket join dials; never put in a reply
    async def release_send(self, minutes: int, bound_s: float) -> ReleaseOutcome: ...  # writes and settles the L5 record itself
    async def latch(self, text: str) -> None: ...
    async def latch_reason(self) -> str | None: ...  # why the member is latched now (a put cut by P latches it), None when it is not
    async def is_away(self) -> bool: ...  # a release record neither returned nor latched
    async def read_file(self, name: str) -> bytes | None: ...  # None when absent; at most 256 KiB + 1 is read


@contextlib.asynccontextmanager
async def _no_hold(ids: Sequence[str]) -> Any:
    yield


def _no_bound(seconds: float) -> AbstractContextManager[Any]:
    return anyio.fail_after(seconds)


@dataclass
class GroupSession:
    """What ``prepare`` leaves for ``release`` and ``verdict`` (in memory: a restart marks the group UNPROVEN, R2-S7)."""

    gid: str
    transport: str
    roles: Mapping[str, str]
    times: g.Times
    fits: Mapping[str, g.ClockFit]
    steps: Sequence[g.Step]
    loss_pct: float
    started: list[str] = field(default_factory=list)  # members whose app was launched
    released: list[str] = field(default_factory=list)
    unproven: str = ""  # why the group can no longer be PASS ("late put", "late release call", "late start", ...)
    late_put: bool = False
    late_start: bool = False
    verdict_done: bool = False


class GroupTool:
    """One instance per server. ``members(gid)`` returns the ``MemberOps`` of a group's members in id order (the group file's list)."""

    def __init__(self, *, now: Callable[[], float], members: Callable[[str | None], tuple[str, Sequence[MemberOps]] | ToolResult] | None = None,
                 hold: Callable[[Sequence[str]], AbstractAsyncContextManager[Any]] | None = None,
                 bound: Callable[[float], AbstractContextManager[Any]] = _no_bound) -> None:  # fmt: skip
        """``members`` and ``hold`` are the tool's own (tests); a dispatcher passes both per call to ``call`` instead (they hold that call's fence token)."""
        self._members = members
        self._hold = hold
        self._now = now
        self._bound = bound
        self.sessions: dict[str, GroupSession] = {}

    async def call(self, action: str, gid: str | None = None, *, hold: Callable[[Sequence[str]], AbstractAsyncContextManager[Any]] | None = None,
                   resolved: tuple[str, Sequence[MemberOps]] | None = None, **args: Any) -> ToolResult:  # fmt: skip
        """Run one action. ``hold`` and ``resolved`` (the group id and its members) are this call's own: the dispatcher passes the hold that takes
        every member's gate with the call's one fence token, and the members built for it."""
        if action not in ("prepare", "release", "verdict"):
            return refused(Reason.BAD_ARGUMENT, "action is prepare, release or verdict")
        got = resolved if resolved is not None else self._members(gid) if self._members is not None else None
        if got is None:
            return refused(Reason.INTERNAL, "n3ds_group has no members to run on")
        if isinstance(got, ToolResult):
            return got
        gid, ops = got
        ops = sorted(ops, key=lambda m: m.console_id)
        body = getattr(self, f"_{action}")
        try:  # M3-4: the arguments are bound before the hold; a TypeError raised inside an action is a bug, not a bad argument
            inspect.signature(body).bind(gid, ops, **args)
        except TypeError as exc:
            return refused(Reason.BAD_ARGUMENT, f"{action}: {exc}")
        try:
            async with (hold or self._hold or _no_hold)([m.console_id for m in ops]):
                return await body(gid, ops, **args)
        except Busy as busy:
            return refused(Reason.BUSY, f"{busy.member} is busy with another call; nothing was sent to anyone")

    # ---- prepare -----------------------------------------------------------------------------------------------------------------
    async def _prepare(self, gid: str, ops: Sequence[MemberOps], *, transport: str, minutes: int, script: Sequence[str], roles: Mapping[str, str],
                       p_s: int = g.P_DEFAULT_S, b_s: int = g.B_DEFAULT_S, gap_s: int = g.G_DEFAULT_S,
                       launch: bool = True, loss_pct: float | None = None) -> ToolResult:  # fmt: skip
        if gid in self.sessions and not self.sessions[gid].verdict_done:
            return refused(Reason.BAD_ARGUMENT, f"{gid} is already prepared; run its verdict (or end the group) first")
        ids = [m.console_id for m in ops]
        try:
            steps = g.parse_script(script)
            _check_roles(ids, roles)
            limit = g.LOSS_PCT_DEFAULT.get(transport, 0.0) if loss_pct is None else float(loss_pct)
            if not 0.0 <= limit <= 100.0:
                raise g.GroupError("BAD_ARGUMENT", "loss_pct is 0 to 100")
            for text in [await m.precheck() for m in ops]:  # all-or-nothing, before anything is sent
                if text:
                    raise g.GroupError("BAD_ARGUMENT", text)
            fits = {m.console_id: await self._fit(m) for m in ops}
            times = g.plan_times(transport=transport, members=len(ops), minutes=minutes, p_s=p_s, b_s=b_s, gap_s=gap_s,
                                 t_write_s=self._now(), script_min_s=g.script_min_seconds(steps))  # fmt: skip
        except g.GroupError as exc:
            return refused(_REASON.get(exc.reason, Reason.BAD_ARGUMENT), exc.text)
        session = GroupSession(gid, transport, dict(roles), times, fits, steps, limit)
        if not launch:  # HMC-9's hand row: no run file, no launch
            self.sessions[gid] = session
            return ok("group prepared without launching", gid=gid, **_times_data(times))
        joins = sum(1 for r in roles.values() if r == "join")
        host_address = None
        if transport == "sock":
            host_address = next((a for a in [await m.peer_address() for m in ops if roles[m.console_id] == "host"]), None)
        put_done: list[MemberOps] = []
        for member in ops:
            await member.clear_stale()
        try:  # m3-1: t_write is taken after clear_stale, so its time is counted in the lead and the deadline (the window check runs again)
            session.times = g.plan_times(transport=transport, members=len(ops), minutes=minutes, p_s=p_s, b_s=b_s, gap_s=gap_s,
                                         t_write_s=self._now(), script_min_s=g.script_min_seconds(steps))  # fmt: skip
        except g.GroupError as exc:
            self.sessions[gid] = session
            return refused(_REASON.get(exc.reason, Reason.BAD_ARGUMENT), exc.text)
        times = session.times
        current: MemberOps | None = None
        try:
            for member in ops:
                current = member
                problem = await self._start_member(member, session, joins, host_address, put_done)
                if problem is not None:
                    await self._stop_sequence(ops, session, put_done, why=session.unproven or "the sequence stopped")
                    self.sessions[gid] = session
                    return problem
        except Exception as exc:  # noqa: BLE001 - M3-4: whatever escaped, what was sent is closed; the group is FAILED and UNPROVEN
            session.unproven = f"{current.console_id if current else '?'}: {type(exc).__name__} while starting"
            await self._stop_sequence(ops, session, put_done, why=session.unproven)
            self.sessions[gid] = session
            return failed(Reason.INTERNAL, f"{session.unproven}; {APP_MAY_STILL_RUN_TEXT}; the group is UNPROVEN", unproven=True)
        except BaseException:  # a cancel or the call's bound: close what was sent (shielded, bounded), then let it go on
            with anyio.CancelScope(shield=True), anyio.move_on_after(STOP_SHIELD_S):
                await self._stop_sequence(ops, session, put_done, why="the call was cancelled")
            self.sessions[gid] = session
            raise
        self.sessions[gid] = session
        return ok("group prepared", gid=gid, **_times_data(times), consoles={m.console_id: roles[m.console_id] for m in ops})

    async def _fit(self, member: MemberOps) -> g.ClockFit:
        samples = [await member.status_sample() for _ in range(g.FIT_SAMPLES)]
        return g.fit_clock(samples)

    async def _start_member(self, member: MemberOps, session: GroupSession, joins: int, host_address: str | None,
                            put_done: list[MemberOps]) -> ToolResult | None:  # fmt: skip
        """One member's put, launch, detach and keep awake inside P. None when all went well, else the group's result (state kept)."""
        cid = member.console_id
        times, fit = session.times, session.fits[cid]
        role = session.roles[cid]
        text = g.run_file_text(role=role, transport=session.transport, gid=session.gid, fit=fit, start_tick=fit.tick_at(times.t0_s),
                               end_tick=fit.tick_at(times.end_s), steps=session.steps,
                               peer=host_address if role == "join" and session.transport == "sock" else None,
                               joins=joins if role == "host" else None)  # fmt: skip
        try:
            with self._bound(times.p_s):
                got = await member.put_run_file(text)
                if got.cls is not ResultClass.OK:
                    return await self._member_stop(member, session, "put", got, put_done)
                put_done.append(member)
                for name, step in (("launch", member.launch), ("detach", member.detach)):
                    got = await step()
                    if got.cls is not ResultClass.OK:
                        return await self._member_stop(member, session, name, got, put_done)
                    if name == "launch":
                        session.started.append(cid)
                if session.transport == "uds" and times.keep_awake_min is not None:
                    got = await member.keep_awake(times.keep_awake_min)
                    if got.cls is not ResultClass.OK:
                        return await self._member_stop(member, session, "keep awake", got, put_done)
        except TimeoutError:
            session.unproven, session.late_put = "late put", True
            if (latch := await member.latch_reason()) is not None:  # m3-2: the cut put latched this member; the reply says so
                return unknown(Reason.DEADLINE, f"{cid} used more than {times.p_s} s and is latched ({latch}); {APP_MAY_STILL_RUN_TEXT}; the group "
                                                "is UNPROVEN (late put)", latch=latch, unproven=True)  # fmt: skip
            return failed(Reason.DEADLINE, f"{cid} used more than {times.p_s} s for its put, launch, detach and keep awake; {APP_MAY_STILL_RUN_TEXT}; "
                                           "nothing was released: the group is UNPROVEN (late put)", unproven=True)  # fmt: skip
        return None

    async def _member_stop(self, member: MemberOps, session: GroupSession, step: str, got: ToolResult,
                           put_done: Sequence[MemberOps] | None = None) -> ToolResult:  # fmt: skip
        session.unproven = f"{member.console_id}: {step} {got.cls.value}"
        if got.cls is ResultClass.UNKNOWN:  # the tool body latched already; the group is held through L2
            return got
        sent = bool(put_done) if put_done is not None else False
        cls = ResultClass.FAILED if got.cls is ResultClass.REFUSED and sent else got.cls  # M3-4: REFUSED promises nothing was sent to anyone
        return ToolResult(cls, got.reason, f"{member.console_id}: {step} {got.cls.value}: {got.text}; the group is UNPROVEN", got.data, got.latch)

    async def _stop_sequence(self, ops: Sequence[MemberOps], session: GroupSession, put_done: Sequence[MemberOps], *, why: str) -> None:
        """Try to close the apps already started (a close only reads the process list: a person closes them from HOME, so the replies say
        ``APP_MAY_STILL_RUN_TEXT``); delete the run file from every member that got a put but no launch (ruling Q2)."""
        for member in ops:
            if member.console_id in session.started:
                with contextlib.suppress(Exception):
                    await member.close_app()
        for member in put_done:
            if member.console_id not in session.started:
                with contextlib.suppress(Exception):
                    await member.delete_run_file()
        session.unproven = session.unproven or why

    # ---- release -----------------------------------------------------------------------------------------------------------------
    async def _release(self, gid: str, ops: Sequence[MemberOps]) -> ToolResult:
        session = self.sessions.get(gid)
        if session is None or session.verdict_done:
            return refused(Reason.BAD_ARGUMENT, f"{gid} has no prepared run; call prepare first")
        if session.transport != "uds":
            return refused(Reason.BAD_ARGUMENT, "release is for uds only; a socket run has no release")
        if session.released or session.unproven:
            return refused(Reason.BAD_ARGUMENT, f"{gid} was already released or is UNPROVEN ({session.unproven or 'released'}); run its verdict")
        deadline = session.times.release_deadline_s
        if deadline is not None and g.is_late_release(self._now(), session.times):
            await self._stop_sequence(ops, session, [], why="late release call")
            session.late_put = True
            return refused(Reason.GROUP_LATE, "the release came after its deadline: nothing was released, " + APP_MAY_STILL_RUN_TEXT + "; the "
                                              "group is UNPROVEN (late release call)")  # fmt: skip
        lines: dict[str, str] = {}
        for index, member in enumerate(ops):
            stop = await self._release_one(member, session, lines)
            if stop is not None:
                # m3-3: a member whose release was refused or failed was not released either: its waiting app is asked to close too, and may still run (not NO_REPLY: it may be away)
                rest = ops[index:] if stop.cls in (ResultClass.REFUSED, ResultClass.FAILED) else ops[index + 1 :]
                await self._stop_sequence(rest, session, [], why=session.unproven)
                return stop
        if g.is_late_start(self._now(), session.times):
            session.late_start, session.unproven = True, "late start"
            return failed(Reason.DEADLINE, "every member was released but the last OK came after T0 - 10 s: the run is UNPROVEN (late start)",
                          consoles=lines, unproven=True)  # fmt: skip
        return ok("group released", gid=gid, consoles=lines)

    async def _release_one(self, member: MemberOps, session: GroupSession, lines: dict[str, str]) -> ToolResult | None:
        cid = member.console_id
        try:
            now_boot = await member.boot_count()
        except g.GroupError as exc:  # no STATUS reading: the boot count is unproven, so the sequence stops (fail closed)
            session.unproven = f"{cid}: {exc.text}"
            return failed(Reason.LINK_UNREACHABLE, f"{cid}: its boot count could not be read before the release ({exc.text}); the sequence stopped "
                                                   "and the group is UNPROVEN", unproven=True)  # fmt: skip
        if g.boot_changed(session.fits[cid], now_boot):  # R2-N6
            session.unproven = f"{cid} restarted after the fit"
            return failed(Reason.DEADLINE, f"{cid} restarted after the clock fit (its boot count changed); the sequence stopped and the group "
                                           "is UNPROVEN", unproven=True)  # fmt: skip
        got = await member.release_send(session.times.minutes, float(session.times.b_s))
        if got is ReleaseOutcome.OK:
            lines[cid] = "released"
            session.released.append(cid)
            return None
        if got is ReleaseOutcome.NO_REPLY:
            text = f"{cid}: no reply to NET_RELEASE within {session.times.b_s} s; it may or may not be away"
            session.unproven = text
            await member.latch(text)
            return unknown(Reason.LINK_UNSETTLED, text + "; latched, and its release record watches the return", latch=text, consoles=lines)
        session.unproven = f"{cid}: release {got.value}"
        make = refused if got is ReleaseOutcome.REFUSED else failed
        return make(Reason.LINK_UNSETTLED if got is ReleaseOutcome.FAILED else Reason.RELEASED,
                    f"{cid}: the release was {got.value}; the sequence stopped and the group is UNPROVEN")  # type: ignore[operator]

    # ---- verdict -----------------------------------------------------------------------------------------------------------------
    async def _verdict(self, gid: str, ops: Sequence[MemberOps]) -> ToolResult:
        session = self.sessions.get(gid)
        if session is None:
            return refused(Reason.BAD_ARGUMENT, f"{gid} has no prepared run")
        for member in ops:
            if await member.is_away():
                return refused(Reason.MEMBER_AWAY, f"{member.console_id} is away and not latched; ask again when it is back")
        if not session.unproven and self._now() < session.times.end_s:
            return refused(Reason.BUSY, "the run has not ended yet; ask again after its end time")
        members, changed = [], []
        for member in ops:
            cid = member.console_id
            try:
                now_boot = await member.boot_count()
            except g.GroupError:  # an unreadable boot count is a possible restart: the member is UNPROVEN (fail closed)
                now_boot = -1
            if g.boot_changed(session.fits[cid], now_boot):  # N8
                changed.append(cid)
            evidence = g.read_evidence(await member.read_file(EVIDENCE_NAME.format(gid=session.gid)))
            if evidence.state is g.EvidenceState.MISSING:
                bad = g.read_bad_reason(await member.read_file(BAD_NAME), session.fits[cid].fit_tick, session.fits[cid].fit_tick
                                        + round((session.times.end_s - session.times.t0_s + 600) * g.TICKS_PER_SECOND))  # fmt: skip
                evidence = g.Evidence(evidence.state, why=evidence.why, peer_bad=bad)
            members.append(g.MemberEvidence(cid, session.roles[cid], evidence, boot_changed=cid in changed))
        for member in ops:  # N10: the app waits for B or Start after its verdict line; close it once its evidence is read
            with contextlib.suppress(Exception):
                await member.close_app()
        result = g.group_verdict(members, gid=session.gid, transport=session.transport, script=session.steps, loss_pct=session.loss_pct,
                                 late_start=session.late_start, late_put=session.late_put)  # fmt: skip
        verdict, reasons = result.result, list(result.reasons)
        if session.unproven and verdict is not g.GroupResult.UNPROVEN:  # a stopped sequence is never a PASS or a FAIL of the test
            verdict, reasons = g.GroupResult.UNPROVEN, [session.unproven, *reasons]
        session.verdict_done = True
        return ok(f"group verdict {verdict.value}; close the test app from HOME on each console before the next launch", gid=gid, verdict=verdict.value, reasons=reasons, consoles=dict(result.per_member))


def _check_roles(ids: Sequence[str], roles: Mapping[str, str]) -> None:
    if set(roles) != set(ids):
        raise g.GroupError("BAD_ARGUMENT", f"roles must name exactly the group's members ({', '.join(ids)})")
    if sorted(roles.values()).count("host") != 1 or any(r not in ("host", "join") for r in roles.values()) or len(ids) > 6:
        raise g.GroupError("BAD_ARGUMENT", "roles: exactly one host, the rest join, at most six members")


def _times_data(times: g.Times) -> dict[str, Any]:
    return {"t0_in_s": round(times.t0_s - times.t_write_s, 1), "session_s": round(times.session_s, 1),
            "release_deadline_in_s": None if times.release_deadline_s is None else round(times.release_deadline_s - times.t_write_s, 1),
            "keep_awake_min": times.keep_awake_min}  # fmt: skip

