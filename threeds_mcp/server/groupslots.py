"""``n3ds_group`` bound to the console slots (MULTI-CONSOLE 3.1, R2-B2; MC-3 part 2).

* ``SlotMember`` is ``MemberOps`` over one ``ConsoleSlot``: each step is an existing tool (``n3ds_put``, ``n3ds_launch``, ``n3ds_keep_awake``,
  ``n3ds_kill``, ``n3ds_net_release``, ``n3ds_get``, ``n3ds_rm``, ``n3ds_preflight``) run through ``Dispatcher._run_on`` on that slot with a step
  token derived from the call's one ``FenceToken``. There is no second path to a console: every step passes that slot's gate.
* ``hold_gates`` takes every member's gate in id order with the one token, all or none (``Gate.hold``): a busy member is ``Busy`` naming it and
  the gates already taken are let go.
* ``group_spec`` is the registry entry (CONSOLE kind, no ``console`` argument, resolver from the group files, per-action budgets).
  The dispatcher runs the call itself (its hook); the spec's own body is only reached by a registry with no dispatcher, which refuses.
"""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from threeds_mcp import consoles
from threeds_mcp.config import using_console
from threeds_mcp.run import group as g
from threeds_mcp.run.grouptool import BAD_NAME, RUN_NAME, Busy, MemberOps, ReleaseOutcome
from threeds_mcp.server import groupfiles
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import FenceToken, GateBusy, GateSession
from threeds_mcp.server.linktools import RELEASE_GROUP
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.testapp import TEST_APP_NAME

if TYPE_CHECKING:
    from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher

GROUP_TOOL = "n3ds_group"
PEER_DIR = "sdmc:/3ds-mcp/testapp"  # the folder the test app reads its run file from and writes its evidence to (testapp/source/peerctr.c)
MEMBERS_MAX = 6
GET_BUDGET_S = 20  # one 256 KiB evidence get, for the verdict's budget
ACTIONS = ("prepare", "release", "verdict")


class FenceMismatch(Exception):
    """The dispatcher's fence token is not this call's (``Gate.hold`` refused it). Its own type, so an OS ``PermissionError`` from a step is never
    read as a fence refusal (MC-23 M3-4)."""


def group_budget(args: Mapping[str, Any]) -> ToolBudget:
    """The call's worst case with six members (the plan's 180 s, 90 s and about 150 s at the defaults); the dispatcher bounds a real call with its
    own members' count (``action_budget_s``)."""
    return ToolBudget.of(action_budget_s(args, MEMBERS_MAX))


def action_budget_s(args: Mapping[str, Any], members: int) -> float:
    """``prepare`` members x (10 s fit + P) + 30 s; ``release`` members x (5 s STATUS + B) + 30 s; ``verdict`` members x the get's budget + 30 s."""
    action = args.get("action")
    if action == "release":
        return float(g.release_budget_s(members, _int(args.get("b_s"), g.B_DEFAULT_S)))
    if action == "verdict":
        return float(g.verdict_budget_s(members, GET_BUDGET_S))
    return float(g.prepare_budget_s(members, _int(args.get("p_s"), g.P_DEFAULT_S)))


def _int(value: Any, default: int) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else default


def group_resolver(slots: Mapping[str, Any], root: Any = None) -> list[str]:
    """R2-N10: the members of the one open group (its group file), in id order; none or several open groups: nothing found (the dispatcher
    then names the group by its ``gid`` argument)."""
    groups = groupfiles.list_groups(root)[0]
    return sorted(m for m in groups[0].members if m in slots) if len(groups) == 1 else []


async def _stub(session: GateSession, action: str, gid: str | None = None, transport: str | None = None, minutes: int | None = None,
                script: list[str] | None = None, roles: dict[str, str] | None = None, p_s: int | None = None, b_s: int | None = None,
                gap_s: int | None = None, launch: bool | None = None, loss_pct: float | None = None) -> ToolResult:
    """Run the timed part of an open group run (CONSOLE; takes no `console`: its consoles are the members of the group `n3ds_run_start`
    opened, named by `gid` when more than one group is open). `action` is one of:
    prepare: the clock fit and pre-check on every member, then per member in id order the run file put, launch, detach and keep awake, each
      member inside P seconds (`p_s` 5 to 30, default 15). Needs `transport` (sock or uds), `minutes` (1 to 25 for uds), `script` (steps such
      as "echo 200 64", "hold 30") and `roles` (console id to host or join, exactly one host). Optional `b_s` (2 to 15, default 5), `gap_s`
      (20 to 120, default 60), `launch` (false: no run file and no launch), `loss_pct`. Returns the times and the deadline for `release`.
    release (uds only): per member in id order, a boot-count check, then NET_RELEASE with a reply bound of `b_s`. After the deadline it is
      REFUSED group_late, and the waiting apps may still run (press HOME, tap Close, confirm, on each console). No reply within the bound is UNKNOWN and latches that member.
    verdict: reads each member's evidence file and gives PASS, FAIL or UNPROVEN with a reason per member; refused while a member is away.
    A stopped sequence asks each started app to close, but only a person closes it: afterwards the test app may still run on each console:
      press HOME, tap Close, confirm.
    Every action takes every member's gate at once, all or none (busy: REFUSED naming the member, nothing sent)."""
    return refused(Reason.INTERNAL, "n3ds_group runs through the slot dispatcher only")


def group_spec() -> ToolSpec:
    """The registry entry of ``n3ds_group`` (group ``all``): CONSOLE kind, no ``console`` argument, resolver from the group files."""
    return ToolSpec(GROUP_TOOL, _stub, Kind.CONSOLE, _stub.__doc__ or "", group_budget, resolver=group_resolver)


# ---- admission: every member's gate, in id order, with the one token -------------------------------------------------------------------
@contextlib.asynccontextmanager
async def hold_gates(slots: Mapping[str, Any], ids: Sequence[str], token: FenceToken, tool_use_id: str | None) -> AsyncIterator[None]:
    """Take each member's gate in id order with ``token``, all or none: ``Busy`` naming the first member that was busy, with the gates already
    taken let go (the stack unwinds); ``FenceMismatch`` when the token is not this call's."""
    async with contextlib.AsyncExitStack() as stack:
        for cid in sorted(ids):
            try:
                await stack.enter_async_context(slots[cid].gate.hold(token, GROUP_TOOL, tool_use_id))
            except GateBusy as exc:
                raise Busy(cid) from exc
            except PermissionError as exc:  # the gate's own refusal of a token that is not this call's
                raise FenceMismatch(str(exc)) from exc
        yield


def members_for(dispatcher: Dispatcher, token: FenceToken, tool_use_id: str | None,
                clock: Callable[[], float] = time.time) -> Callable[[str | None], tuple[str, list[MemberOps]] | ToolResult]:
    """GroupTool's ``members``: the open group named by ``gid`` (or the only one), its members as ``SlotMember``s for this call."""

    def find(gid: str | None) -> tuple[str, list[MemberOps]] | ToolResult:
        groups = groupfiles.list_groups(dispatcher.group_runs._root)[0]  # noqa: SLF001 - the one root the group runs use
        if gid:
            group = next((x for x in groups if x.gid == gid), None)
            if group is None:
                return refused(Reason.CONSOLE_REQUIRED, f"no open group {gid}; start one with n3ds_run_start consoles=[...]")
        elif len(groups) == 1:
            group = groups[0]
        elif not groups:
            return refused(Reason.CONSOLE_REQUIRED, "n3ds_group found no open group run to take its consoles from")
        else:
            return refused(Reason.CONSOLE_REQUIRED, f"{len(groups)} groups are open; name one with gid ({', '.join(x.gid for x in groups)})")
        missing = [m for m in group.members if m not in dispatcher.slots]
        if missing:
            return refused(Reason.CONSOLE_DISABLED, f"{', '.join(missing)} of group {group.gid} has no slot in this server")
        return group.gid, [SlotMember(dispatcher, cid, group.gid, token, tool_use_id, clock) for cid in sorted(group.members)]

    return find


class SlotMember:
    """``MemberOps`` over one slot. Every step is a tool run through the dispatcher's ``_run_on`` (that slot's gate, in its console context)."""

    def __init__(self, dispatcher: Dispatcher, console_id: str, gid: str, token: FenceToken, tool_use_id: str | None,
                 clock: Callable[[], float] = time.time) -> None:  # fmt: skip
        self.console_id = console_id
        self._d, self._gid, self._token, self._use_id, self._clock = dispatcher, gid, token, tool_use_id, clock

    @property
    def _slot(self) -> ConsoleSlot:
        return self._d.slots[self.console_id]

    async def _tool(self, name: str, **kwargs: Any) -> ToolResult:
        spec = self._slot.registry.spec(name)
        if spec is None:
            return refused(Reason.INTERNAL, f"{name} is not built for {self.console_id}")
        return await self._d._run_on(self._slot, spec, kwargs, self._use_id, self._token.for_step(name))  # noqa: SLF001

    # ---- the pre-check and the clock ---------------------------------------------------------------------------------------------
    async def precheck(self) -> str | None:
        slot = self._slot
        with using_console(self.console_id):
            if (latch := slot.gate.latch_reason()) is not None:
                return f"{self.console_id} is latched ({latch})"
        if await self.is_away():
            return f"{self.console_id} is away on a release"
        if slot.gate._catch_probe():  # noqa: SLF001 - a live catch holds the debugger: the launch would be refused after the others were sent to (M3-4)
            return f"{self.console_id} has a catch session live; end it before a group run"
        got = await self._tool("n3ds_preflight")
        if got.cls is not ResultClass.OK:
            return f"{self.console_id}: preflight {got.cls.value}: {got.text}"
        return None

    async def _status(self) -> tuple[float, float, dict[str, Any]]:
        sent = self._clock()
        got = await self._tool("n3ds_preflight")  # one authenticated STATUS (readings carry the tick and the boot count), a no-go still has them
        back = self._clock()
        data = got.data
        if not isinstance(data.get("ticks"), int) or not isinstance(data.get("boot_count"), int):
            raise g.GroupError("BAD_ARGUMENT", f"{self.console_id}: no STATUS reading ({got.cls.value}: {got.text})")
        return sent, back, data

    async def status_sample(self) -> g.StatusSample:
        sent, back, data = await self._status()
        return g.StatusSample(sent, back, int(data["ticks"]), int(data["boot_count"]))

    async def boot_count(self) -> int:
        return int((await self._status())[2]["boot_count"])

    # ---- the run file, launch and the rest -----------------------------------------------------------------------------------------
    async def clear_stale(self) -> None:
        for name in (RUN_NAME, BAD_NAME):  # ruling Q2: an old file is gone before this run starts; an absent one is no problem
            await self._tool("n3ds_rm", path=f"{PEER_DIR}/{name}")

    async def put_run_file(self, text: str) -> ToolResult:
        with using_console(self.console_id):
            info = self._slot.wiring.console.run.current()
        if info is None:
            return refused(Reason.BAD_ARGUMENT, f"{self.console_id} has no open run to keep the run file in")
        local = Path(info.folder) / RUN_NAME
        local.write_text(text, encoding="utf-8")
        return await self._tool("n3ds_put", local=str(local), path=f"{PEER_DIR}/{RUN_NAME}")

    async def launch(self) -> ToolResult:
        return await self._tool("n3ds_launch", app=TEST_APP_NAME, catch=False)

    async def detach(self) -> ToolResult:
        """A launch with catch=false never attaches the debugger, so there is nothing to detach (the link route; ``n3ds_launch`` arms only for a catch)."""
        return ok(f"{self.console_id}: no debugger is attached by the launch; nothing to detach")

    async def keep_awake(self, minutes: int) -> ToolResult:
        return await self._tool("n3ds_keep_awake", on=True, minutes=minutes)

    async def close_app(self) -> None:
        await self._tool("n3ds_kill", target=TEST_APP_NAME)

    async def delete_run_file(self) -> None:
        await self._tool("n3ds_rm", path=f"{PEER_DIR}/{RUN_NAME}")

    async def peer_address(self) -> str | None:
        return consoles.host_of(self.console_id)

    async def release_send(self, minutes: int, bound_s: float) -> ReleaseOutcome:
        mark = RELEASE_GROUP.set((bound_s, self._gid))  # n3ds_net_release then waits at most B, never settles, and writes the gid into its L5 record
        try:
            got = await self._tool("n3ds_net_release", minutes=minutes)
        finally:
            RELEASE_GROUP.reset(mark)
        return {ResultClass.OK: ReleaseOutcome.OK, ResultClass.REFUSED: ReleaseOutcome.REFUSED,
                ResultClass.FAILED: ReleaseOutcome.FAILED}.get(got.cls, ReleaseOutcome.NO_REPLY)  # UNKNOWN: no reply within B

    async def latch(self, text: str) -> None:
        await self._slot.gate.latch_from_task(self.console_id, Reason.LINK_UNSETTLED, text)

    async def latch_reason(self) -> str | None:
        with using_console(self.console_id):
            return self._slot.gate.latch_reason()

    async def is_away(self) -> bool:
        watch = getattr(self._slot.wiring, "release", None)
        if watch is None or not watch.away():
            return False
        with using_console(self.console_id):
            got = await watch.judge(self.latch)
        return got is not None and got.cls is ResultClass.REFUSED  # still away; a return settles the record, a late one latches

    async def read_file(self, name: str) -> bytes | None:
        got = await self._tool("n3ds_get", path=f"{PEER_DIR}/{name}")
        saved = got.data.get("saved_to") if got.cls is ResultClass.OK else None
        if not saved:
            return None
        return await _read_head(Path(saved), g.EVIDENCE_FILE_MAX + 1)


async def _read_head(path: Path, limit: int) -> bytes:
    import anyio  # noqa: PLC0415

    def read() -> bytes:
        with path.open("rb") as handle:
            return handle.read(limit)

    return await anyio.to_thread.run_sync(read)
