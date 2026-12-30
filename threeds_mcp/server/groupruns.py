"""The group form of ``n3ds_run_start`` and ``n3ds_run_end`` (MULTI-CONSOLE 3.1, R2-N11, R2-S7), run by the dispatcher.

Start: ``n3ds_run_start`` is SAFETY, so it has no latch check of its own; this body checks every member BEFORE anything is written (a
latched, away or unknown one refuses the whole call), writes the group file (L2, fsync and rename), takes every member's machine lock
all or nothing in id order, then opens one run per member under the group id. A failure after the file went down undoes what was done
(runs closed UNPROVEN, locks given back, the file deleted); nothing stays half open.

End: every member's run is closed; REFUSED ``member_away`` while a member holds a release record that is neither returned nor latched;
the group file is deleted last, only when every member closed. A group marked ``unproven`` (server restarted) is closed with UNPROVEN or
FAIL only.
"""

from __future__ import annotations

import logging
import os
import time
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any

from threeds_mcp import consoles
from threeds_mcp.config import using_console
from threeds_mcp.run.transcript import RecordError, RunRefused
from threeds_mcp.server import groupfiles
from threeds_mcp.server.latchfiles import POWER_FILE
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused

if TYPE_CHECKING:
    from threeds_mcp.server.dispatch import Dispatcher

LOG = logging.getLogger("threeds_mcp.server")
_WORST = (ResultClass.UNKNOWN, ResultClass.FAILED, ResultClass.REFUSED, ResultClass.OK)


class GroupRuns:
    def __init__(self, dispatcher: Dispatcher, *, root: Any = None) -> None:
        self._d = dispatcher
        self._root = root
        self.session = f"{os.getpid()}-{int(time.time())}"

    # ---- start ---------------------------------------------------------------------------
    async def start(self, label: str, ids_in: Any) -> ToolResult:
        d = self._d
        if not isinstance(ids_in, list) or len(ids_in) < 2 or not all(isinstance(i, str) for i in ids_in) or len(set(ids_in)) != len(ids_in):
            return refused(Reason.BAD_ARGUMENT, "consoles is a list of two or more different console ids")
        ids = sorted(ids_in)  # locks are always taken in id order
        for cid in ids:
            if cid not in d.configured:
                return refused(Reason.CONSOLE_UNKNOWN, f"{cid} is not configured; n3ds_status lists the ids")
            if cid not in d.slots:
                return refused(Reason.CONSOLE_DISABLED, f"{cid} is configured but not enabled")
        if d.rebuilding:
            return refused(Reason.BUSY, "the server is still reading its saved state; ask again in a moment")
        for cid in ids:  # 1: every member, before anything is written
            problem = await self._member_refusal(cid)
            if problem is not None:
                return problem
        gid = groupfiles.new_gid()
        try:  # 2: the group file, before any lock is pinned or run opened
            groupfiles.write_group(groupfiles.GroupFile(gid, tuple(ids), time.time(), self.session), self._root)
        except OSError as exc:
            return refused(Reason.STATE_DIR_UNUSABLE, f"the group file could not be written ({type(exc).__name__}); nothing was opened")
        taken: list[str] = []
        for cid in ids:  # 3: all or nothing
            lock = d.slots[cid].gate.lock
            was_held = lock.held
            holder = lock.acquire()
            if holder is not None:
                self._give_back(taken)
                groupfiles.delete_group(gid, self._root)
                return refused(Reason.LOCK_HELD, f"{cid}: the machine lock is held by pid {holder.pid} in {holder.session_dir}; nothing was opened")
            if not was_held:
                taken.append(cid)
        opened: dict[str, Any] = {}
        for cid in ids:  # 4: one run per member under the group id
            slot = d.slots[cid]
            try:
                with using_console(cid):
                    opened[cid] = slot.wiring.console.run.start(label, gid=gid)
            except (RunRefused, RecordError) as exc:
                self._undo(opened, taken, gid)
                text = getattr(exc, "text", str(exc))
                return refused(Reason.BUSY, f"{cid}: {text}; the group was not opened") if isinstance(exc, RunRefused) \
                    else failed(Reason.INTERNAL, f"{cid}: {text}; the group was not opened")  # fmt: skip
        return ok(f"group run {label} started", gid=gid, consoles=ids, runs={cid: info.label for cid, info in opened.items()})

    async def _member_refusal(self, cid: str) -> ToolResult | None:
        slot = self._d.slots[cid]
        with using_console(cid):
            latch = slot.gate.latch_reason()
            if latch:
                return refused(Reason.LATCH_SET, f"{cid} is latched ({latch}); nothing was opened")
            blocked = consoles.enable_blocked_by(cid, judged=False) if cid != "n1" else []
            if blocked:
                text = "; ".join(f"{r.name}: {r.reason}" for r in blocked)
                return refused(Reason.LATCH_SET, f"{cid} has a latched record ({text}); nothing was opened")
            watch = getattr(slot.wiring, "release", None)
            if watch is not None and watch.away():
                got = await watch.judge(self._latcher(cid))  # S1: latch this id now; a return settles the record; a console still away refuses; a late one is UNKNOWN
                if got is not None:
                    return got if got.cls is ResultClass.UNKNOWN else refused(Reason.RELEASED, f"{cid} is away on a release; nothing was opened")
            if (slot.gate.directory / POWER_FILE).exists():  # not a lock pin: the record has no end, any call on the console judges it
                return refused(Reason.POWERED_OFF, f"{cid} was sent a power off; a person switches it on, then one call on it judges that; nothing was opened")
            pinned = slot.gate.pin()
            if pinned is not None and pinned[0] == "group_open":
                return refused(Reason.GROUP_OPEN, pinned[1])
            if pinned is not None:  # a wireless-off in force
                return refused(Reason.RELEASED, f"{pinned[1]}; nothing was opened")
            if slot.wiring.console.run.current() is not None:
                return refused(Reason.BUSY, f"{cid} already has a run open; end it first")
        return None

    def _give_back(self, taken: list[str]) -> None:
        for cid in reversed(taken):
            self._d.slots[cid].gate.lock.release()

    def _undo(self, opened: Mapping[str, Any], taken: list[str], gid: str) -> None:
        for cid in opened:
            try:
                with using_console(cid):
                    self._d.slots[cid].wiring.console.run.end("UNPROVEN", "the group did not open")
            except Exception:  # noqa: BLE001 - the undo goes on; a leftover run is ended UNPROVEN by the next start
                LOG.exception("could not close %s's run after a failed group start", cid)
        self._give_back(taken)
        groupfiles.delete_group(gid, self._root)

    # ---- end -----------------------------------------------------------------------------
    def wants_group_end(self, kwargs: Mapping[str, Any], console: str | None) -> bool:
        """True when this ``n3ds_run_end`` closes a group: a ``gid`` was given, or no console was named and a group is open."""
        if kwargs.get("gid"):
            return True
        return console is None and bool(groupfiles.list_groups(self._root)[0])

    def member_refusal(self, console: str | None) -> ToolResult | None:
        """A plain ``n3ds_run_end`` of a console that is in an open group is refused: the group closes as one."""
        if console is None:
            return None
        groups = groupfiles.groups_of(console, self._root)
        if groups:
            return refused(Reason.GROUP_OPEN, f"{console} is in the open group {groups[0].gid}; end it with n3ds_run_end (no console, or gid)")
        return None

    async def end(self, spec: Any, kwargs: Mapping[str, Any], tool_use_id: str | None, token: Any) -> ToolResult:
        d = self._d
        groups = groupfiles.list_groups(self._root)[0]
        gid = kwargs.get("gid")
        if gid:
            group = next((g for g in groups if g.gid == gid), None)
            if group is None:
                return refused(Reason.BAD_ARGUMENT, f"no open group {gid}")
        elif len(groups) == 1:
            group = groups[0]
        elif not groups:
            return refused(Reason.BAD_ARGUMENT, "no group run is open")
        else:
            return refused(Reason.CONSOLE_REQUIRED, f"{len(groups)} groups are open; name one with gid ({', '.join(g.gid for g in groups)})")
        verdict = kwargs.get("verdict")
        if group.state == groupfiles.UNPROVEN and verdict == "PASS":
            return refused(Reason.BAD_ARGUMENT, f"group {group.gid} is marked UNPROVEN ({group.note}); end it with UNPROVEN or FAIL")
        members = [m for m in group.members if m in d.slots]
        for cid in members:  # a member away on a release (neither returned nor latched) keeps the group open
            slot = d.slots[cid]
            watch = getattr(slot.wiring, "release", None)
            if watch is not None and watch.away():
                with using_console(cid):
                    got = await watch.judge(self._latcher(cid))
                if got is not None and got.cls is ResultClass.REFUSED:
                    return refused(Reason.MEMBER_AWAY, f"{cid} is away on a release; the group stays open until it returns or is latched")
        if verdict == "PASS":
            for cid in members:
                with using_console(cid):
                    latch = d.slots[cid].gate.latch_reason()
                if latch:
                    return refused(Reason.LATCH_SET, f"PASS refused: {cid} is latched ({latch}); end the group with FAIL or UNPROVEN")
        results: dict[str, ToolResult] = {}
        for cid in members:
            slot = d.slots[cid]
            if slot.wiring.console.run.current() is None:  # a restart already ended it UNPROVEN
                continue
            results[cid] = await d._run_on(slot, spec, {k: v for k, v in kwargs.items() if k != "gid"}, tool_use_id, token)  # noqa: SLF001
        bad = {cid: r for cid, r in results.items() if r.cls is not ResultClass.OK}
        per = {cid: {"class": r.cls.value, "text": r.text} for cid, r in results.items()}
        if bad:
            worst = min(bad.values(), key=lambda r: _WORST.index(r.cls))
            text = "; ".join(f"{cid}: {r.cls.value} {r.text}" for cid, r in bad.items())
            return ToolResult(worst.cls, worst.reason, f"the group stays open ({text})", {"gid": group.gid, "consoles": per}, worst.latch)
        groupfiles.delete_group(group.gid, self._root)  # last: every member is closed
        return ok(f"group run ended {verdict}", gid=group.gid, consoles=per)

    def _latcher(self, cid: str):
        gate = self._d.slots[cid].gate

        async def latch(text: str) -> None:
            await gate.latch_from_task(cid, Reason.LINK_UNSETTLED, text)

        return latch
