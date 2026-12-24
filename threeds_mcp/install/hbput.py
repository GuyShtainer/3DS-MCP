"""The put seam of the ``hbldr`` route (KIT-PLAN 2.K4b join): ``HbFiles.put`` over the link, for one file at one name.

The route puts ``<sha256>.3dsx`` into the kit's hb folder and nothing else: this adapter refuses every other path before a byte is
sent (the generic file tools may only stat below the kit folder, so this is the one narrow door). A file up to
``LINK_PUT_CAP_BYTES`` is one link write. A bigger file is a bulk job through the server's ``TreeJobs``: it first stops what the
link armed (``release_link_armed_bits``, PLAN 2.5) and then runs the folder-copy machinery on a one-file plan; the route's start
after it re-arms input and the debugger. The adapter waits for the job, so the target is set only once the file is on the card. From the job's start to its end the session's
effect is marked pending, so a deadline or a cancel in the wait ends UNKNOWN and latched (the job may still be writing).
"""

from __future__ import annotations

import hashlib
import re
import shutil
import tempfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.files.tools import LINK_PUT_CAP_BYTES, LinkFiles
from threeds_mcp.files.treejob import LinkTreeOps, TreeJob, TreeJobs, preflight, scan_tree
from threeds_mcp.link import client as link
from threeds_mcp.link.armctl import after_disarm, release_link_armed_bits
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.kit.client import HB_FOLDER
from threeds_mcp.server import lastwrite
from threeds_mcp.server.linkrun import FILE_MARGIN_S, render
from threeds_mcp.server.results import Failed, Reason, Refused, ResultClass, ToolResult, Unknown, failed, ok, refused

HB_PATH = re.compile(re.escape(HB_FOLDER) + r"/[0-9a-f]{64}\.3dsx")
OWN_ROOT = "/3ds-mcp"


def ancestors_of(path: str) -> tuple[str, ...]:
    """``/3ds-mcp`` and every folder down to the one that holds ``path`` (the folders a small put makes when they are missing)."""
    folder = path.rsplit("/", 1)[0]
    found: list[str] = []
    while folder != OWN_ROOT and folder.startswith(OWN_ROOT + "/"):
        found.append(folder)
        folder = folder.rsplit("/", 1)[0]
    return (OWN_ROOT, *reversed(found))
JOB_POLL_S = 0.5


def raise_for(result: ToolResult) -> None:
    """Return on OK; else raise the exception of the result's class (the route and the gate end the tool on it)."""
    if result.cls is ResultClass.OK:
        return
    reason = result.reason or Reason.LINK_ERROR
    if result.cls is ResultClass.REFUSED:
        raise Refused(reason, result.text)
    if result.cls is ResultClass.UNKNOWN:
        raise Unknown(reason, result.text)
    raise Failed(reason, result.text)


class LinkHbFiles:
    """``HbFiles`` over the link (see the module text)."""

    def __init__(self, link_files: LinkFiles, jobs: TreeJobs, *, stage_dir: Callable[[], Path], latched: Callable[[], str | None] | None = None,
                 on_unknown: Callable[[str], None] | None = None, poll_s: float = JOB_POLL_S, allowed: re.Pattern[str] = HB_PATH,
                 where: str = f"{HB_FOLDER}/<sha256>.3dsx", tool: str = "n3ds_3dsx_run", kit_own: bool = True) -> None:
        self._files, self._jobs, self._stage_dir = link_files, jobs, stage_dir
        self._kit_own = kit_own  # both users of this seam (the hbldr route's /3ds-mcp/kit/hb names, the kit's plugins and mods) write below the kit's inbox, and ``allowed`` has matched the exact name: the wall's kit-folder rule is skipped
        self._allowed, self._where, self._tool = allowed, where, tool
        self._latched, self._on_unknown, self._poll_s = latched, on_unknown, poll_s

    async def put(self, session: Any, path: str, data: bytes) -> None:
        if not self._allowed.fullmatch(path):
            raise Refused(Reason.PATH_POLICY, f"this put writes only {self._where}; {path} is outside it")
        if not data:
            raise Refused(Reason.BAD_ARGUMENT, "an empty file is never put")
        runner = self._files.runner
        decision = await runner.decide(self._tool, link_only=True)
        if decision.refusal is not None:
            raise Refused(decision.refusal.reason or Reason.LINK_UNREACHABLE, decision.refusal.text or "the link route is refused")
        if len(data) > LINK_PUT_CAP_BYTES:
            await self._bulk(session, path, data, decision)
        else:
            await self._small(session, path, data, decision)

    # ---- one link write ---------------------------------------------------------------------------------------------
    async def _small(self, session: Any, path: str, data: bytes, decision: Any) -> None:
        files = self._files
        stood = [lastwrite.BEFORE_UNKNOWN]

        def look(lk: link.Link, budget_s: float) -> None:
            if files.wall("write", path, None, files.runner.grants.folders, kit_own=self._kit_own) is None:
                stood[0] = lastwrite.look_before(lambda: FsOps(lk).stat(path, min(budget_s, lastwrite.LOOK_BUDGET_S)))

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            ops = FsOps(lk)
            for folder in ancestors_of(path):
                found = ops.stat(folder, budget_s)
                if found.kind is link.ResultKind.OK:
                    continue
                if not (found.kind is link.ResultKind.FAILED and found.code == "not_found"):
                    return found
                if (refusal := files.wall("mkdir", folder, None, files.runner.grants.folders, kit_own=self._kit_own)) is not None:
                    return refusal
                session.mark_state_sent()  # a folder may exist from here: a later REFUSED is a FAILED (M1)
                made = ops.mkdir(folder, budget_s)
                if made.kind is not link.ResultKind.OK and not (made.kind is link.ResultKind.FAILED and made.code == "exists"):
                    return made
            if (refusal := files.wall("write", path, None, files.runner.grants.folders, kit_own=self._kit_own)) is not None:
                return refusal
            session.mark_state_sent()  # bytes may reach the card from here
            return ops.write(path, data, budget_s)

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is link.ResultKind.OK:
                return ok(f"put {path}", path=path)
            return render(settled, f"put {path}")

        result = await files.runner.run(session, self._tool, f"put {path}", call, decision=decision, render_with=done,
                                        margin_s=FILE_MARGIN_S, effect=f"put {path} may be under way on the console", look=look,
                                        wrote=lambda: lastwrite.note_put(lastwrite.here(), path, hashlib.sha256(data).hexdigest(), len(data), stood[0]))
        raise_for(result)

    # ---- a bulk job -------------------------------------------------------------------------------------------------
    async def _bulk(self, session: Any, path: str, data: bytes, decision: Any) -> None:
        files, runner = self._files, self._files.runner
        if (running := self._jobs.running()) is not None:
            raise Refused(Reason.BUSY, f"folder copy {running.job_id} is still running; wait for it or call n3ds_job_cancel")
        folder, name = path.rsplit("/", 1)
        stage = Path(tempfile.mkdtemp(prefix="hb-", dir=self._stage_dir()))
        try:
            (stage / name).write_bytes(data)
            plan, problems = await anyio.to_thread.run_sync(scan_tree, str(stage))
            if plan is None:
                raise Refused(Reason.BAD_ARGUMENT, f"the file cannot be staged: {'; '.join(problems[:3])}")

            def wall(op: str, target: str, grants: Any) -> link.Settled | None:
                return files.wall(op, target, None, grants, kit_own=self._kit_own)

            disarmed: list[int] = []
            started: list[TreeJob] = []

            def call(lk: link.Link, budget_s: float) -> link.Settled:
                problem, stopped = release_link_armed_bits(lk, budget_s, arm_carried=runner.arm_carried)  # PLAN 2.5: a bulk job disarms first
                disarmed.append(stopped)
                if problem is not None:
                    return after_disarm(problem, stopped)
                result = preflight(plan, folder, LinkTreeOps(lk), wall, runner.grants.folders)
                if result.refusal is not None:
                    return after_disarm(result.refusal, stopped)
                if result.failure is not None:
                    return result.failure
                if result.problems:
                    return after_disarm(link._refused("preflight", "; ".join(result.problems[:3])), stopped)
                return link.Settled(link.ResultKind.OK, "ok", "preflight", value=result)

            def done(settled: link.Settled) -> ToolResult:
                if settled.kind is not link.ResultKind.OK:
                    return render(settled, f"put {path}")
                job_lk = runner.open_link()
                if job_lk is None:
                    if disarmed and disarmed[0]:
                        return failed(Reason.LINK_NOT_PAIRED, "no link key is stored; before that the link's input or debugger was stopped (DISARM) and is off now")
                    return refused(Reason.LINK_NOT_PAIRED, "no link key is stored")
                ops = LinkTreeOps(job_lk, plan.root)
                job = TreeJob(self._jobs.new_id(), plan, folder, ops, wall=wall, grants=runner.grants.folders,
                              on_unknown=self._on_unknown, latched=self._latched)
                try:  # until the job notes its first file, a latch must not read the write before this one
                    lastwrite.note_unknown(lastwrite.here(), lastwrite.FILE_SLOT, "a folder copy is starting")
                except OSError:
                    ops.close()
                    return failed(Reason.STATE_DIR_UNUSABLE, f"put {path}: the note of the last write could not be kept on this Mac, so no file was sent"
                                  + ("; before that the link's input or debugger was stopped (DISARM) and is off now" if disarmed and disarmed[0] else ""))
                session.mark_state_sent()  # bytes may reach the card from the job's start on (M1)
                session.mark_effect_pending(f"bulk put {path} ({job.job_id}) may be under way on the console", Reason.LINK_UNSETTLED)  # H1
                try:
                    self._jobs.start(job)
                except BaseException:
                    session.clear_effect_pending()  # the job never started: nothing is writing
                    ops.close()
                    raise
                started.append(job)
                return ok(f"bulk put {job.job_id} started")

            result = await runner.run(session, self._tool, f"put {path}", call, decision=decision, render_with=done, margin_s=FILE_MARGIN_S)
            raise_for(result)
            job = started[0]
            while job.active:
                await anyio.sleep(self._poll_s)
            snap = job.snapshot()
            text = f"bulk put {job.job_id} ended {snap['state']}: {snap['message']}"
            if snap["state"] == "unknown":
                raise Unknown(Reason.LINK_UNSETTLED, text)  # the mark stays: the gate latches
            session.clear_effect_pending()  # done, failed, paused or cancelled: the job is no longer writing (a deadline or cancel in the wait left the mark)
            if snap["state"] == "done":
                return
            raise Failed(Reason.PARTIAL_TRANSFER, text)
        finally:
            shutil.rmtree(stage, ignore_errors=True)


__all__ = ["HB_PATH", "LinkHbFiles", "raise_for"]
