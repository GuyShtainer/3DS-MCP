"""The folder-copy tools: ``n3ds_tree_put``, ``n3ds_tree_get``, ``n3ds_job_status`` and ``n3ds_job_cancel`` (PLAN 6.6, acceptance test A2;
FULL-FTP-PLAN 4.8 for the copy from the card, which goes over FTP).

``n3ds_tree_put`` is a console tool: it checks the host folder, scans and hashes it, asks the walls and the console (read-only),
and then starts the copy as a background job with its own link, returning a job id. The job outlives the call. If it ends
UNKNOWN it latches the console (``console.guard.latch_pending``), like any other UNKNOWN. The two job tools are LOCAL: they only
read or flag the job, and send nothing to the console themselves.
"""

from __future__ import annotations

import dataclasses
import json
import re
import secrets
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.config import current_console_id, state_dir
from threeds_mcp.gdb.catch import catch_guard
from threeds_mcp.files.ftpconn import Absent, Fault
from threeds_mcp.files.ftpjob import FtpGetJob, JobRules, resume_target
from threeds_mcp.files.local import check_download_folder, check_download_targets, check_local_folder, default_put_sources, read_local
from threeds_mcp.files.paths import is_under, key
from threeds_mcp.files.policy import ftp_copy_refusal, is_save_name, wall_allows
from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.files.treejob import (
    LinkTreeOps,
    TreeJob,
    TreeJobs,
    TreePlan,
    bad_names,
    check_hash_list,
    preflight,
    scan_tree,
)
from threeds_mcp.link import client as link
from threeds_mcp.initcmd.write import server_checkout
from threeds_mcp.link.armctl import after_disarm, release_link_armed_bits
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.ftprun import FtpRunner, fault_result
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.linkrun import FILE_MARGIN_S, render
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

TREE_PUT_BUDGET = ToolBudget.of(120.0)  # the preflight: a status, one stat per file and a free-space read
TREE_GET_BUDGET = ToolBudget.of(60.0)  # one look at the card; the copy itself runs as a job
HASH_LIST_CAP = 4 * 1024 * 1024
LISTED = 20  # names shown in a refusal
_LINE = re.compile(r"^([0-9A-Fa-f]{40})[ \t]+\*?(.+)$")


def parse_hash_list(text: str) -> dict[str, str]:
    """``sha1sum`` lines (``<40 hex>  <relative path>``) to ``{path: sha1}``. Blank lines and ``#`` comments are skipped; any other
    line that does not parse is a ``ValueError`` naming its number (a half-read list must not pass as a short list)."""
    out: dict[str, str] = {}
    for number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = _LINE.match(line)
        if match is None:
            raise ValueError(f"hash list line {number} is not '<sha1>  <path>'")
        out[match.group(2).strip()] = match.group(1).lower()
    return out


def _shown(names: Sequence[str]) -> str:
    extra = f" (and {len(names) - LISTED} more)" if len(names) > LISTED else ""
    return "; ".join(names[:LISTED]) + extra


def default_download_folder() -> Path:
    """A new dated folder under ``runs`` of this server's checkout (git-ignored there), else under the state folder."""
    base = server_checkout() or state_dir()
    return base / "runs" / f"card-{time.strftime('%Y%m%d-%H%M%S')}-{secrets.token_hex(2)}"


def build_tree_tools(link_files: LinkFiles, console: Console, *, jobs: TreeJobs | None = None,
                     put_sources: Callable[[], Sequence[str]] = default_put_sources,
                     latched: Callable[[], str | None] | None = None,
                     on_unknown: Callable[[str], None] | None = None,
                     ftp: FtpRunner | None = None, records: Path | None = None,
                     on_unknown_read: Callable[[str], None] | None = None) -> list[ToolSpec]:
    """The folder-copy tool specs. ``ftp`` is this console's FTP road and ``records`` the folder of its open steps and done lists
    (None: the state folder); without ``ftp`` a copy from the card is REFUSED. ``jobs`` is the registry (a test passes its own). ``latched`` and ``on_unknown`` are the
    gate's hooks (``Gate.latch_reason``, ``Gate.latch_from_thread``): the job reads the latch before each change and an UNKNOWN
    latches through the gate. ``on_unknown_read`` is the same for the copy from the card, which wrote nothing there: its
    latch must not be checked as a last write (None: ``on_unknown``). Without them (a console with no gate) the job only writes the pending record and reads no latch."""
    registry = jobs or TreeJobs()
    own_id = current_console_id()  # the slot's id: the build runs inside ``using_console`` (MULTI-CONSOLE 2.2)
    runner = link_files.runner

    def run_folder() -> Path | None:
        info = console.run.current()
        return Path(info.folder) if info and Path(info.folder).is_dir() else None

    def mac_wall(op: str, path: str, grants: Sequence[str]) -> link.Settled | None:
        return link_files.wall(op, path, None, grants)

    def latch(reason: str) -> None:
        if on_unknown is not None:
            on_unknown(reason)
        else:
            console.guard.latch_pending(own_id, reason)

    async def n3ds_tree_put(session: GateSession, local: str, path: str, hash_list: str = "") -> ToolResult:
        """Copy a host folder to a folder on the SD card as a background job, over the link (needs the pairing and a granted
        folder). local: the host folder (the put allowlist applies; no links, special files or multiply linked files). path: the
        SD folder, for example /3ds/demo; it and the folders below it are made if missing. hash_list: optional host file of
        'sha1  relative path' lines (sha1sum format); the copy is refused if the folder does not match it. Returns a job id at once;
        poll n3ds_job_status. Files already on the card with the same SHA-256 are skipped and a part file is continued, so the same
        call made again resumes a copy that paused or was cancelled. The job ends with a read-back proof of every file and writes
        tree-report.json to the run folder when a run is open (without one, no report or manifest is written). Refused up front for a bad name, low space, a low battery, input or the debugger armed.
        A save of an app (every save path in its manifest, kept copies too, a folder that holds one, a `.sav`) is not changed while that app runs."""
        if (held := catch_guard(getattr(console, "gdb", None))) is not None:  # R1.7: a live catch holds the debugger
            return held
        if (running := registry.running()) is not None:
            return refused(Reason.BUSY, f"folder copy {running.job_id} is still running; wait for it or call n3ds_job_cancel")
        decision = await runner.decide("n3ds_tree_put", link_only=True)
        if decision.refusal is not None:
            return decision.refusal
        target = link_files.path(path)
        try:
            real = check_local_folder(local, run_folder=run_folder(), sources=put_sources())
            listed = None
            if hash_list:
                raw = await anyio.to_thread.run_sync(lambda: read_local(hash_list, HASH_LIST_CAP * 2, run_folder=run_folder(), sources=put_sources()))
                listed = parse_hash_list(raw.decode("utf-8"))
        except Refused:
            raise
        except (ValueError, UnicodeDecodeError) as exc:
            return refused(Reason.BAD_ARGUMENT, f"the hash list cannot be read: {exc}")
        plan, problems = await anyio.to_thread.run_sync(scan_tree, real)
        if plan is None:
            return refused(Reason.BAD_ARGUMENT, f"the folder cannot be copied: {_shown(problems)}")
        if listed is not None and (mismatch := check_hash_list(plan, listed)):
            return refused(Reason.BAD_ARGUMENT, f"the folder does not match the hash list: {_shown(mismatch)}")
        if names := bad_names(plan, target, lambda p: link_files.mac_refusal("write", p, None)):
            return refused(Reason.PATH_POLICY, f"names that cannot be copied to {target}: {_shown(names)}")
        # every file the copy would write, not the folder: a copy beside a save is harmless. The copy refuses a debugger
        # switched on by hand, so "switch the debugger on" is no way out here.
        await link_files.check_saves(session, "save-file folder copy", *(f"{target.rstrip('/')}/{f.rel}" for f in plan.files),
                                     off_fix="copy the save files one by one with n3ds_put")
        manifest = _write_manifest(run_folder(), plan, target)

        disarmed: list[int] = []  # the ARM bits the link stopped before the walls spoke: a refusal after that is FAILED (S5)

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            problem, stopped_bits = release_link_armed_bits(lk, budget_s, arm_carried=runner.arm_carried)  # PLAN 2.5: bulk jobs disarm what the link armed, then read STATUS again
            disarmed.append(stopped_bits)
            if problem is not None:
                return after_disarm(problem, stopped_bits)
            result = preflight(plan, target, LinkTreeOps(lk), mac_wall, runner.grants.folders)
            if result.refusal is not None:
                return after_disarm(result.refusal, stopped_bits)
            if result.failure is not None:
                return result.failure
            if result.problems:
                return after_disarm(link._refused("preflight", _shown(result.problems)), stopped_bits)
            return link.Settled(link.ResultKind.OK, "ok", "preflight", value=result)

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is not link.ResultKind.OK:
                return render(settled, f"tree_put {target}")
            from threeds_mcp.server.budgets import release_bulk, take_bulk  # noqa: PLC0415 - budgets imports the screens, which import this package
            try:
                bulk = take_bulk(own_id, "n3ds_tree_put")  # S6 (MULTI-CONSOLE 2.4): held by the job thread until the job ends
            except Refused as exc:
                if disarmed and disarmed[0]:
                    return failed(exc.reason, f"{exc.text}; before that the link's input or debugger was stopped (DISARM) and is off now")
                return refused(exc.reason, exc.text)
            job_lk = runner.open_link()
            if job_lk is None:
                release_bulk(bulk)
                if disarmed and disarmed[0]:
                    return failed(Reason.LINK_NOT_PAIRED, "no link key is stored; before that the link's input or debugger was stopped (DISARM) and is off now")
                return refused(Reason.LINK_NOT_PAIRED, "no link key is stored; install the fork and pair first")
            folder = run_folder()
            ops = LinkTreeOps(job_lk, plan.root)
            job = TreeJob(registry.new_id(), plan, target, ops, wall=mac_wall, grants=runner.grants.folders,
                          on_unknown=latch, report_dir=folder, latched=latched, on_end=lambda: release_bulk(bulk))
            try:
                registry.start(job)
            except BaseException:  # the job thread never ran: its link and the bulk lock are given back here, since the job's own finally never will
                ops.close()
                release_bulk(bulk)
                raise
            result = settled.value
            return ok(f"folder copy {job.job_id} started: {len(plan.files)} files, {plan.total_bytes} bytes, "
                      f"{result.to_send} bytes to send", job_id=job.job_id, files=len(plan.files), bytes=plan.total_bytes,  # type: ignore[union-attr]
                      to_send=result.to_send, sd_folder=target, manifest=manifest, route="link")  # type: ignore[union-attr]

        result = await runner.run(session, "n3ds_tree_put", f"tree_put {target}", call, decision=decision, render_with=done,
                                  margin_s=FILE_MARGIN_S)
        if disarmed and disarmed[0]:
            session.debugger_was_released()  # a later save check in this session (n3ds_reset_to) must ask for the debugger again
        return result

    def manifest_save(path: str) -> bool:
        return is_save_name(path) or any(is_under(key(f"sdmc:{path}"), prefix) for prefix in link_files.policy.save_prefixes())

    async def n3ds_tree_get(session: GateSession, path: str, local: str = "", verify: str = "length") -> ToolResult:
        """Copy a file or a folder of the SD card to this Mac as a background job, over FTP (ftpd open on the console; no guard,
        link or debugger needed). Any size; game files, apps and archives too. path: the card path. local: a folder on the Mac
        (absolute, or starting with ~) that receives a folder's contents, or the one file; empty: the folder an unfinished copy of this
        path was going into, else a new dated folder under the server's git-ignored runs. Only new files are written,
        never over one that is there; inside a git repository only where git ignores them; never into this Mac's secret folders.
        Private files of the console (the pairing key, ftpd's settings) are left out. Returns a job id at once; poll
        n3ds_job_status. The copy is checked by length (verify="length")."""
        if verify != "length":
            return refused(Reason.BAD_ARGUMENT, 'a copy from the card is checked by length only: verify="length"')
        if (running := registry.running()) is not None:
            return refused(Reason.BUSY, f"folder copy {running.job_id} is still running; wait for it or call n3ds_job_cancel")
        if ftp is None:
            return refused(Reason.FTP_UNREACHABLE, "tree_get: FTP is not set up for this console (no address)")
        source = link_files.path(path)
        folder, _, name = source.rpartition("/")
        why = ftp_copy_refusal(folder or "/", name)
        if why is None and not wall_allows("read", source):
            why = "this spelling of a path is not read"
        if why is not None:
            return refused(Reason.PATH_POLICY, f"that place is not copied over FTP: {why}")
        keep, suggest = records or state_dir(), default_download_folder()
        root = Path(local).expanduser() if local else resume_target(keep, own_id, source) or suggest
        if not root.is_absolute():
            return refused(Reason.BAD_ARGUMENT, "local: give an absolute folder (or one starting with ~), or leave it empty")
        if root.exists() and not root.is_dir():
            return refused(Reason.BAD_ARGUMENT, "local: that is a file; name a folder")
        if (closed := check_download_folder(root)) is not None:
            return refused(Reason.PATH_POLICY, f"{closed}; leave local empty")
        decision = await runner.decide("n3ds_tree_get", requested="ftp")
        if decision.refusal is not None:
            return decision.refusal

        def look(conn: Any, marks: Any) -> ToolResult:
            found = conn.stat(source)
            if isinstance(found, Fault):
                return fault_result(found, "tree_get")
            if isinstance(found, Absent):
                return failed(Reason.BAD_ARGUMENT, "that path is not on the card")
            return ok("found")

        seen = (await ftp.run(session, "tree_get", look, forced=True)).result
        assert seen is not None  # a forced call always has an answer
        if seen.cls is not ResultClass.OK:
            return seen
        rules = JobRules(open=ftp.open_job, prove=lambda conn: None, tag=lambda conn: None, may_copy=ftp_copy_refusal,
                         may_change=lambda op, where, exists: "a copy from the card changes nothing on it", is_save=manifest_save,
                         pushing=ftp.look.pushing, latched=latched or (lambda: None), on_unknown=on_unknown_read or latch)
        from threeds_mcp.server.budgets import release_bulk, take_bulk  # noqa: PLC0415 - budgets imports the screens, which import this package
        bulk = take_bulk(own_id, "n3ds_tree_get")  # held by the job thread until the job ends
        try:
            job = FtpGetJob(registry.new_id(), own_id, source, root, rules, records=keep,
                            check_target=partial(check_download_targets, root=root, suggest=suggest), on_end=lambda: release_bulk(bulk))
            registry.start(job)  # type: ignore[arg-type]  # the FTP jobs fit TreeJobs
        except BaseException:  # the job thread never ran: the bulk lock is given back here
            release_bulk(bulk)
            raise
        return dataclasses.replace(seen, text=f"copy {job.job_id} to {root} started. {seen.text}",
                                   data={**seen.data, "job_id": job.job_id, "local": str(root)})

    async def n3ds_job_status(job_id: str = "") -> ToolResult:
        """Say how a folder copy is going: state (running, done, failed, paused, cancelled or unknown), files done, bytes, rate,
        time left, the file in flight and how many times the link dropped. job_id: omit for the newest job."""
        job = registry.get(job_id or None)
        if job is None:
            return failed(Reason.BAD_ARGUMENT, f"no folder copy {job_id!r} in this server" if job_id else "no folder copy has run in this server")
        snap = job.snapshot()
        return ok(f"folder copy {snap['job_id']}: {snap['state']}, {snap['files_done']} of {snap['files_total']} files"
                  + (f" ({snap['message']})" if snap["message"] else "") + (f". {snap['notice']}" if snap["notice"] else ""), **snap)

    async def n3ds_job_cancel(job_id: str = "") -> ToolResult:
        """Stop a running folder copy at the next piece. Nothing is removed; a part file is kept, and the same
        copy call (n3ds_tree_put, or n3ds_tree_get with the same local) continues it. job_id: omit for the newest job."""
        job = registry.get(job_id or None)
        if job is None:
            return failed(Reason.BAD_ARGUMENT, f"no folder copy {job_id!r} in this server" if job_id else "no folder copy has run in this server")
        if not job.active:
            return ok(f"folder copy {job.job_id} had already ended ({job.state})", cancelled=False, state=job.state)
        job.cancel()
        return ok(f"folder copy {job.job_id} will stop at the next piece", cancelled=True, state=job.snapshot()["state"])

    return [
        ToolSpec("n3ds_tree_put", n3ds_tree_put, Kind.CONSOLE, n3ds_tree_put.__doc__ or "", TREE_PUT_BUDGET),
        ToolSpec("n3ds_tree_get", n3ds_tree_get, Kind.CONSOLE, n3ds_tree_get.__doc__ or "", TREE_GET_BUDGET, guard_free=lambda args: True),
        ToolSpec("n3ds_job_status", n3ds_job_status, Kind.LOCAL, n3ds_job_status.__doc__ or ""),
        ToolSpec("n3ds_job_cancel", n3ds_job_cancel, Kind.LOCAL, n3ds_job_cancel.__doc__ or "", read_only=False),
    ]


def _write_manifest(folder: Path | None, plan: TreePlan, target: str) -> str | None:
    """Write ``tree-manifest.json`` (path, size, SHA-256 of every file) to the run folder; its name, or None without a run folder."""
    if folder is None:
        return None
    body = {"sd_folder": target, "files": plan.manifest(), "folders": list(plan.folders)}
    (folder / "tree-manifest.json").write_text(json.dumps(body, indent=1))
    return "tree-manifest.json"


__all__ = ["build_tree_tools", "parse_hash_list"]
