"""The slot dispatcher (MULTI-CONSOLE 2.2, 2.3; MC-1b1): one server, one tool list, a ``ConsoleSlot`` per enabled console.

A call arrives with an optional ``console`` id. The dispatcher

1. consumes the call's one hook record (the one shared ``HookFence``) for SAFETY and CONSOLE tools only, and hands the slot gate a
   ``FenceToken`` (R2-N2); a slot gate under a dispatcher never consumes a record itself and refuses a call with no token;
2. picks the slot: the spec's resolver (R2-N10), else ``console``, else the one enabled console, else ``CONSOLE_REQUIRED`` with
   the exceptions of 2.3 (status and now summarise, stop / neutral / stream_stop reach every console at once, release, run_end);
3. runs the call inside ``config.using_console(id)``, so the slot's code reads its own console's files.

With one console configured nothing about a reply changes: no ``console`` key is added and the status gains no section.
"""

from __future__ import annotations

import contextlib
import dataclasses
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import anyio

from threeds_mcp import consoles
from threeds_mcp.config import ONE_CONSOLE_ID, using_console
from threeds_mcp.guardapp import words
from threeds_mcp.server import presence
from threeds_mcp.server.groupfiles import GroupBook
from threeds_mcp.server.groupruns import GroupRuns
from threeds_mcp.server.groupslots import GROUP_TOOL, FenceMismatch, action_budget_s, hold_gates, members_for
from threeds_mcp.server.gate import FenceToken, Gate
from threeds_mcp.server.registry import Registry
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused, unknown
from threeds_mcp.run.grouptool import GroupTool
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.together import TOGETHER_TOOL, run_together
from threeds_mcp.server.wiring import Wiring

LOG = logging.getLogger("threeds_mcp.server")

#: §2.9's rows that take no ``console`` (the built ones; the kit's rows are added by their lanes).
NO_CONSOLE_TOOLS = frozenset({
    "n3ds_stopwatch", "n3ds_cia_inspect", "n3ds_camera_frame", "n3ds_run_diff",
    "n3ds_show_picture", "n3ds_play_sound", "n3ds_recipe_check", "n3ds_stereo_depth",
    "n3ds_soak_summary", "n3ds_record_video", "n3ds_group", "n3ds_together",
    "n3ds_unattended_switch",  # this Mac's keeper, not a console's
})  # fmt: skip
#: S5: the folder-copy job tools take ``console`` and, without it, find the slot whose ``TreeJobs`` holds the job id.
JOB_TOOLS = frozenset({"n3ds_job_status", "n3ds_job_cancel"})
#: S7: the recipe step tools take ``console`` and, without it, use the one slot whose recipe run is open.
RECIPE_TOOLS = frozenset({"n3ds_recipe_next", "n3ds_recipe_end"})
#: SAFETY tools that reach every configured console at once when called with no ``console`` (B2, S9).
FAN_OUT_TOOLS = frozenset({"n3ds_stop", "n3ds_neutral", "n3ds_stream_stop"})
FAN_GRACE_S = 2.0  # one slot's stop settles in its own budget; this is the dispatcher's bound on top of it
_WORST = (ResultClass.UNKNOWN, ResultClass.FAILED, ResultClass.REFUSED, ResultClass.OK)

NeutralFor = Callable[[str], Callable[[], Awaitable[int]]]


def recipe_resolver(slots: Mapping[str, Any]) -> list[str]:
    """``n3ds_recipe_next`` / ``_end``: the slots whose recipe run is open (the run pins its console at start, K7)."""
    return [cid for cid, slot in slots.items() if slot.registry.recipe_open()]


def job_resolver(slots: Mapping[str, Any], job_id: str) -> list[str]:
    """``n3ds_job_status`` / ``_cancel``: the slots whose ``TreeJobs`` hold ``job_id`` (empty ``job_id``: those that hold any job)."""
    found = []
    for cid, slot in slots.items():
        jobs = getattr(slot.wiring, "jobs", None)
        if jobs is not None and jobs.get(job_id or None) is not None:
            found.append(cid)
    return found


@dataclass
class ConsoleSlot:
    """One console's whole stack: its wiring (``Console``, gdb, files, link), registry (its own spec closures) and gate (its mutex,
    machine lock and latch files in ``<state>/consoles/<id>/``). Nothing in a slot points at another slot."""

    console_id: str
    wiring: Wiring
    registry: Registry
    gate: Gate


@dataclass
class Plan:
    """Where a call goes: a refusal, or the enabled slots and the disabled-but-configured ids (neutral only)."""

    ids: list[str] = field(default_factory=list)
    disabled: list[str] = field(default_factory=list)
    fan: bool = False
    summary: str | None = None  # "status" / "now" / "release": the no-console summary forms
    refusal: ToolResult | None = None


class Dispatcher:
    """Resolves, fences and runs every call. ``slots`` is ordered; the first is the primary (it owns the shared fence and the
    Mac-only tools). ``configured`` is every id with a host, enabled or not."""

    def __init__(self, slots: Sequence[ConsoleSlot], *, configured: Sequence[str] | None = None,
                 neutral_for: NeutralFor | None = None, problems: Sequence[str] = ()) -> None:  # fmt: skip
        if not slots:
            raise ValueError("a dispatcher needs at least one slot")
        self.slots: dict[str, ConsoleSlot] = {slot.console_id: slot for slot in slots}
        self.primary = slots[0]
        self.configured: list[str] = list(dict.fromkeys([*(configured or ()), *self.slots]))
        self.problems = list(problems)
        self._neutral_for = neutral_for
        self.rebuilding = False  # the group and L5 rebuild at start (MC-1b2): stop and neutral never wait for it (R2-N3)
        self.multi = len(self.configured) >= 2  # R2-B1 and the ``console`` tag on replies
        self.group_tool = GroupTool(now=time.time)  # MC-3: the members and the hold (it holds the call's token) are passed to each ``call``
        self.group_runs = GroupRuns(self)  # MULTI-CONSOLE 3.1: the group form of run_start and run_end
        self.group_book = GroupBook(self.slots)  # L2: each slot's derived group latch
        for slot in self.slots.values():
            slot.gate.group_latch = self.group_book.latch_for
            slot.gate.group_mirror = self.group_book.mirror
        for slot in self.slots.values():
            slot.gate.token_only = True
            slot.gate.require_link_proof = self.multi
            slot.gate.tag_lines = self.multi

    # ---- what the registry asks ---------------------------------------------------------
    def takes_console(self, spec: ToolSpec) -> bool:
        """True when the tool carries the optional ``console`` argument (§2.9)."""
        return spec.name not in NO_CONSOLE_TOOLS and spec.resolver is None

    def _resolver(self, spec: ToolSpec) -> Callable[[Mapping[str, Any]], Sequence[str]] | None:
        return spec.resolver

    # ---- the plan -----------------------------------------------------------------------
    def plan(self, spec: ToolSpec, console: str | None, kwargs: Mapping[str, Any] | None = None) -> Plan:
        """Pick the slot(s) of one call (nothing is sent here)."""
        if spec.name in JOB_TOOLS or spec.name in RECIPE_TOOLS:
            return self._plan_owner(spec, console, kwargs or {})
        resolver = self._resolver(spec)
        if resolver is not None:
            found = list(resolver(self.slots))
            if not found:
                return Plan(refusal=refused(Reason.CONSOLE_REQUIRED, f"{spec.name} found no open run or group to take its console from"))
            return Plan(ids=[found[0]])
        if spec.name in NO_CONSOLE_TOOLS:
            return Plan(ids=[self.primary.console_id])
        fan = spec.name in FAN_OUT_TOOLS
        if console is not None:
            if console not in self.configured:
                return Plan(refusal=refused(Reason.CONSOLE_UNKNOWN, "that console id is not configured; n3ds_status lists the ids"))
            if console not in self.slots:
                if fan:  # a disabled console may be the one last pressed: it gets the neutral packet only
                    return Plan(disabled=[console])
                return Plan(refusal=refused(Reason.CONSOLE_DISABLED, f"{console} is configured but not enabled"))
            return Plan(ids=[console])
        if fan and (len(self.configured) > 1 or len(self.slots) > 1):
            return Plan(ids=list(self.slots), disabled=[c for c in self.configured if c not in self.slots], fan=True)
        if len(self.slots) == 1:
            return Plan(ids=[self.primary.console_id])
        if spec.name in ("n3ds_status", "n3ds_now"):
            return Plan(summary=spec.name.removeprefix("n3ds_"))
        if spec.name == "n3ds_release":
            return Plan(ids=list(self.slots), fan=True, summary="release")
        if spec.name == "n3ds_run_end":
            open_runs = [cid for cid, slot in self.slots.items() if slot.wiring.console.run.current() is not None]
            if len(open_runs) > 1:
                return Plan(refusal=refused(Reason.CONSOLE_REQUIRED, "more than one run is open; name the console"))
            return Plan(ids=[open_runs[0] if open_runs else self.primary.console_id])
        return Plan(refusal=refused(Reason.CONSOLE_REQUIRED, f"{len(self.slots)} consoles are enabled: name one with console= ({', '.join(self.slots)})"))

    def _plan_owner(self, spec: ToolSpec, console: str | None, kwargs: Mapping[str, Any]) -> Plan:
        """S5 and S7: a tool that acts on something a slot owns (a folder copy, an open recipe run). ``console`` names the slot; without
        it the one slot that owns the thing is used, and none or several is a refusal that says so."""
        if spec.name in JOB_TOOLS:
            job_id = str(kwargs.get("job_id") or "")
            owners = job_resolver(self.slots, job_id)
            what = f"folder copy {job_id!r}" if job_id else "a folder copy"
            nothing = f"no console holds {what}"
        else:
            owners = recipe_resolver(self.slots)
            what, nothing = "an open recipe run", f"{spec.name} found no open run or group to take its console from"
        if console is not None:
            if console not in self.configured:
                return Plan(refusal=refused(Reason.CONSOLE_UNKNOWN, "that console id is not configured; n3ds_status lists the ids"))
            if console not in self.slots:
                return Plan(refusal=refused(Reason.CONSOLE_DISABLED, f"{console} is configured but not enabled"))
            return Plan(ids=[console])
        if len(owners) == 1:
            return Plan(ids=owners)
        if not owners:
            if spec.name in JOB_TOOLS and len(self.slots) == 1:
                return Plan(ids=[self.primary.console_id])  # the tool itself says there is no such job
            return Plan(refusal=refused(Reason.BAD_ARGUMENT if spec.name in JOB_TOOLS else Reason.CONSOLE_REQUIRED, nothing))
        return Plan(refusal=refused(Reason.CONSOLE_REQUIRED, f"{', '.join(owners)} each hold {what}: name one with console="))

    # ---- the call -----------------------------------------------------------------------
    async def call(self, spec: ToolSpec, kwargs: Mapping[str, Any], console: str | None, tool_use_id: str | None, *, by_client: bool = False) -> ToolResult:
        """One tool call: fence once (SAFETY and CONSOLE only), pick the slot(s), run. ``by_client`` is True only for a call the client made
        itself (the MCP tool function in ``registry.py``); it reaches a single-slot tool body on the fence token and nowhere else."""
        token: FenceToken | None = None
        if spec.kind is not Kind.LOCAL:
            checked = await self.primary.gate.fence_check(spec, tool_use_id)
            if isinstance(checked, ToolResult):
                return checked
            token = checked
        if spec.name == "n3ds_run_start" and kwargs.get("consoles") is not None:  # R2-N11: a group, checked and opened here
            if console is not None:
                return refused(Reason.BAD_ARGUMENT, "name consoles or console, not both")
            return await self.group_runs.start(str(kwargs.get("label", "run")), kwargs.get("consoles"))
        if spec.name == "n3ds_run_end":
            if self.group_runs.wants_group_end(kwargs, console):
                return await self.group_runs.end(spec, kwargs, tool_use_id, token)
            if (held := self.group_runs.member_refusal(console)) is not None:
                return held
        if spec.name == GROUP_TOOL:  # MC-3: every member's gate with this call's one token, then the group tool's own steps
            if console is not None:
                return refused(Reason.BAD_ARGUMENT, "n3ds_group takes its consoles from the group file; it takes no console")
            if self.rebuilding:
                return refused(Reason.BUSY, "the server is still reading its saved state; ask again in a moment")
            return await self._group(spec, kwargs, tool_use_id, token)
        if spec.name == TOGETHER_TOOL:  # mc-together: each step passes its own console's gate with a step token of this one
            if console is not None:
                return refused(Reason.BAD_ARGUMENT, "n3ds_together names its consoles in plans; it takes no console")
            if self.rebuilding:
                return refused(Reason.BUSY, "the server is still reading its saved state; ask again in a moment")
            assert token is not None  # noqa: S101 - a CONSOLE tool always has its token here
            return await run_together(self, kwargs, tool_use_id, token)
        plan = self.plan(spec, console, kwargs)
        if plan.refusal is not None:
            return plan.refusal
        if self.rebuilding and spec.kind is Kind.CONSOLE:
            return refused(Reason.BUSY, "the server is still reading its saved state; ask again in a moment")
        if plan.summary in ("status", "now"):
            return await self._summary(spec, plan.summary)
        if plan.fan:
            return await self._fan(spec, kwargs, tool_use_id, token, plan)
        if plan.disabled and not plan.ids:
            return await self._fan(spec, kwargs, tool_use_id, token, plan)
        if token is not None:
            token.by_client = by_client
        return await self._run_on(self.slots[plan.ids[0]], spec, kwargs, tool_use_id, token)

    async def _group(self, spec: ToolSpec, kwargs: Mapping[str, Any], tool_use_id: str | None, token: FenceToken | None) -> ToolResult:
        """``n3ds_group`` (MULTI-CONSOLE 3.1): one fence record (the ``token``), every member's gate taken in id order all or none, the action
        bounded by its budget for this group's member count. A bound that runs out is UNKNOWN and latches every member (fail closed)."""
        assert token is not None  # noqa: S101 - a CONSOLE tool always has its token here
        args = {key: value for key, value in kwargs.items() if value is not None}
        action = str(args.pop("action", ""))
        gid = args.pop("gid", None)
        got = members_for(self, token, tool_use_id)(gid)
        if isinstance(got, ToolResult):
            return got
        found, members = got
        budget_s = action_budget_s({**args, "action": action}, len(members)) + FAN_GRACE_S
        tool = self.group_tool

        @contextlib.asynccontextmanager
        async def hold(ids: Sequence[str]) -> AsyncIterator[None]:
            async with hold_gates(self.slots, ids, token, tool_use_id):
                yield

        try:
            with anyio.fail_after(budget_s):
                return await tool.call(action, found, hold=hold, resolved=(found, members), **args)
        except FenceMismatch:
            return refused(Reason.FENCE_NO_RECORD, "the dispatcher's fence token does not match this call")
        except TimeoutError:
            text = f"n3ds_group {action} did not settle within {budget_s:.0f} s"
            for member in members:
                await self._latch(self.slots[member.console_id], text)
            return unknown(Reason.DEADLINE, text, latch=text)

    async def _run_on(self, slot: ConsoleSlot, spec: ToolSpec, kwargs: Mapping[str, Any], tool_use_id: str | None,
                      token: FenceToken | None) -> ToolResult:  # fmt: skip
        """Run ``spec`` on ``slot`` inside its console context. A stray latch on this id blocks a CONSOLE call until a human clears it."""
        if spec.kind is Kind.CONSOLE and slot.console_id != ONE_CONSOLE_ID and slot.gate.latch_reason() is None:
            blocked = consoles.enable_blocked_by(slot.console_id, judged=False)
            if blocked:
                text = "; ".join(f"{r.name}: {r.reason}" for r in blocked)
                return self._tag(slot, refused(Reason.LATCH_SET, f"{slot.console_id} has a latched record ({text}); {words.UNLOCK}"))
        if slot.registry.spec(spec.name) is None:
            return self._tag(slot, refused(Reason.INTERNAL, f"{spec.name} is not built for {slot.console_id}"))
        with using_console(slot.console_id):
            result = await slot.registry.invoke(spec.name, kwargs, tool_use_id, token)
        return self._tag(slot, result)

    def _tag(self, slot: ConsoleSlot, result: ToolResult) -> ToolResult:
        """Every reply names the console it went to once two or more are configured; with one the reply is as before."""
        if not self.multi:
            return result
        return dataclasses.replace(result, data={**result.data, "console": slot.console_id})

    # ---- the all-at-once forms ----------------------------------------------------------
    async def _fan(self, spec: ToolSpec, kwargs: Mapping[str, Any], tool_use_id: str | None, token: FenceToken | None,
                   plan: Plan) -> ToolResult:  # fmt: skip
        """B2/S9: one task per console, each slot's own path with the one token. No console is left out of the result; a slot whose
        stop does not settle in its bound is UNKNOWN for that console and latches it. One slow link never delays the others."""
        results: dict[str, ToolResult] = {}
        bound = spec.budget_for({}).deadline_s + FAN_GRACE_S

        async def one(cid: str) -> None:
            slot = self.slots[cid]
            try:
                if plan.summary == "release":  # no bound here: ``let_go`` bounds its own DISARM, and a slow one latches nothing
                    with using_console(cid):
                        results[cid] = await slot.gate.let_go()
                else:
                    with anyio.fail_after(bound):
                        results[cid] = await self._run_on(slot, spec, kwargs, tool_use_id, token)
            except TimeoutError:
                text = f"{spec.name} did not settle within {bound:.0f} s on {cid}"
                await self._latch(slot, text)
                results[cid] = unknown(Reason.DEADLINE, text, latch=text)
            except Exception as exc:  # noqa: BLE001 - one console's fault never hides the others
                LOG.exception("%s on %s raised", spec.name, cid)
                text = f"{spec.name} on {cid} raised {type(exc).__name__}"
                await self._latch(slot, text)
                results[cid] = unknown(Reason.INTERNAL, text, latch=text)

        async def bare(cid: str) -> None:
            try:
                if self._neutral_for is None:
                    raise OSError("no direct neutral is available")
                with using_console(cid):
                    await self._neutral_for(cid)()
                results[cid] = ok(f"neutral sent; {cid} is not enabled, so nothing else was done")
            except Exception as exc:  # noqa: BLE001 - reported for that console, the others go on
                results[cid] = failed(Reason.LINK_UNREACHABLE, f"neutral to {cid} failed: {type(exc).__name__}")

        async with anyio.create_task_group() as tasks:
            for cid in plan.ids:
                tasks.start_soon(one, cid)
            for cid in plan.disabled:
                tasks.start_soon(bare, cid)
        return self._merge(spec, results, [*plan.ids, *plan.disabled])

    async def _latch(self, slot: ConsoleSlot, text: str) -> None:
        with anyio.CancelScope(shield=True):
            try:
                await slot.gate.latch_from_task(slot.console_id, Reason.DEADLINE, text)
            except Exception:  # noqa: BLE001 - the pending record is the fallback inside latch_from_task
                LOG.exception("latch of %s failed", slot.console_id)

    def _merge(self, spec: ToolSpec, results: Mapping[str, ToolResult], order: Sequence[str]) -> ToolResult:
        """One result listing every console with its own kind; the call's kind is the worst of them."""
        lines, per = [], {}
        for cid in order:
            got = results[cid]
            lines.append(f"{cid}: {got.cls.value}{'' if got.reason is None else ' ' + got.reason.value}: {got.text}".rstrip(": "))
            per[cid] = {"class": got.cls.value, "reason": None if got.reason is None else got.reason.value}
        worst = min((results[c] for c in order), key=lambda r: _WORST.index(r.cls))
        latch = next((results[c].latch for c in order if results[c].latch), None)
        return ToolResult(worst.cls, worst.reason, "\n".join(lines), {"consoles": per}, latch)

    async def _summary(self, spec: ToolSpec, kind: str) -> ToolResult:
        """``n3ds_status`` / ``n3ds_now`` with no console and two or more enabled (N1): LOCAL, no lock, no gate, nothing sent."""
        if kind == "now":
            per: dict[str, Any] = {}
            for cid, slot in self.slots.items():
                with using_console(cid):
                    per[cid] = (await slot.registry.invoke("n3ds_now", {})).data
            first = next(iter(per.values()))
            return ok("host and console clocks", host_utc=first.get("host_utc"), consoles=per)
        from threeds_mcp.unattended import switch  # noqa: PLC0415 - deferred, as in tools.py

        seen: dict[str, presence.Presence] = {}

        async def look(cid: str) -> None:
            slot = self.slots.get(cid)
            routes = None if slot is None else slot.wiring.routes
            host = consoles.host_of(cid) if slot is None else getattr(routes, "lan_host", None)
            seen[cid] = await presence.look(host, routes)

        async with anyio.create_task_group() as tasks:  # one ping each, side by side
            for cid in self.configured:
                tasks.start_soon(look, cid)
        text = "; ".join(f"{cid}: {seen[cid].words()}{'' if cid in self.slots else ' (not enabled)'}" for cid in self.configured)
        lines = [self._status_line(cid, seen[cid]) for cid in self.configured]
        return ok(text, consoles=lines, problems=self.problems, unattended=switch.status_fields())

    def _status_line(self, cid: str, seen: presence.Presence) -> dict[str, Any]:
        slot = self.slots.get(cid)
        if slot is None:
            return {"id": cid, "enabled": False, **seen.fields()}
        latch = slot.gate.latch_reason()
        holder = slot.gate.lock.holder()
        return {"id": cid, "enabled": True, "inert": slot.wiring.console.calibration.inert,
                **seen.fields(),
                "latched": latch is not None, "latch_reasons": 0 if latch is None else 1,
                "lock": "free" if holder is None else f"held by pid {holder.pid}"}  # fmt: skip

    def status_section(self) -> dict[str, Any]:
        """The ``consoles`` section of ``n3ds_status``: the set audit's problems and every latched record of an id with no slot
        (N8). Empty (so the reply is as before) when there is nothing to say."""
        stray = [{"id": r.console_id, "file": r.name, "reason": r.reason} for r in consoles.stray_latches()]
        if not self.problems and not stray and not self.multi:
            return {}
        data: dict[str, Any] = {"configured": self.configured, "enabled": list(self.slots)}
        if self.problems:
            data["problems"] = self.problems
        if stray:
            data["stray_latches"] = stray
        return {"consoles": data}
