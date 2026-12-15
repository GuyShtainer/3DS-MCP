"""The ``hbldr`` route of ``n3ds_3dsx_run`` (KIT-PLAN 2.K4b): a ``.3dsx`` started by the homebrew loader, with a catch.

After the scan and the human's yes (R10, done by the tool before this module runs):

1. put the file to ``/3ds-mcp/kit/hb/<sha256>.3dsx`` over the link (a bulk job when over ``TRANSFER_CAP_BYTES``);
2. the kit app's ``hbldr_target`` (path and argv);
3. the fence opens ONE ``vRun`` of the host title for this run, and ``LaunchArming`` starts it with a catch (R1.11).

A bulk put disarms input and the debugger first (``link/armctl.release_link_armed``), so the start after it re-arms both: each
re-arm may take up to ``ARM_STEP_S``, so the tool's budget adds ``2 * ARM_STEP_S`` for a bulk put (N8) and the reply says so.
This module talks to a ``KitFiles``-style seam only; it writes no transport. Whether the target holds from the kit app's exit
until the start is UNVERIFIED (HK2-6): the tool sets it and starts at once.
"""

from __future__ import annotations

import hashlib
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol

from threeds_mcp.gdb.hostfence import HostFence, is_host
from threeds_mcp.gdb.policy import normalise
from threeds_mcp.kit.client import HB_ARGV_MAX, HB_FOLDER
from threeds_mcp.server.linkarm import ARM_STEP_S
from threeds_mcp.server.results import Failed, Reason, Refused, ToolResult, failed, ok, refused

TRANSFER_CAP_BYTES = 1024 * 1024  # files/tools.py LINK_PUT_CAP_BYTES: one link put; a bigger file is a bulk job
REARM_ALLOWANCE_S = 2 * ARM_STEP_S  # input and the debugger, each re-armed by the start after a bulk put
REARM_NOTE = "re-armed after the put"


def is_bulk(size: int) -> bool:
    return size > TRANSFER_CAP_BYTES


def extra_budget_s(size: int) -> float:
    """The seconds a put of ``size`` bytes adds to the tool's budget: both re-arms when it is a bulk job, none otherwise."""
    return REARM_ALLOWANCE_S if is_bulk(size) else 0.0


class HbFiles(Protocol):
    async def put(self, session: Any, path: str, data: bytes) -> None:
        """Put ``data`` at the SD path over the link (the seam; a Refused, Failed or Unknown ends the tool)."""
        ...


class KitTarget(Protocol):
    async def hbldr_target(self, session: Any, path: str, argv: str = "") -> Any: ...


class StartArming(Protocol):
    async def launch(self, session: Any, manifest: Any, *, catch: bool = False) -> Any: ...


class HostRunState:
    """What route 2 (a start by HOME, then ``n3ds_catch_attach``) needs: the processes that existed when the target was set, kept per
    run. ``check_attach`` REFUSES a pid that ran before the target set and any attach in a run that set no target."""

    def __init__(self, run_id_of: Callable[[], str | None]) -> None:
        self._run_id_of = run_id_of
        self._runs: dict[str, frozenset[int]] = {}

    def record(self, pids: frozenset[int]) -> None:
        run = self._run_id_of()
        if run is not None:
            self._runs[run] = pids

    def before(self) -> frozenset[int] | None:
        """The pid set for ``GdbClient.attach(before=...)``: None when this run set no target (that attach is REFUSED)."""
        run = self._run_id_of()
        return self._runs.get(run) if run is not None else None

    def check_attach(self, pid: int) -> None:
        before = self.before()
        if before is None:
            raise Refused(Reason.CATCH_ATTACH_OLD, "no hb:ldr target was set in this run: another run's process is never attached")
        if pid in before:
            raise Refused(Reason.CATCH_ATTACH_OLD, "that process ran before the hb:ldr target was set; only a process started after it is attached")


@dataclass
class HbldrRoute:
    kit: KitTarget
    files: HbFiles
    arming: StartArming
    fence: HostFence
    host: Callable[[], Any | None]  # the manifest of kind hbldr_host, or None
    processes: Callable[[], Awaitable[list[Any]]]
    state: HostRunState

    async def run(self, session: Any, data: bytes, arguments: list[str], name: str) -> ToolResult:
        manifest = self.host()
        if manifest is None or not is_host(manifest):
            return refused(Reason.BAD_ARGUMENT, "no manifest of kind hbldr_host: the loader's host title is not named (the doctor checks it is installed)")
        if any(" " in a for a in arguments):
            return refused(Reason.BAD_ARGUMENT, "route hbldr passes arguments to the kit app as one space-joined line: an argument may not hold a space")
        sha = hashlib.sha256(data).hexdigest()
        sd_path = f"{HB_FOLDER}/{sha}.3dsx"
        argv = " ".join([sd_path, *arguments])
        if len(argv) > HB_ARGV_MAX:
            return refused(Reason.BAD_ARGUMENT, f"the path and arguments are {len(argv)} characters; the kit takes at most {HB_ARGV_MAX}")
        host_key = normalise(manifest.process_name)
        try:
            self.fence.require_run()  # before the put: a start that can never be allowed is not worth a transfer
            await self.files.put(session, sd_path, data)
            before = frozenset(p.pid for p in await self.processes())
            await self.kit.hbldr_target(session, sd_path, argv)
            self.state.record(before)
            self.fence.allow_start(host_key)  # only now: the kit app's hbldr_target returned OK in this run
            try:
                proc = await self.arming.launch(session, manifest, catch=True)
            except BaseException:  # a Refused, a FAILED arm before ``take_start``, an Unknown: the permit is not left lying
                self.fence.revoke_start(host_key)
                raise
        except Refused as exc:
            return refused(exc.reason, exc.text)
        except Failed as exc:
            return failed(exc.reason, exc.text)
        bulk = is_bulk(len(data))
        note = f"{name} put as sdmc:{sd_path}, target set, host started with a catch"
        return ok(note + (f"; {REARM_NOTE}" if bulk else ""), route="hbldr", sd_path=f"sdmc:{sd_path}", sha256=sha, bulk=bulk,
                  pid=getattr(proc, "pid", None), stdout="in the catch log (n3ds_catch_end)", rearmed=bulk)


__all__ = ["HbldrRoute", "HostRunState", "extra_budget_s", "is_bulk", "REARM_NOTE", "TRANSFER_CAP_BYTES"]
