"""The file tools: ``n3ds_exists``, ``n3ds_get``, ``n3ds_put``, ``n3ds_rm`` and ``n3ds_ls`` (PLAN 3.6).

All are console tools (all gate steps, and step 7: vFile needs the debugger on). ``get`` and ``put``
have the 30 s budget of PLAN 3.8 (a put's stat, back-up read, write, read-back and any restore share it); ``get`` keeps the file in the run folder when one is open.
Policy refusals are raised by ``SdFiles`` as ``Refused`` and a write of unknown outcome as ``Unknown``;
the gate turns those into REFUSED and UNKNOWN (and latches).
"""

from __future__ import annotations

import dataclasses
import fnmatch
import hashlib
import json
import re
import shutil
import time
from collections import deque
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from functools import partial
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.gdb.catch import catch_guard
from threeds_mcp.config import current_console_id, state_dir
from threeds_mcp.files import errfcheck
from threeds_mcp.files import policy as ftp_rules
from threeds_mcp.files.crashdecode import candidate_frames, report_data, summary
from threeds_mcp.files.crashfile import CrashUndecodable, parse_luma_crash
from threeds_mcp.files.errdisp import parse_errdisp
from threeds_mcp.files.ftpchange import RM_TREE_MAX, ftp_mkdir, ftp_rename, ftp_rm, ftp_rm_tree
from threeds_mcp.files.ftpconn import Absent, Done, Fault
from threeds_mcp.files.ftpls import sanitise_name
from threeds_mcp.files.grants import console_folder
from threeds_mcp.files.local import BULK_HINT, default_put_sources, read_local
from threeds_mcp.files.paths import (  # noqa: F401 - TITLE_NAME stays importable from here
    TITLE_MASK, TITLE_NAME, basename, is_image_path, is_under, key, title_mask,
)
from threeds_mcp.files.policy import (KIT_INBOX, KIT_STATE, Policy, grant_need, in_kit_tree, in_probe_tree, is_card_tag, never_write,
                                      under_gm9_out, wall_allows)
from threeds_mcp.files.savecopy import check_fits_a_lease, deadline_s, manifest_paths, save_copy
from threeds_mcp.files.service import FilesFailed, SdFiles, sha1
from threeds_mcp.files.vfile import tail_status
from threeds_mcp.gdb.symbolize import Symbolizer
from threeds_mcp.input._rules import hold_cap_ms
from threeds_mcp.input.tools import MAX_GAP_MS, press_steps
from threeds_mcp.server import lastwrite
from threeds_mcp.server.deadlines import SAVE_COPY_MAX_DEADLINE_S, ToolBudget, transfer_budget
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.fsops import MAX_LIST_ENTRIES, FsOps
from threeds_mcp.server.linkrun import LOST_CODES
from threeds_mcp.run.evidence import EvidenceRefused, evidence_path
from threeds_mcp.screens.image import ImageError, encode_png
from threeds_mcp.screens.templates import TemplateError, TemplateStore
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.ftprun import FtpOutcome, FtpRunner, fault_result, with_route
from threeds_mcp.server.linkrun import FILE_MARGIN_S, LinkRunner, render
from threeds_mcp.server.results import Reason, Refused, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.routing import RouteDecision, check_requested
from threeds_mcp.server.spec import Kind, ToolSpec

SHORT_BUDGET = ToolBudget.of(10.0)  # exists, rm, ls: a few round trips
PREVIEW_CHARS = 2000
RM_MIN_STEP_S = 3.0  # a recursive rm starts no delete with less than this left (about one settle window): the end is FAILED partial, not a latch
LINK_BUDGET = ToolBudget.of(30.0)  # the link-only file tools: 24 s of work after the margin
HASH_MAX_S = 900  # n3ds_hash's longest `timeout_s`; the console reports progress all the way and stops when the Mac goes
SAVE_CHECK_ROOM_S = 20.0  # the running-app check of a save change on the link: the debugger check and one process list, at most 10 s each (rsp_timeout_s)
LINK_CAP_BYTES = 4 * 1024 * 1024  # one link get (the stock cap is 30 s x the vFile throughput)
FTP_GET_CAP_BYTES = 4 * 1024 * 1024  # one get over FTP: the whole file, read into memory, then checked against ftpd's announced size
FTP_HASH_CAP_BYTES = 8 * 1024 * 1024  # one hash over FTP (nothing is saved)
LINK_PUT_CAP_BYTES = 1024 * 1024  # one link put, until the H2 rows measure the block-write rate (M6b review S5)
DUMPS_DIR = "sdmc:/luma/dumps"  # the link route also reads Luma's crash dumps (main loop's ruling on the M6b read scope)
CRASH_DIRS = ("/luma/dumps/arm11", "/luma/dumps/arm9")
IMAGE_FIX = "a game image or package never leaves the console"
TREE_HINT = "n3ds_tree_get copies it to the Mac over FTP"  # what a call that cannot give the whole thing says
_CRASH_NAME = re.compile(r"[A-Za-z0-9_.\-]{1,100}")
FIND_BUDGET = ToolBudget.of(60.0)
FIND_WALK_S = FIND_BUDGET.deadline_s - FILE_MARGIN_S  # 54 s of walking
FIND_MIN_LEFT_S = 1.0  # no LIST is sent with less than this left
FIND_MAX_PATTERN = 128


def by_ftp(args: Mapping[str, Any]) -> bool:
    """``ToolSpec.guard_free`` of the four reads: only a call that names ``route="ftp"`` needs no guard."""
    return args.get("route") == "ftp"


def image_refusal(path: str) -> ToolResult | None:
    """KP0: REFUSED ``path_policy`` for a game image or package name, checked before any route, connect or grant read (the
    check needs nothing from the console). ``read_refusal`` keeps the same rule as the backstop inside the link call."""
    if is_image_path(f"sdmc:{console_folder(path)}"):
        return refused(Reason.PATH_POLICY, IMAGE_FIX)
    return None


def _preview(data: bytes, path: str, *, allowed: bool = True) -> dict[str, str]:
    """The first characters of the bytes read from ``path``, or nothing: a preview needs ``allowed``, and nothing of ``/gm9/out``
    ever reaches a reply."""
    if not allowed or under_gm9_out(console_folder(path)):
        return {}
    try:
        return {"preview": data[: PREVIEW_CHARS * 4].decode("utf-8")[:PREVIEW_CHARS]}
    except UnicodeDecodeError:
        return {"preview_hex": data[:64].hex()}


def _check_local(local: str, cap: int, *, run_folder: Path | None = None, sources: Iterable[str] = (), one_pass: bool = False,
                 hint: str = BULK_HINT) -> bytes:
    """The bytes of the host file a put reads (allowlist, denylist and inode-checked read: see the local module). ``hint`` ends a
    too-large refusal; the FTP put passes none (its own limit is the one named)."""
    return read_local(local, cap, run_folder=run_folder, sources=sources, one_pass=one_pass, hint=hint)


def remove_tree(link_files: LinkFiles, ops: FsOps, root: str, budget_s: float) -> link.Settled:
    """Delete ``root`` and everything below it over the link. OK carries the number of entries removed (the root included).
    Order: the root through the wall first (``holds_protected_tree`` is in it), then the whole walk, then every entry through the
    wall, and only then the first delete; a refusal at any of these sends nothing. Each delete is its own settled call, so a
    FAILED half-way is a known state (the entries already deleted stay deleted); an UNKNOWN delete is returned as UNKNOWN."""
    grants = link_files.runner.grants.folders
    if (refusal := link_files.wall("delete", root, None, grants)) is not None:
        return refusal
    clock = ops.link.clock  # the budget is in the link clock's seconds
    started = clock.now()
    found = ops.stat(root, budget_s)
    if found.kind is not link.ResultKind.OK:
        return found
    if not found.value.is_dir:  # type: ignore[union-attr]
        return link._refused("not_a_folder", f"{root} is a file; call rm without recursive")
    order: list[str] = []  # parents before children; deleted in reverse
    todo = [root]
    while todo:
        folder = todo.pop()
        order.append(folder)
        listing = ops.list(folder, max(budget_s - (clock.now() - started), 0.1))
        if listing.kind is not link.ResultKind.OK:
            return listing
        for entry in listing.value:  # type: ignore[union-attr]
            if len(order) + len(todo) >= RM_TREE_MAX:  # before the entry is appended or walked through the wall
                return link._refused("too_many", f"{root} holds more than {RM_TREE_MAX} entries; remove it in parts")
            child = f"{folder}/{entry.name}"
            if (refusal := link_files.wall("delete", child, None, grants)) is not None:
                return refusal
            (todo if entry.is_dir else order).append(child)
    for done_count, victim in enumerate(reversed(order)):
        left = budget_s - (clock.now() - started)
        if left < RM_MIN_STEP_S:
            return link._failed("budget_exhausted", "partial", f"stopped after {done_count} of {len(order)} deletes: the tool's time ran out; call again")
        settled = ops.delete(victim, left)
        if settled.kind is link.ResultKind.FAILED and settled.code == "not_found":
            continue  # already gone
        if settled.kind is not link.ResultKind.OK:
            if settled.kind is link.ResultKind.FAILED:
                return link._failed(settled.code, "partial", f"{victim}: {settled.message}; {done_count} entries were deleted before it")
            return settled
    return _ok_count(len(order))


def _ok_count(count: int) -> link.Settled:
    return link.Settled(link.ResultKind.OK, "ok", "deleted", value=count)


def _entry_dict(entry: Any) -> dict[str, Any]:
    return {"name": entry.name, "size": entry.size, "is_dir": entry.is_dir, "mtime": entry.mtime}


def _name_of(entry: Any) -> str:
    return entry["name"] if isinstance(entry, dict) else entry


def _renamed(entry: Any, name: str) -> Any:
    """``entry`` under a mask name. A masked row carries no size and no mtime: they could identify a known title (J-8)."""
    if isinstance(entry, dict):
        return {"name": name, **{k: v for k, v in entry.items() if k not in ("name", "size", "mtime")}}
    return name


def scrub_title_names(entries: Iterable[Any]) -> list[Any]:
    """A new list in which every name that is exactly a title id (16 hex digits, with or without an extension) reads
    ``[a title id]``. ``entries`` are names (str) or entry dicts (the ``name`` key)."""
    return [_renamed(e, TITLE_MASK) if title_mask(_name_of(e)) else e for e in entries]


def scrub_path(path: str) -> str:
    """``path`` with each segment that is a title id shown as ``[a title id]``."""
    return "/".join(title_mask(part) or part for part in path.split("/"))


def _find_incomplete(state: dict[str, Any]) -> str:
    """The text a find reply starts with: ``incomplete: <reason>; `` when something was not read, then ``<n> folder(s) skipped by
    the policy; `` when the policy hid some (not a reason: it hides them on purpose). Empty when both are absent."""
    reasons: list[str] = []
    if state["unread"]:
        reasons.append(f"{state['unread']} folder(s) could not be listed (first: {state['error']})")
    if state["too_deep"]:
        reasons.append(f"{state['too_deep']} folder(s) below max_depth not listed")
    if state["link_lost"]:
        reasons.append("the walk's time ran out in a folder's listing" if state["budget_end"] else f"the link dropped ({state['link_error']})")
    elif state["budget_end"]:
        reasons.append("the walk's time ran out")
    elif state["truncated"]:
        reasons.append("stopped at max_entries, more entries or folders are left")
    text = f"incomplete: {'; '.join(reasons)}; " if reasons else ""
    if state["skipped"]:  # the policy hides these on purpose: counted, never named, and not "incomplete"
        text += f"{state['skipped']} folder(s) skipped by the policy; "
    return text


def shown_entries(entries: Iterable[Any]) -> list[Any]:
    """The entries of a listing as the user may see them: title ids scrubbed. Game file names are shown (Guy, 2026-12-22); the
    privacy cost is in the tool texts of ``n3ds_ls`` and ``n3ds_find``."""
    return scrub_title_names(entries)


def save_get(console: Console, path: str, data: bytes, **extra: Any) -> tuple[str, str]:
    """Keep ``data`` of a whole-file get in the open run's ``files`` folder and write its ``get`` line in the transcript. Returns
    ``(sha1, saved path)``; the path is empty when no run is open. ``extra`` goes into the line (``route``, ``tail``). The one saving
    of the link, FTP and stock roads."""
    digest, saved = sha1(data), ""
    info = console.run.current()
    folder = Path(info.folder) if info and Path(info.folder).is_dir() else None
    if folder is not None:
        (folder / "files").mkdir(exist_ok=True)
        saved = str(folder / "files" / f"{digest[:12]}-{basename(path)}")
        Path(saved).write_bytes(data)
    console.run.record({"event": "get", "path": path, "size": len(data), "sha1": digest, "saved": saved, **extra})
    return digest, saved


def ftp_whole_file(files: LinkFiles, conn: Any, text: str, what: str, limit: int, *, wide: bool) -> tuple[str, bytes] | ToolResult:
    """The read of a whole file over FTP, shared by get and hash: the fences (``read``), a stat (a missing name and a folder are
    FAILED ``bad_argument``), the size limit (REFUSED with the size, before any ``RETR``), then ``read_all``. Returns ``(shown path,
    bytes)`` or the result that ends the call. Runs in the FTP worker thread."""
    from threeds_mcp.files.ftpfence import read_fence, shown_path  # noqa: PLC0415 - ftpfence imports this module

    fenced = read_fence(files, "read", text, wide=wide)
    if fenced.refusal is not None:
        return with_route(fenced.refusal)
    shown = shown_path(files, fenced.path)

    def too_big(size: int) -> ToolResult:
        return with_route(refused(Reason.BAD_ARGUMENT, f"{shown} is {size} bytes, over the {limit} byte limit of a {what} over FTP" + (f"; {TREE_HINT}" if what == "get" else "")), size=size, cap_bytes=limit)

    found = conn.stat(fenced.path)
    if isinstance(found, Fault):
        return fault_result(found, f"{what} {shown}")
    if isinstance(found, Absent):
        return with_route(failed(Reason.BAD_ARGUMENT, f"{shown} does not exist"))
    if found.value.is_dir:
        return with_route(failed(Reason.BAD_ARGUMENT, f"{shown} is a folder"))
    if found.value.size is not None and found.value.size > limit:
        return too_big(found.value.size)
    got = conn.read_all(fenced.path, limit=limit)
    if isinstance(got, Fault):
        return too_big(got.size or 0) if got.kind == "too_big" else fault_result(got, f"{what} {shown}")
    return shown, got.value


def holds_kit_tree(canon: str) -> bool:
    """True when ``canon`` is a folder above (or is) the kit's inbox or state folder: renaming or deleting it would move the kit's data."""
    path_key = key(canon)
    return is_under(key(KIT_INBOX), path_key) or is_under(key(KIT_STATE), path_key)


class LinkFiles:
    """The link route of the file tools (PLAN 6.2). Every change is checked against the Mac's wall and the console's granted
    folders first; a folder outside the roots is REFUSED ``not_granted`` with nothing sent (PLAN 6.3a)."""

    def __init__(self, runner: LinkRunner, policy: Policy | None = None,
                 save_check: Callable[..., Awaitable[bool]] | None = None) -> None:
        self.runner = runner
        self.save_check = save_check  # ``SdFiles.check_saves``; None: no running-app check (a test without one)
        # The Mac's first wall (PLAN 6.3): the same Policy the stock route uses, built WITHOUT grants (they widen the link wall only).
        self.policy = policy or Policy(lambda: [], lambda: [], lambda: [])
        self.errdisp_size: int | None = None  # the file's length at the last errf check (its mtime is always 0, so growth is the "newer")
        self.tag_writer: Callable[..., link.Settled | None] | None = None  # ``cardtag.LinkTagWriter``: it rides on a change over the link

    @staticmethod
    def path(text: str) -> str:
        return console_folder(text)

    async def check_saves(self, session: GateSession, what: str, *targets: str, **words: str) -> None:
        """The running-app check before a change on the link road. ``targets`` are console paths as :meth:`path` returns them;
        the save rules compare ``sdmc:`` paths, so the scheme is added here. The check has time of its own, so the link call
        after it keeps the time it had. A check that ran may have used part of the lease the human gave, so the guard is asked again."""
        if self.save_check is None:
            return
        async with session.extra_time(SAVE_CHECK_ROOM_S):
            checked = await self.save_check([f"sdmc:{target}" for target in targets], what, session, **words)
        if not checked:
            return
        try:
            await session.recheck()  # as after an ARM (gate N-3): the window may have closed meanwhile
        except Refused as exc:
            if not session.debugger_started_by_link:
                raise
            raise Refused(exc.reason, f"{exc.text}; the save check switched the debugger on and it is on now") from exc

    def read_refusal(self, kind: str, path: str) -> link.Settled | None:
        """None when the link may read ``path``, else REFUSED ``path_policy`` (nothing is sent). The scope is the Mac's Policy read
        list (``kind``: stat, read or list) plus ``/luma/dumps``, never the console's wider wall (so not ``/luma/mcp/grants.txt``)."""
        canon = f"sdmc:{path}"
        if is_image_path(canon):  # KP0: first, before the /luma/dumps and errdisp.txt exceptions; no grant or exception reopens it
            return link._refused("path_policy", IMAGE_FIX)
        policy_ok = {"stat": self.policy.can_stat, "read": self.policy.can_read, "list": self.policy.can_list}[kind](canon)
        dumps = is_under(key(canon), key(DUMPS_DIR))
        if wall_allows("read", path) and (policy_ok or dumps or (kind in ("stat", "read") and path.casefold() == errfcheck.ERRDISP_PATH)):
            return None  # the one extra file (KIT-PLAN K2): Rosalina's error log, exactly this name, never the folder or /luma/errdisp2.txt
        return link._refused("path_policy", f"the link reads only the policy read list, the folders list_scope in console.toml opens, and /luma/dumps; {path} is outside it")

    def mac_refusal(self, op: str, path: str, path2: str | None, *, kit_own: bool = False, ftp_add: bool = False) -> link.Settled | None:
        """The Mac's first wall for a change (PLAN 6.3): never-write zones, the probe tree, the kit's folders and the protected evidence logs
        (and, for a rename, delete or write, any folder that holds them: M6b re-check 2 B1, re-check 3 N6). None when it lets the change through. A new top-level folder is not a root file, so ``mkdir`` skips that one rule.

        The kit's inbox and state folders (``in_kit_tree``) are STAT-only for every generic caller (FTP-F2a step 0). ``kit_own`` is for the
        kit client's own put seam alone: it skips the two kit rules, and its caller has already matched the exact plugin or mod name.
        ``ftp_add``: a new file or folder over FTP, which may also go where ``policy.ftp_add_opens`` says."""
        if op == "rename" and path2 is not None and is_image_path(f"sdmc:{path}") and not is_image_path(f"sdmc:{path2}"):
            # KF1: an image renamed to a plain name would dodge every image rule of the readers (the names, not the bytes, are checked)
            return link._refused("path_policy", f"the policy never allows renaming a game image or package ({path}) to a name that is not one; {IMAGE_FIX}")
        if op == "rename" and path2 is not None:
            # FTPFIX M2: a folder moved into itself (both folded by ``key``); equal names and a pure case change are other answers
            source_key, target_key = key(f"sdmc:{path}"), key(f"sdmc:{path2}")
            if source_key != target_key and is_under(target_key, source_key):
                return link._refused("bad_argument", f"a folder cannot be moved into itself ({path} -> {path2})")
        for one in (path, path2):
            if one is None:
                continue
            canon = f"sdmc:{one}"
            probe = f"{canon}/x" if op == "mkdir" else canon
            closed = never_write(probe) and not (ftp_add and ftp_rules.ftp_add_opens(canon))
            if closed or in_probe_tree(canon) or is_card_tag(canon) or self.policy.is_protected_log(canon):
                return link._refused("path_policy", f"the policy never allows {op} on {one} (system paths, the probe tree and the evidence logs are protected)")
            if not kit_own and (in_kit_tree(canon) or (op in ("rename", "delete", "write") and holds_kit_tree(canon))):
                return link._refused("path_policy", f"the policy never allows {op} on {one}: it is, or holds, a folder of the kit app, which generic tools may only stat")
            if op in ("rename", "delete", "write") and self.policy.holds_protected_tree(canon):
                # "write" (M6 re-check 3 N6): a file put at a protected folder's own path, or above it, would stand where the app makes its folder
                return link._refused("path_policy", f"the policy never allows {op} on {one}: it is, or holds, a folder of evidence logs or of the test app")
        return None

    def wall(self, op: str, path: str, path2: str | None, grants: Sequence[str], *, kit_own: bool = False) -> link.Settled | None:
        """None when the walls allow it, else a REFUSED ``Settled`` (``not_granted`` or ``path_policy``). The Mac's own wall comes
        first, then the console's mirror. ``kit_own``: see :meth:`mac_refusal`."""
        if (mac := self.mac_refusal(op, path, path2, kit_own=kit_own)) is not None:
            return mac
        if wall_allows(op, path, grants, path2):
            return None
        unread = self.runner.grants.last
        needs_list = not self.runner.grants.known and unread is not None and unread.kind is not link.ResultKind.OK
        for one in (path, path2):
            if one is None:
                continue
            parent = one.rsplit("/", 1)[0] or "/"
            if needs_list and (wall_allows("mkdir", one, [parent]) or (op == "mkdir" and parent == "/" and wall_allows("grant", one))):
                return unread  # the GRANT_LIST of this connect failed: say so (FAILED), not "not granted, ask the user again" (re-check 2 N1)
            if (need := grant_need(op, one, grants)) is not None:
                if need.top_level:
                    return link._refused("not_granted", f"{one} is a top-level folder that is not granted. Ask the user; if they agree, call n3ds_grant_folder")
                return link._refused("not_granted", f"{need.folder} is not an allowed folder. Ask the user; if they agree, call n3ds_grant_folder")
        return link._refused("path_policy", f"the policy never allows {op} on {path}" + (f" -> {path2}" if path2 else ""))

    def tagged(self, call: Callable[[link.Link, float], link.Settled]) -> Callable[[link.Link, float], link.Settled]:
        """``call``, a change, followed by the card tag on the same link when the change went well (FULL-FTP-PLAN 4.6)."""
        if self.tag_writer is None:
            return call

        def with_tag(lk: link.Link, budget_s: float) -> link.Settled:
            t0 = lk.clock.now()
            settled = call(lk, budget_s)
            if settled.kind is link.ResultKind.OK:
                left = max(budget_s - (lk.clock.now() - t0), 0.0)
                unknown = self.tag_writer(FsOps(lk), left, lk.clock.now)  # type: ignore[misc]
                if unknown is not None:
                    return dataclasses.replace(unknown, message=f"the change was made, but the card tag write could not be proven: {unknown.message}")
            return settled

        return with_tag

    async def change(self, session: GateSession, tool: str, op: str, path: str, path2: str | None,
                     act: Callable[[FsOps, float], link.Settled], what: str, *, decision: Any = None) -> ToolResult:
        decision = decision or await self.runner.decide(tool, link_only=True)

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            refusal = self.wall(op, path, path2, self.runner.grants.folders)
            return refusal if refusal is not None else act(FsOps(lk), budget_s)

        return await self.runner.run(session, tool, what, self.tagged(call), decision=decision,
                                     render_with=lambda settled: render(settled, what), margin_s=FILE_MARGIN_S,
                                     effect=f"{what} may be under way on the console",
                                     wrote=lambda: lastwrite.note_unknown(lastwrite.here(), lastwrite.FILE_SLOT, what))


ERRF_BUDGET = ToolBudget.of(180.0)  # a shot, the press and its 5 s wait, then a forced reboot (up to 120 s) and a read


def _stamp(console: Console) -> str:
    return time.strftime("%Y%m%dT%H%M%S", time.gmtime(console.clock.wall()))


async def ftp_change(link_files: LinkFiles, ftp: FtpRunner, session: GateSession, what: str, requested: str, path: str,
                     path2: str | None, act: Callable[..., ToolResult], record: Callable[[dict[str, Any]], None] | None = None) -> FtpOutcome:
    """The FTP road of one change: the fence on every name first (nothing is opened when it says no), then ``act(conn, env, path[, path2])``
    from ``files.ftpchange`` on the runner's connection, with the gate marks and the mask in its environment."""
    from threeds_mcp.files.ftpfence import change_fence, shown_path, shown_text  # noqa: PLC0415 - ftpfence imports this module
    from threeds_mcp.files.ftpput import PutEnv  # noqa: PLC0415

    op = {"mkdir": "mkdir", "rename": "rename", "rm": "delete", "rm -r": "delete"}[what]
    forced = requested == "ftp"
    if forced and (refusal := change_fence(link_files, op, path, path2)) is not None:  # auto looks for ftpd first (FTPFIX M1)
        return FtpOutcome(with_route(refusal))

    def work(conn: Any, marks: Any) -> ToolResult:
        if not forced and (refusal := change_fence(link_files, op, path, path2)) is not None:  # first step: no command named a path yet
            return with_route(refusal)
        env = PutEnv(
            reopen=ftp.reopen, fence=lambda o, one, other: change_fence(link_files, o, one, other),
            state_sent=marks.state_sent, effect=marks.effect, show=lambda text, *paths: shown_text(link_files, text, *paths),
        )  # fmt: skip
        return act(conn, env, path) if path2 is None else act(conn, env, path, path2)

    outcome = await ftp.run(session, what, work, forced=requested == "ftp", change=True)
    done = outcome.result
    if record is not None and done is not None and done.cls is not ResultClass.REFUSED:  # something was sent: one line, whatever the outcome
        line: dict[str, Any] = {"event": "ftp_change", "op": what, "path": shown_path(link_files, path), "outcome": done.cls.value, "route": "ftp"}
        if path2 is not None:
            line["target"] = shown_path(link_files, path2)
        count = done.data.get("entries", done.data.get("deleted"))
        if isinstance(count, int) and not isinstance(count, bool):
            line["count"] = count
        record(line)
    return outcome


CRASH_FTP_HINT = "over FTP, use n3ds_ls and n3ds_get on sdmc:/luma/dumps/arm11"
FIND_FTP_HINT = "over FTP, n3ds_ls lists one folder at a time"


def with_ftp_hint(decision: RouteDecision, hint: str) -> RouteDecision:
    """``decision`` with ``hint`` added to its refusal (a tool that stays link only says what to do over FTP). Who is refused does not
    change: a decision without a refusal comes back as it was."""
    if decision.refusal is None:
        return decision
    return dataclasses.replace(decision, refusal=dataclasses.replace(decision.refusal, text=f"{decision.refusal.text}; {hint}"))


def build_link_file_tools(
    link_files: LinkFiles, console: Console, *, crash_symbols: Callable[[str], Any] | None = None,
    cache_dir: Callable[[], Path] | None = None, templates_dir: Callable[[], Path] | None = None, ftp: FtpRunner | None = None,
) -> list[ToolSpec]:
    """The link-only file tools: mkdir, rename, hash, crash_list, crash_get (with ``decode``) and errf_check. ``hash`` also has an FTP
    road (``ftp``: this console's FTP runner; None builds none).

    ``crash_symbols(title_id)`` is ``ManifestRegistry.crash_symbols`` (None: no symbols, every decode says so). ``cache_dir``
    is the symbolizer cache folder and ``templates_dir`` the template folder (default: the state dir's)."""
    runner = link_files.runner

    def folder_of() -> Path | None:
        info = console.run.current()
        return Path(info.folder) if info and Path(info.folder).is_dir() else None

    async def _change_road(session: GateSession, tool: str, what: str, requested: str, ftp_road: Callable[[], Any]) -> tuple[Any, ToolResult | None]:
        """The road of a link-only change (mkdir, rename): ``(decision, result)``. ``result`` None: the link is the road and the caller runs
        it with ``decision``. Otherwise it is the answer: a refusal, or the FTP road's outcome (``auto`` tries FTP only when the link is
        not the road; the link's refusal then says that ftpd can be opened instead). There is no stock road."""
        decision = await runner.decide(tool, link_only=True, requested=requested)
        if decision.refusal is not None and (requested == "link" or not decision.try_ftp):
            return decision, decision.refusal
        if decision.route == "link" and decision.refusal is None:
            return decision, None
        if ftp is None:
            if requested == "ftp":
                return decision, with_route(refused(Reason.FTP_UNREACHABLE, f"{what} over FTP: FTP is not set up for this console (no address)"))
            return decision, decision.refusal or refused(Reason.LINK_UNREACHABLE, f"{tool} needs the Rosalina-MCP link")
        outcome = await ftp_road()
        if outcome.result is not None:
            return decision, outcome.result
        base = decision.refusal or refused(Reason.LINK_UNREACHABLE, f"{tool} needs the Rosalina-MCP link")
        return decision, outcome.finish(dataclasses.replace(base, text=f"{base.text}; or open ftpd on the console"))

    async def n3ds_mkdir(session: GateSession, path: str, route: str = "auto") -> ToolResult:
        """Make an SD folder, through the link or over ftpd. `route`: auto (default: link, then FTP when ftpd is open), link or ftp;
        there is no stock route. Link: below /3ds-mcp, /3ds or a granted folder. A folder that already exists is FAILED (code exists;
        nothing changed). A folder outside the roots is REFUSED not_granted: ask the user, then call n3ds_grant_folder. Over FTP
        (ftpd open on the console; no debugger needed): the parent folder must be there, and a new top-level folder, a folder that only a
        grant opens, a folder of the kit app, the key folder and the other protected places are REFUSED; with two consoles configured no
        change goes over FTP. The reply names its road."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        target = link_files.path(path)

        async def over_ftp() -> Any:
            return await _ftp_change(session, "mkdir", requested, target, None, ftp_mkdir)

        decision, result = await _change_road(session, "n3ds_mkdir", "mkdir", requested, over_ftp)
        if result is not None:
            return result
        return await link_files.change(session, "n3ds_mkdir", "mkdir", target, None, lambda ops, b: ops.mkdir(target, b), f"mkdir {target}", decision=decision)

    async def n3ds_rename(session: GateSession, source: str, target: str, route: str = "auto") -> ToolResult:
        """Rename or move an SD file or folder, through the link or over ftpd (the protected paths never; the target must not exist).
        `route`: auto (default: link, then FTP when ftpd is open), link or ftp; there is no stock route. Link: both paths in the allowed
        roots. Over FTP (ftpd open on the console; no debugger needed): ftpd would delete a file at the target without a word, so a
        target that is there is FAILED (code exists) and nothing is sent; a rename that changes only letter case finds itself there:
        rename it to another name first. Save files and the folders of a manifest's saves, a folder that only a grant opens and the
        protected places are REFUSED over FTP, and so is a game image renamed to a plain name. A save over FTP is a path with a segment `saves` or `extdata`, a name ending `.sav`, `.srm`, `.dsv` or `.sav.<anything>`, or a
        manifest's save; a save is REFUSED, and so is the rename of `/3ds/Checkpoint`, `/3ds/JKSM` or `/3ds/JKSV` themselves. A folder rename does not
        look inside for other saves. A folder is never moved into itself (REFUSED bad_argument, both roads). With two consoles configured no change goes over FTP. The reply names its road.
        A save of an app (every save path in its manifest, kept copies too, a folder that holds one, a `.sav`) is not changed while that app runs."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        src, dst = link_files.path(source), link_files.path(target)

        async def over_ftp() -> Any:
            return await _ftp_change(session, "rename", requested, src, dst, ftp_rename)

        decision, result = await _change_road(session, "n3ds_rename", "rename", requested, over_ftp)
        if result is not None:
            return result
        await link_files.check_saves(session, "save-file rename", src, dst)
        return await link_files.change(session, "n3ds_rename", "rename", src, dst, lambda ops, b: ops.rename(src, dst, b), f"rename {src} to {dst}", decision=decision)

    async def _ftp_change(session: GateSession, what: str, requested: str, path: str, path2: str | None, act: Callable[..., ToolResult]) -> Any:
        return await ftp_change(link_files, ftp, session, what, requested, path, path2, act, console.run.record)

    async def _ftp_hash(session: GateSession, path: str, requested: str) -> Any:
        """The FTP road of ``hash``: the whole file is read, checked against ftpd's size and hashed here; nothing is saved."""

        def work(conn: Any, marks: Any) -> ToolResult:
            read = ftp_whole_file(link_files, conn, path, "hash", FTP_HASH_CAP_BYTES, wide=requested == "ftp")
            if isinstance(read, ToolResult):
                return read
            shown, data = read
            digest = hashlib.sha256(data).hexdigest()
            return ok(f"{shown}: {len(data)} bytes, SHA-256 {digest} (computed by this Mac from the bytes read; their length matched ftpd's size)",
                      path=shown, sha256=digest, size=len(data), verified="length")

        return await ftp.run(session, "hash", work, forced=requested == "ftp")  # type: ignore[union-attr]

    async def n3ds_hash(session: GateSession, path: str, route: str = "auto", timeout_s: int = 30) -> ToolResult:
        """SHA-256 and size of an SD file (any readable path). Link route: computed by the console. FTP route (ftpd open on the
        console): the Mac reads the whole file, at most 8 MiB, checks its length against ftpd's size and hashes it; nothing is saved
        and `verified` says "length"; a larger file is REFUSED over FTP. `route`: auto (default: link,
        then FTP), link or ftp; there is no stock route. The reply names its road. `timeout_s` (30-900): raise it for a file of
        hundreds of MB; the console is held that long."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        if (barred := image_refusal(path)) is not None:
            return barred
        target = link_files.path(path)
        decision = await runner.decide("n3ds_hash", link_only=True, requested=requested)
        if decision.refusal is not None and (requested == "link" or not decision.try_ftp):
            return decision.refusal  # the named road is not there, or this road has no stock to fall back on: nothing sent
        if decision.route != "link" or decision.refusal is not None:
            if ftp is None:
                if requested == "ftp":
                    return with_route(refused(Reason.FTP_UNREACHABLE, "hash over FTP: FTP is not set up for this console (no address)"))
                return decision.refusal or refused(Reason.LINK_UNREACHABLE, "hash needs the Rosalina-MCP link")
            outcome = await _ftp_hash(session, path, requested)
            if outcome.result is not None:
                return outcome.result
            base = decision.refusal or refused(Reason.LINK_UNREACHABLE, "hash needs the Rosalina-MCP link")
            return outcome.finish(dataclasses.replace(base, text=f"{base.text}; or open ftpd on the console"))

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            return link_files.read_refusal("read", target) or FsOps(lk).hash(target, budget_s)

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is link.ResultKind.OK:
                digest, size = settled.value  # type: ignore[misc]
                return ok(f"{target}: {size} bytes, SHA-256 {digest}", path=target, sha256=digest, size=size, route="link")
            more = f" (given {timeout_s} s; a big file needs a larger `timeout_s`, at most {HASH_MAX_S})" if settled.code == "link_lost" else ""
            return render(settled, f"hash {target}{more}")

        return await runner.run(session, "n3ds_hash", f"hash {target}", call, decision=decision, render_with=done, margin_s=FILE_MARGIN_S)

    async def n3ds_crash_list(session: GateSession) -> ToolResult:
        """List Luma's crash reports under `/luma/dumps/arm11` and `/luma/dumps/arm9` (link only, read-only), newest first."""
        decision = with_ftp_hint(await runner.decide("n3ds_crash_list", link_only=True), CRASH_FTP_HINT)
        found: list[dict[str, Any]] = []

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            ops = FsOps(lk)
            end = lk.clock.now() + budget_s
            for folder in CRASH_DIRS:
                got = ops.list(folder, max(end - lk.clock.now(), 0.0))
                if got.kind is link.ResultKind.FAILED and got.code == "not_found":
                    continue  # no dump folder yet
                if got.kind is not link.ResultKind.OK:
                    return got
                found.extend({**_entry_dict(e), "dir": folder.rsplit("/", 1)[-1]} for e in got.value if not e.is_dir)  # type: ignore[union-attr]
            return link.Settled(link.ResultKind.OK, "ok", "console_reply")

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is not link.ResultKind.OK:
                return render(settled, "crash list")
            found.sort(key=lambda e: e["mtime"], reverse=True)
            return ok(f"{len(found)} crash dumps", dumps=found, route="link")

        return await runner.run(session, "n3ds_crash_list", "crash list", call, decision=decision, render_with=done, margin_s=FILE_MARGIN_S)

    async def n3ds_find(session: GateSession, pattern: str, root: str, max_depth: int = 6, max_entries: int = 5000) -> ToolResult:
        """Find files and folders by name under a card folder, through the link (link only, read-only). `pattern` is an fnmatch
        pattern (at most 128 characters) matched, ignoring case, against each entry's name, not its path. The walk is breadth
        first from `root`: the root's own listing is depth 1, and no folder deeper than `max_depth` (1-12) is listed. It stops
        at `max_entries` (1-20000) entries seen (truncated) or when the 54 s walk budget runs out (budget_end), and returns what
        it found. Folders the policy never lists (saves, extdata, system paths) are skipped and counted in `skipped`, never sent.
        A name that is a title id is never matched and never reported (it shows as "[a title id]" in a path), so a pattern cannot
        tell a hidden name from a missing one. Game file names are shown, and with them which games the card holds: the names
        enter this chat and its log. `seen` counts every entry listed, hidden ones too. A reply is "incomplete: ..." when a folder could not
        be listed (`unread`), a folder lay below `max_depth` and was not listed (`too_deep`), the budget or `max_entries` ended the
        walk, or the link dropped (`link_error`). Policy skips are not "incomplete": the text only counts them. Names the console
        itself cannot return (not printable ASCII, or too long) are missing from every listing, and nothing counts them."""
        if not isinstance(pattern, str) or not 1 <= len(pattern) <= FIND_MAX_PATTERN:
            return refused(Reason.BAD_ARGUMENT, f"pattern is 1 to {FIND_MAX_PATTERN} characters")
        if not 1 <= max_depth <= 12 or not 1 <= max_entries <= MAX_LIST_ENTRIES:
            return refused(Reason.BAD_ARGUMENT, f"max_depth is 1 to 12 and max_entries is 1 to {MAX_LIST_ENTRIES}")
        target = link_files.path(root)
        decision = with_ftp_hint(await runner.decide("n3ds_find", link_only=True), FIND_FTP_HINT)
        if decision.refusal is None and (barred := link_files.read_refusal("list", target)) is not None:
            return render(barred, f"find under {scrub_path(root)}")
        needle = pattern.casefold()
        state: dict[str, Any] = {"matches": [], "seen": 0, "skipped": 0, "truncated": False, "budget_end": False, "error": None,
                 "unread": 0, "link_lost": False, "too_deep": 0, "link_error": None}

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            ops = FsOps(lk)
            end = lk.clock.now() + min(budget_s, FIND_WALK_S)
            queue: deque[tuple[str, int]] = deque([(target, 1)])
            while queue and not state["truncated"]:
                folder, depth = queue.popleft()
                if link_files.read_refusal("list", folder) is not None:
                    state["skipped"] += 1
                    continue
                left = end - lk.clock.now()
                if left < FIND_MIN_LEFT_S:
                    state["truncated"] = state["budget_end"] = True
                    break
                got = ops.list(folder, left, max(max_entries - state["seen"], 0) + 1)  # one more than may still be used: that one tells "left out"
                if got.kind is not link.ResultKind.OK:
                    out_of_time = lk.clock.now() >= end
                    if got.code in LOST_CODES:
                        if folder == target and not (got.code == "link_lost" and out_of_time):
                            return got  # the link really dropped at the root: FAILED, and only then is the route marked lost
                        state["truncated"] = state["link_lost"] = True
                        state["budget_end"] = out_of_time and got.code == "link_lost"
                        state["link_error"] = f"{scrub_path(folder)}: {got.code}"
                        break
                    if folder == target:
                        return got
                    state["unread"] += 1  # one folder the console could not list (gone mid walk, ...): the walk goes on
                    state["error"] = state["error"] or f"{scrub_path(folder)}: {got.code}"
                    continue
                for entry in got.value:  # type: ignore[union-attr]
                    if state["seen"] >= max_entries:
                        state["truncated"] = True
                        break
                    state["seen"] += 1
                    child = f"{folder.rstrip('/')}/{entry.name}"
                    hidden = title_mask(entry.name) is not None
                    if not hidden and fnmatch.fnmatchcase(entry.name.casefold(), needle):
                        state["matches"].append({"path": scrub_path(child), "size": entry.size, "is_dir": entry.is_dir, "mtime": entry.mtime})
                    if entry.is_dir and depth < max_depth:
                        queue.append((child, depth + 1))
                    elif entry.is_dir:
                        state["too_deep"] += 1  # a folder below max_depth: never listed
                if state["seen"] >= max_entries and queue:
                    state["truncated"] = True  # a folder is still queued; an entry left out was marked above
            return link.Settled(link.ResultKind.OK, "ok", "console_reply")

        def done(settled: link.Settled) -> ToolResult:
            shown = scrub_path(root)
            if settled.kind is not link.ResultKind.OK:
                return render(settled, f"find under {shown}")
            extra = {k: state[k] for k in ("error", "link_error") if state[k]}
            return ok(f"{_find_incomplete(state)}{len(state['matches'])} matches in {state['seen']} entries under {shown}",
                      matches=state["matches"], seen=state["seen"], skipped=state["skipped"], unread=state["unread"],
                      too_deep=state["too_deep"], truncated=state["truncated"], budget_end=state["budget_end"], route="link", **extra)

        return await runner.run(session, "n3ds_find", f"find under {scrub_path(root)}", call, decision=decision, render_with=done,
                                margin_s=FILE_MARGIN_S)

    async def n3ds_crash_get(session: GateSession, name: str, dir: str = "arm11", decode: bool = False) -> ToolResult:  # noqa: A002
        """Read one crash file (a file name from n3ds_crash_list; dir is arm11 or arm9). Link only, read-only. The text is
        kept in the run folder when a run is open. decode=true reads the Luma crash report into registers, the fault, the process and
        up to 8 candidate frames (PC, LR and stack words that fall in the app's functions), with file and line when the app's
        ELF is known; without a manifest or ELF it still gives the registers and says why there are no symbols."""
        if dir not in ("arm11", "arm9") or not _CRASH_NAME.fullmatch(name or "") or ".." in name or name.endswith("."):  # N2: x.nds. is an alias of x.nds
            return refused(Reason.BAD_ARGUMENT, "dir is arm11 or arm9 and name is a plain file name from n3ds_crash_list")
        target = f"/luma/dumps/{dir}/{name}"
        if is_image_path(f"sdmc:{target}"):  # KP0: the name pattern takes x.nds; an image is never read, whatever its folder
            return refused(Reason.PATH_POLICY, IMAGE_FIX)
        decision = with_ftp_hint(await runner.decide("n3ds_crash_get", link_only=True), CRASH_FTP_HINT)
        got: dict[str, Any] = {}

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            return FsOps(lk).get(target, LINK_CAP_BYTES, budget_s)

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is not link.ResultKind.OK:
                return render(settled, f"crash get {name}")
            data: bytes = settled.value  # type: ignore[assignment]
            saved = ""
            folder = folder_of()
            if folder is not None:
                (folder / "files").mkdir(exist_ok=True)
                saved = str(folder / "files" / f"crash-{dir}-{name}")
                Path(saved).write_bytes(data)
            got.update(data=data, saved=saved)
            return ok(f"read {len(data)} bytes from {target}", path=target, size=len(data), saved_to=saved or None, route="link", **_preview(data, target))

        result = await runner.run(session, "n3ds_crash_get", f"crash get {name}", call, decision=decision, render_with=done, margin_s=FILE_MARGIN_S)
        if not decode or result.is_error or "data" not in got:
            return result
        try:
            report = parse_luma_crash(got["data"])
        except CrashUndecodable as exc:
            where = f" The raw file is at {got['saved']}." if got["saved"] else ""
            return failed(Reason.CRASH_UNDECODABLE, f"{target}: {exc}.{where}", path=target, saved_to=got["saved"] or None)
        frames_found: list[Any] = []
        note: str | None = None
        symbols = crash_symbols(report.title_id) if crash_symbols is not None and report.title_id else None
        if report.processor == 9:
            note = "an ARM9 dump names no process"
        elif report.title_id is None:
            note = "the dump names no process"
        elif symbols is None:
            note = "no accepted manifest for this title"
        elif symbols.expected_build_id is None:
            note = "the manifest's build id is not known yet (no boot.txt was read for it)"
        else:
            where = cache_dir() if cache_dir is not None else state_dir() / "symcache"
            try:
                sym = await Symbolizer.load_async(symbols.read_elf, build_id_symbol=symbols.build_id_symbol,
                                                  expected_build_id=symbols.expected_build_id, cache_dir=where)
                frames_found = candidate_frames(report, sym)
            except Refused as exc:
                note = f"{exc.reason.value}: {exc.text}"  # the file was read: OK with the registers, never REFUSED
        text = summary(report, frames_found, note)
        body = report_data(report, frames_found, note)
        if (folder := folder_of()) is not None:
            try:
                path = evidence_path(folder, "files", f"crash-{dir}-{name}.json")
                path.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
                body["decoded_to"] = str(path)
            except EvidenceRefused:
                pass  # the run folder is in a git tree: nothing is saved there (R7)
        kept = {k: v for k, v in result.data.items() if k not in ("preview", "preview_hex")}  # the decode replaces the raw preview
        return dataclasses.replace(result, text=f"{text}\n{result.text}", data={**kept, **body})

    async def n3ds_errf_check(session: GateSession) -> ToolResult:
        """Look at the top screen for Rosalina's error screen (an "An error occurred" fatal err:f that the debugger never sees)
        and recover. A live catch refuses it first (REFUSED catch_live or catch_stopped, before any press). No screen: OK "no error screen". With the screen: press A when input is armed (up to 5 s for the log
        to grow), force a reboot, then read /luma/errdisp.txt and say what it holds; the shot or the file is kept in the run
        folder. In unattended mode, with the screen up, nothing is pressed and nothing restarted (REFUSED needs_human). Needs the saved template errdisp-top (saved once at the first hardware sitting)."""
        if (held := catch_guard(getattr(console, "gdb", None))) is not None:  # R1.7 / X12: the press reboots the console under a live catch
            return held
        try:
            template = TemplateStore(templates_dir() if templates_dir else state_dir() / "templates").load(errfcheck.TEMPLATE_NAME)
        except TemplateError as exc:
            return refused(Reason.BAD_ARGUMENT, f"{exc}; save the errdisp-top template of the error screen first (n3ds_template_save)")
        decision = await runner.decide("n3ds_errf_check", link_only=True)
        seen: dict[str, Any] = {}

        def look(lk: link.Link, budget_s: float) -> link.Settled:
            shot = lk.read_only(frames.ROLE_CONTROL, lambda c: c.shot_exact(frames.SCREEN_TOP, deadline_s=max(min(budget_s, link.SHOT_DEADLINE_S), 0.5)))
            if shot.kind is not link.ResultKind.OK:
                return shot
            pixels = shot.value.pixels.get("top")  # type: ignore[union-attr]
            if pixels is None:
                return link._failed("no_picture", "read_only", "the console sent no top picture")
            try:
                matched, score = errfcheck.screen_matches(pixels, template)
            except (TemplateError, ImageError) as exc:
                return link._failed("bad_picture", "read_only", f"the picture cannot be compared with the template: {exc}")
            seen.update(matched=matched, score=score, pixels=pixels, armed=errfcheck.input_armed(lk.last_status),
                        boot=errfcheck.read_boot_count(lk) if matched else None)  # the count before the press: a higher one after is the reboot
            if not matched and link_files.errdisp_size is None and link_files.read_refusal("stat", errfcheck.ERRDISP_PATH) is None:
                seen["size"] = errfcheck.file_size(FsOps(lk), 2.0)  # no screen: the log's length now is the baseline for the first hit
            return shot

        looked = await runner.run(session, "n3ds_errf_check", "errf check", look, decision=decision,
                                  render_with=lambda s: render(s, "errf check") if s.kind is not link.ResultKind.OK else ok("looked"), margin_s=FILE_MARGIN_S)
        if looked.is_error:
            return looked
        if not seen.get("matched"):
            if seen.get("size") is not None and link_files.errdisp_size is None:
                link_files.errdisp_size = seen["size"]
            return ok("no error screen", score=round(seen["score"], 2), route="link")

        def keep_shot(stamp: str) -> str | None:
            """The picture of the error screen in the run folder, or None when there is none to write it to."""
            if (folder := folder_of()) is None:
                return None
            try:
                path = evidence_path(folder, "shot", f"errf-{stamp}-top.png")
                path.write_bytes(encode_png(seen["pixels"]))
            except (EvidenceRefused, ImageError):
                return None
            return str(path)

        if await session.is_unattended():  # the restart here is forced: nobody there may allow it
            kept_shot = keep_shot(_stamp(console))
            held_back = refused(Reason.NEEDS_HUMAN, "the error screen is up; nobody is at the guard window, so nothing was pressed "
                                "and the console was not restarted")
            return dataclasses.replace(held_back, data={"route": "link", "saved_to": kept_shot, "shot_saved_to": kept_shot})
        pressed, press_note = False, ""
        if seen["armed"]:
            hold = min(hold_cap_ms(session.console.calibration), MAX_GAP_MS)
            gap = min(int(session.console.calibration.param("press_gap_ms")), MAX_GAP_MS)
            outcome = await session.play(press_steps(("A",), hold, gap))
            pressed = bool(outcome.ok)
            press_note = "" if pressed else f"; the A press failed ({outcome.error})"
        held: dict[str, Any] = {}

        def recover_call(lk: link.Link, budget_s: float) -> link.Settled:
            rec = errfcheck.recover(lk, FsOps(lk), pressed=pressed, baseline=link_files.errdisp_size, budget_s=budget_s,
                                    read_allowed=lambda p: link_files.read_refusal("read", p), boot_before=seen.get("boot"))
            held["rec"] = rec
            return rec.settled if rec.settled is not None else link.Settled(link.ResultKind.OK, "ok", "console_reply")

        def finish(settled: link.Settled) -> ToolResult:
            if settled.kind is not link.ResultKind.OK:
                return render(settled, "errf check")
            rec = held["rec"]
            stamp = _stamp(console)
            baseline = link_files.errdisp_size
            fresh = rec.text is not None and (baseline is None or (rec.file_size or 0) > baseline)
            folder = folder_of()
            kept: str | None = None
            if rec.file_size is not None:
                link_files.errdisp_size = rec.file_size
            if fresh and folder is not None:
                try:
                    path = evidence_path(folder, "crash", f"errdisp-{stamp}.txt")
                    path.write_bytes(rec.text)  # type: ignore[arg-type]
                    kept = str(path)
                except EvidenceRefused:
                    pass
            shot_kept = keep_shot(stamp)  # on every match, not only when the log gave nothing new
            if fresh:
                entry = parse_errdisp(rec.text.decode("utf-8", "replace"))  # type: ignore[union-attr]
                tail = "" if baseline is not None else " (no earlier check, so this entry may be an old one)"
                return ok(f"error screen: {errfcheck.describe(entry)}; recovered by reboot{press_note}{tail}", route="link", saved_to=kept, shot_saved_to=shot_kept,
                          error_type=entry.error_type, process=entry.process, title_id=entry.title_id, pc=entry.pc, pressed_a=pressed)
            what = "no errdisp file" if rec.text is None else "no new errdisp entry"  # the file did not grow past the last check's length
            return ok(f"error screen: {what}; recovered by reboot{press_note}", route="link", saved_to=shot_kept, shot_saved_to=shot_kept, pressed_a=pressed)

        return await runner.run(session, "n3ds_errf_check", "errf check", recover_call, decision=decision, render_with=finish,
                                margin_s=FILE_MARGIN_S, effect="errf check may be restarting the console",
                                wrote=lastwrite.NOT_A_WRITE)

    budgets = {"n3ds_mkdir": LINK_BUDGET, "n3ds_rename": LINK_BUDGET, "n3ds_hash": _hash_budget,
               "n3ds_crash_list": LINK_BUDGET, "n3ds_find": FIND_BUDGET, "n3ds_crash_get": transfer_budget(), "n3ds_errf_check": ERRF_BUDGET}
    kit_reasons = {"n3ds_crash_get": frozenset({Reason.CRASH_UNDECODABLE, Reason.ELF_MISMATCH, Reason.ELF_TOO_BIG}),
                   "n3ds_errf_check": frozenset({Reason.NEEDS_HUMAN})}
    return [ToolSpec(fn.__name__, fn, Kind.CONSOLE, fn.__doc__ or "", budgets[fn.__name__], reasons=kit_reasons.get(fn.__name__, frozenset()),
                     guard_free=by_ftp if fn is n3ds_hash else None)
            for fn in (n3ds_mkdir, n3ds_rename, n3ds_hash, n3ds_crash_list, n3ds_find, n3ds_crash_get, n3ds_errf_check)]


def _hash_budget(args: Mapping[str, Any]) -> ToolBudget:
    """``n3ds_hash``: its own `timeout_s`, so only a call that asks for a long time needs a long lease."""
    seconds = args.get("timeout_s", 30)
    if not 30 <= seconds <= HASH_MAX_S:
        raise ValueError(f"timeout_s must be 30 to {HASH_MAX_S} seconds")
    return ToolBudget.of(float(seconds))


def build_file_tools(
    console: Console, files: SdFiles, *, put_sources: Callable[[], Sequence[str]] = default_put_sources,
    link_files: LinkFiles | None = None, ftp: FtpRunner | None = None, records: Path | None = None,
) -> list[ToolSpec]:
    """Return the file tool specs, bound to ``console`` and the real ``files`` service. ``ftp`` is this console's FTP road
    (FTP-PLAN; ``n3ds_exists`` is its first user): None builds none, and ``route="ftp"`` is then REFUSED.

    ``put_sources`` returns the host directories (besides the run folder) a put may read from; by default the
    ``put_sources`` list of ``console.toml``, read afresh on every call.
    """
    own_id = current_console_id()  # the slot's id: the build runs inside ``using_console``

    def run_folder() -> Path | None:
        info = console.run.current()
        return Path(info.folder) if info and Path(info.folder).is_dir() else None

    async def _link_run(session: GateSession, tool: str, what: str, call: Callable[[link.Link, float], link.Settled],
                        decision: Any, done: Callable[[link.Settled], ToolResult], *, effect: bool = False,
                        wrote: lastwrite.Wrote | None = None, look: Callable[[link.Link, float], None] | None = None) -> ToolResult:
        assert link_files is not None  # noqa: S101
        return await link_files.runner.run(session, tool, what, link_files.tagged(call) if effect else call, decision=decision,
                                           render_with=done, margin_s=FILE_MARGIN_S,
                                           effect=f"{what} may be under way on the console" if effect else None, wrote=wrote, look=look)

    def _removes(what: str) -> Callable[[], None]:
        return lambda: lastwrite.note_unknown(lastwrite.here(), lastwrite.FILE_SLOT, what)

    def _unnoted(what: str) -> ToolResult | None:
        """The stock road marks no effect, so its note is written here, before anything of the write is sent."""
        try:
            _removes(what)()
        except OSError:
            return failed(Reason.STATE_DIR_UNUSABLE, f"{what}: the note of the last write could not be kept on this Mac, so nothing was sent")
        return None

    def _read_call(op: Callable[[FsOps, str, float], link.Settled], target: str, kind: str) -> Callable[[link.Link, float], link.Settled]:
        def call(lk: link.Link, budget_s: float) -> link.Settled:
            return link_files.read_refusal(kind, target) or op(FsOps(lk), target, budget_s)  # type: ignore[union-attr]

        return call

    async def _link_exists(session: GateSession, path: str, decision: Any) -> ToolResult:
        target = link_files.path(path)  # type: ignore[union-attr]

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is link.ResultKind.OK:
                return ok(f"{path} exists", exists=True, is_dir=settled.value.is_dir, size=settled.value.size, route="link")  # type: ignore[union-attr]
            if settled.kind is link.ResultKind.FAILED and settled.code == "not_found":
                return ok(f"{path} does not exist", exists=False, route="link")
            return render(settled, f"exists {path}")

        return await _link_run(session, "n3ds_exists", f"exists {path}", _read_call(lambda o, t, b: o.stat(t, b), target, "stat"), decision, done)

    async def _link_get_range(session: GateSession, path: str, offset: int, length: int, decision: Any) -> ToolResult:
        target = link_files.path(path)  # type: ignore[union-attr]

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            if (refusal := link_files.read_refusal("read", target)) is not None:  # type: ignore[union-attr]
                return refusal
            ops = FsOps(lk)
            found = ops.stat(target, budget_s)
            if found.kind is not link.ResultKind.OK:
                return found
            entry = found.value
            if entry.is_dir:  # type: ignore[union-attr]
                return link._failed("is_dir", "console_reply", f"{target} is a folder")
            size = int(entry.size)  # type: ignore[union-attr]
            if offset + length > size:
                return link._refused("bad_request", f"the range {offset}..{offset + length} is past the end: {target} is {size} bytes")
            got = ops.read_range(target, offset, length)
            if got.kind is link.ResultKind.OK:
                return dataclasses.replace(got, value=(got.value, size))
            return got

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is not link.ResultKind.OK:
                return render(settled, f"get {path} {offset}+{length}")
            data, size = settled.value  # type: ignore[misc]
            sha256 = hashlib.sha256(data).hexdigest()
            console.run.record({"event": "get", "path": path, "offset": offset, "size": len(data), "file_size": size, "route": "link"})
            return ok(f"read bytes {offset}..{offset + len(data)} ({len(data)} bytes) of {size} from {path}, SHA-256 of the bytes read {sha256} "
                      "(each read verified against the console's SHA-256)", offset=offset, length=len(data), file_size=size, sha256=sha256,
                      route="link", cap_bytes=LINK_CAP_BYTES, **_preview(data, target))

        return await _link_run(session, "n3ds_get", f"get {path} {offset}+{length}", call, decision, done)

    async def _link_get(session: GateSession, path: str, decision: Any) -> ToolResult:
        target = link_files.path(path)  # type: ignore[union-attr]

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is not link.ResultKind.OK:
                missed = render(settled, f"get {path}")
                return dataclasses.replace(missed, text=f"{missed.text}; {TREE_HINT}") if settled.code == "too_big" else missed
            data: bytes = settled.value  # type: ignore[assignment]
            digest, saved = save_get(console, path, data, route="link")
            return ok(f"read {len(data)} bytes from {path} (whole file, verified against the console's SHA-256)", size=len(data), sha1=digest,
                      saved_to=saved or None, cap_bytes=LINK_CAP_BYTES, route="link", **_preview(data, target))

        return await _link_run(session, "n3ds_get", f"get {path}", _read_call(lambda o, t, b: o.get(t, LINK_CAP_BYTES, b), target, "read"), decision, done)

    async def _link_put(session: GateSession, data: bytes, path: str, decision: Any) -> ToolResult:
        target = link_files.path(path)  # type: ignore[union-attr]
        await link_files.check_saves(session, "save-file put", target)  # type: ignore[union-attr]
        stood = [lastwrite.BEFORE_UNKNOWN]

        def look(lk: link.Link, budget_s: float) -> None:
            if link_files.wall("write", target, None, link_files.runner.grants.folders) is None:  # type: ignore[union-attr]
                stood[0] = lastwrite.look_before(lambda: FsOps(lk).stat(target, min(budget_s, lastwrite.LOOK_BUDGET_S)))

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            refusal = link_files.wall("write", target, None, link_files.runner.grants.folders)  # type: ignore[union-attr]
            return refusal if refusal is not None else FsOps(lk).write(target, data, budget_s)

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is link.ResultKind.OK:
                v: Any = settled.value
                return ok(f"wrote {v['size']} bytes to {target}, SHA-256 {v['sha256']} (read back by the console)", path=target,
                          size=v["size"], sha256=v["sha256"], resumes=v["resumes"], route="link")
            return render(settled, f"put {target}")

        return await _link_run(session, "n3ds_put", f"put {target}", call, decision, done, effect=True, look=look,
                               wrote=lambda: lastwrite.note_put(lastwrite.here(), target, hashlib.sha256(data).hexdigest(), len(data), stood[0]))

    async def _link_rm(session: GateSession, path: str, decision: Any) -> ToolResult:
        target = link_files.path(path)  # type: ignore[union-attr]
        await link_files.check_saves(session, "save-file rm", target)  # type: ignore[union-attr]

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            refusal = link_files.wall("delete", target, None, link_files.runner.grants.folders)  # type: ignore[union-attr]
            return refusal if refusal is not None else FsOps(lk).delete(target, budget_s)

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is link.ResultKind.FAILED and settled.code == "not_found":
                return ok(f"{path} was already gone", deleted=False, route="link")
            if settled.kind is link.ResultKind.OK:
                return ok(f"deleted {path}", deleted=True, route="link")
            return render(settled, f"rm {path}")

        return await _link_run(session, "n3ds_rm", f"rm {path}", call, decision, done, effect=True, wrote=_removes(f"rm {path}"))

    async def _link_rm_tree(session: GateSession, path: str, decision: Any) -> ToolResult:
        """``n3ds_rm recursive``: the Mac walks the folder and sends one delete per entry, deepest first (PLAN 6.6). Nothing is
        sent until the root has passed ``holds_protected_tree`` and every entry has passed the wall (M6 re-check 3 N5)."""
        target = link_files.path(path)  # type: ignore[union-attr]

        await link_files.check_saves(session, "save-file rm", target)  # type: ignore[union-attr] - before: the walk lists and deletes in one call

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            return remove_tree(link_files, FsOps(lk), target, budget_s)  # type: ignore[arg-type]

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is link.ResultKind.FAILED and settled.code == "not_found":
                return ok(f"{path} was already gone", deleted=False, route="link")
            if settled.kind is link.ResultKind.OK:
                return ok(f"deleted {path} and the {settled.value} entries below it", deleted=True, entries=settled.value, route="link")
            return render(settled, f"rm -r {path}")

        return await _link_run(session, "n3ds_rm", f"rm -r {path}", call, decision, done, effect=True, wrote=_removes(f"rm -r {path}"))

    async def _link_ls(session: GateSession, path: str, decision: Any) -> ToolResult:
        target = link_files.path(path)  # type: ignore[union-attr]

        def done(settled: link.Settled) -> ToolResult:
            if settled.kind is not link.ResultKind.OK:
                return render(settled, f"ls {path}")
            rows = shown_entries([_entry_dict(e) for e in settled.value])  # type: ignore[union-attr]
            return ok(f"{len(rows)} entries in {path}", entries=rows, truncated=False, seen=len(rows), route="link")

        return await _link_run(session, "n3ds_ls", f"ls {path}", _read_call(lambda o, t, b: o.list(t, b), target, "list"), decision, done)

    async def _ftp_exists(session: GateSession, path: str, requested: str) -> Any:
        """The FTP road of ``exists``: an ``FtpOutcome`` (its ``result`` None: no ftpd, the caller goes on). The fence runs on the open
        connection, before the one command that names the path."""
        from threeds_mcp.files.ftpfence import read_fence, shown_path  # noqa: PLC0415 - ftpfence imports this module

        def work(conn: Any, marks: Any) -> ToolResult:
            fenced = read_fence(link_files, "stat", path, wide=requested == "ftp")  # type: ignore[arg-type]
            if fenced.refusal is not None:
                return with_route(fenced.refusal)
            shown = shown_path(link_files, fenced.path)  # type: ignore[arg-type]
            got = conn.stat(fenced.path)
            if isinstance(got, Done):
                return ok(f"{shown} exists", exists=True, is_dir=got.value.is_dir, size=got.value.size)
            if isinstance(got, Absent):
                return ok(f"{shown} does not exist", exists=False)
            return fault_result(got, f"exists {shown}")

        return await ftp.run(session, "exists", work, forced=requested == "ftp")  # type: ignore[union-attr]

    async def _ftp_ls(session: GateSession, path: str, requested: str) -> Any:
        """The FTP road of ``ls``: an ``FtpOutcome``. Fences first (``list``), then ``MLSD``; names are masked from their raw form
        by ``shown_entries``, and only the names that were not masked are cleaned (``sanitise_name``)."""
        from threeds_mcp.files.ftpfence import read_fence, shown_path  # noqa: PLC0415 - ftpfence imports this module

        def work(conn: Any, marks: Any) -> ToolResult:
            fenced = read_fence(link_files, "list", path, wide=requested == "ftp")  # type: ignore[arg-type]
            if fenced.refusal is not None:
                return with_route(fenced.refusal)
            shown = shown_path(link_files, fenced.path)  # type: ignore[arg-type]
            got = conn.list(fenced.path)
            if isinstance(got, Fault):
                return fault_result(got, f"ls {shown}")
            raw = [{"name": e.name, "size": e.size, "is_dir": e.is_dir, "mtime": None} for e in got.value.entries]
            masked = shown_entries(raw)
            rows: list[dict[str, Any]] = []
            for before, after in zip(raw, masked, strict=True):
                if after["name"] != before["name"]:  # masked: the raw name is gone
                    rows.append(after)
                elif (clean := sanitise_name(before["name"])) is not None:
                    rows.append({**after, "name": clean})
            truncated = got.value.truncated
            note = f" (truncated: more entries exist than the {len(raw)} shown; {TREE_HINT})" if truncated else ""
            unread = got.value.unread
            if unread:
                note += f" ({unread} lines of ftpd's listing could not be read and are not shown)"
            return ok(f"{len(rows)} entries in {shown}{note}", entries=rows, truncated=truncated, seen=len(raw), unread=unread)

        return await ftp.run(session, "ls", work, forced=requested == "ftp")  # type: ignore[union-attr]

    async def _ftp_get(session: GateSession, path: str, requested: str) -> Any:
        """The FTP road of a whole-file ``get``: bytes are saved and recorded only after the length matched."""

        def work(conn: Any, marks: Any) -> ToolResult:
            read = ftp_whole_file(link_files, conn, path, "get", FTP_GET_CAP_BYTES, wide=requested == "ftp")  # type: ignore[arg-type]
            if isinstance(read, ToolResult):
                return read
            shown, data = read
            digest, saved = save_get(console, path, data, route="ftp")
            target = link_files.path(path)  # type: ignore[union-attr]
            plain = not session.guard_waived and link_files.read_refusal("read", target) is None  # type: ignore[union-attr]
            return ok(f"read {len(data)} bytes from {shown} (whole file; the length matched ftpd's size, the SHA-256 is this Mac's own)",
                      size=len(data), sha1=digest, sha256=hashlib.sha256(data).hexdigest(), verified="length", saved_to=saved or None,
                      cap_bytes=FTP_GET_CAP_BYTES, **_preview(data, target, allowed=plain))

        return await ftp.run(session, "get", work, forced=requested == "ftp")  # type: ignore[union-attr]

    async def n3ds_exists(session: GateSession, path: str, route: str = "auto") -> ToolResult:
        """Say whether an SD path exists (a stat; never opens a file). Paths: sdmc:/... as policy allows. On the link route the
        scope is the same read list plus `/luma/dumps` (not the console's wider reach). `route`: auto (default: link, then FTP,
        then stock), link, ftp or stock; a road that is not there is REFUSED and never replaced. FTP route (ftpd open on the console;
        no debugger needed): the same read list; a folder that only a grant opens is write-only on every road, and a game image name is
        refused before any road. Stock route: needs the debugger. The reply names its road."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        if (barred := image_refusal(path)) is not None:
            return barred
        road = await link_files.runner.decide("n3ds_exists", requested=requested) if link_files is not None else None
        if road is not None and requested == "link" and road.refusal is not None:
            return road.refusal  # the named road is not there: nothing sent, no other road
        if road is not None and road.route == "link" and road.refusal is None:
            return await _link_exists(session, path, road)
        if requested == "link":
            return refused(Reason.LINK_UNREACHABLE, "the link route is not set up on this server")
        missed: Any = None  # an FtpOutcome whose look found no ftpd: its note goes on the stock answer
        if road is not None and road.try_ftp and ftp is not None:
            outcome = await _ftp_exists(session, path, requested)
            if outcome.result is not None:
                return outcome.result
            missed = outcome
        elif requested == "ftp":
            return with_route(refused(Reason.FTP_UNREACHABLE, "exists over FTP: FTP is not set up for this console (no address)"))
        await session.require_gdb()  # the stock route needs the debugger (vFile); the link route does not
        found = await files.exists(path)
        result = ok(f"{path} {'exists' if found else 'does not exist'}", exists=found, route="stock")
        return missed.finish(result) if missed is not None else result

    async def n3ds_get(session: GateSession, path: str, offset: int | None = None, length: int | None = None, route: str = "auto") -> ToolResult:
        """Read a file from the SD card (manifest logs/saves/writable, sdmc:/3ds-mcp/, own shots, read_paths).
        Capped at 30 s x the calibrated vFile throughput; the file is kept in the run folder when a run is open. On the link
        route (whole file, SHA-256 checked, at most 4 MiB) the scope is that read list plus `/luma/dumps`; a granted folder is
        write-only and /luma/mcp (grants, config, key) is never readable.
        Link route only: `offset` and `length` together (both or neither; offset >= 0, length 1 to 4 MiB) read that range of the
        file (an 8 MB file is two 4 MiB reads); a range past the end is REFUSED. The reply says the range, the file's size and
        the SHA-256 of the bytes read. The stock and FTP routes refuse a range.
        `route`: auto (default: link, then FTP when ftpd is open, then stock), link, ftp or stock; a road that is not there is
        REFUSED and never replaced. Over FTP the whole file (at most 4 MiB) is read and its length checked against ftpd's size; the
        SHA-256 is this Mac's own, `verified` says "length"; the FTP route reads the same scope as the link route (a granted folder is
        write-only on every road). Stock route: needs the debugger and reads only the files named above. The reply names its road."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        if (offset is None) != (length is None):
            return refused(Reason.BAD_ARGUMENT, "give offset and length together, or neither")
        ranged = offset is not None
        if (barred := image_refusal(path)) is not None:  # KP0: before the route, so no link is made for an image name
            if not ftp_rules.FTP_GAMES_TO_MAC:
                return barred
            return refused(Reason.PATH_POLICY, f"{IMAGE_FIX} through this call; {TREE_HINT}")
        if ranged and (not isinstance(offset, int) or not isinstance(length, int) or isinstance(offset, bool) or isinstance(length, bool)
                       or offset < 0 or not 1 <= length <= LINK_CAP_BYTES):
            return refused(Reason.BAD_ARGUMENT, f"offset must be 0 or more and length 1 to {LINK_CAP_BYTES} (one read)")
        road = await link_files.runner.decide("n3ds_get", requested=requested) if link_files is not None else None
        if road is not None and requested == "link" and road.refusal is not None:
            return road.refusal  # the named road is not there: nothing sent, no other road
        if road is not None and road.route == "link" and road.refusal is None:
            if ranged:
                return await _link_get_range(session, path, offset, length, road)  # type: ignore[arg-type]
            return await _link_get(session, path, road)
        if requested == "link":
            return refused(Reason.LINK_UNREACHABLE, "the link route is not set up on this server")
        if ranged:
            return refused(Reason.BAD_ARGUMENT, "a range read needs the Rosalina link; the stock and FTP routes read the whole file")
        missed: Any = None  # an FtpOutcome whose look found no ftpd: its note goes on the stock answer
        if road is not None and road.try_ftp and ftp is not None:
            outcome = await _ftp_get(session, path, requested)
            if outcome.result is not None:
                return outcome.result
            missed = outcome
        elif requested == "ftp":
            return with_route(refused(Reason.FTP_UNREACHABLE, "get over FTP: FTP is not set up for this console (no address)"))
        await session.require_gdb()
        try:
            data = await files.get(path)
        except FileNotFoundError:
            return failed(Reason.BAD_ARGUMENT, f"{path} does not exist", cap_bytes=files.cap_bytes)
        except FilesFailed as exc:
            return failed(exc.reason, exc.text, cap_bytes=files.cap_bytes)
        tail = tail_status(data)  # Luma's pread never returns a final #, $, * or }: the copy may be one byte short
        digest, saved = await anyio.to_thread.run_sync(partial(save_get, console, path, data, tail=tail))
        result = ok(
            f"read {len(data)} bytes from {path}"
            + (" (one byte is missing: the file ends in #, $, * or }, which Luma cannot return)" if tail == "one_byte_missing"
               else " (possibly one byte short: a final #, $, * or } cannot be read)"),
            size=len(data), sha1=digest, saved_to=saved or None, tail=tail, possibly_one_byte_short=True,
            cap_bytes=files.cap_bytes, route="stock", **_preview(data, path),
        )  # fmt: skip
        return missed.finish(result) if missed is not None else result

    async def _ftp_put(session: GateSession, local: str, path: str, requested: str) -> Any:
        """The FTP road of ``put`` (FTP-PLAN 4.3): an ``FtpOutcome`` (its ``result`` None: no ftpd, the caller goes on). Order: the fence
        on X (nothing is opened yet), the host file (twice 4 MiB, two passes), and only then the connection."""
        from threeds_mcp.files.ftpfence import change_fence, shown_path, shown_text  # noqa: PLC0415 - ftpfence imports this module
        from threeds_mcp.files.ftpput import FTP_PUT_CAP_BYTES, PutEnv, ftp_put  # noqa: PLC0415 - ftpput stays out of the module's import cycle
        from threeds_mcp.files.ftprecord import put_recorder  # noqa: PLC0415

        target = link_files.path(path)  # type: ignore[union-attr]
        forced = requested == "ftp"
        read_host = partial(_check_local, local, 2 * FTP_PUT_CAP_BYTES, run_folder=run_folder(), sources=put_sources(), one_pass=False, hint="")
        sent: list[bytes] = [b""]
        if forced:  # a forced road keeps the fence and the host file's 4 MiB limit in front; auto looks for ftpd first (FTPFIX M1)
            if (refusal := change_fence(link_files, "write", target)) is not None:  # type: ignore[arg-type]
                return FtpOutcome(with_route(refusal))
            sent[0] = await anyio.to_thread.run_sync(read_host)

        def work(conn: Any, marks: Any) -> ToolResult:
            if not forced:
                if (refusal := change_fence(link_files, "write", target)) is not None:  # type: ignore[arg-type]
                    return with_route(refusal)
                sent[0] = read_host()
            data = sent[0]
            env = PutEnv(
                reopen=ftp.reopen,  # type: ignore[union-attr]
                fence=lambda op, one, other: change_fence(link_files, op, one, other),  # type: ignore[arg-type]
                state_sent=marks.state_sent, effect=marks.effect,
                show=lambda text, *paths: shown_text(link_files, text, *paths),  # type: ignore[arg-type]
                record=put_recorder(records or state_dir(), own_id),
            )  # fmt: skip
            return ftp_put(conn, env, target, data)

        outcome = await ftp.run(session, "put", work, forced=requested == "ftp", change=True)  # type: ignore[union-attr]
        done = outcome.result
        data = sent[0]
        if done is not None and done.cls is not ResultClass.REFUSED:  # something was sent: one `put` line, whatever the outcome
            console.run.record({"event": "put", "path": shown_path(link_files, target), "outcome": done.cls.value, "size": len(data),  # type: ignore[arg-type]
                                "sha256": hashlib.sha256(data).hexdigest(), "route": "ftp"})
        return outcome

    async def _stock_branch(session: GateSession, call: Callable[[], Awaitable[ToolResult]]) -> ToolResult:
        """The stock road's answer, whatever its kind, naming its road (FTPFIX m8: REFUSED and FAILED carried no ``route``). A ``Refused``
        that the gate would turn into a plain REFUSED is turned here, so it carries the road too; any other state is left to the gate."""
        try:
            result = await call()
        except Refused as exc:
            if session.effect_pending is not None or session.unsettled or session.state_sent:
                raise
            result = refused(exc.reason, exc.text)
        return dataclasses.replace(result, data={**result.data, "route": "stock"})

    async def n3ds_put(session: GateSession, local: str, path: str, route: str = "auto") -> ToolResult:
        """Copy a host file to the SD card. `route`: auto (default: link, then FTP when ftpd is open, then stock), link, ftp or stock;
        a road that is not there is REFUSED and never replaced, and a fault on one road is never retried on another. The reply names its road.
        Stock route: below a manifest writable directory or sdmc:/3ds-mcp/ only (never sdmc:/luma/, the system data folder, card-root
        files or boot.firm/boot.3dsx); needs the debugger. The host file must be in the current run folder or a directory listed in
        put_sources in console.toml. Backs up an existing file into the run folder, reads back and compares SHA-1, restores on a
        mismatch.
        A save of an app (every save path in its manifest, kept copies too, a folder that holds one, a `.sav`) is not changed while that app runs.
        Budget: ONE 30 s / byte meter for the whole put (stat, back-up read, write,
        read-back, restore), lease 32 s; bytes are reserved so a restore fits: back-up + 2 x new + 2 x old <= cap (default 240 KB,
        so a new file may be 120 KB). Past 30 s it stops: worst case 31.2 s (1 s close grace + 0.2 s reconnect pause). A restore that
        cannot finish inside the budget is UNKNOWN and latches; the back-up path is in every Unknown text.
        Link route: at most 1 MiB, below /3ds-mcp, /3ds or a granted folder (never the probe tree or the evidence logs); the
        console checks the SHA-256 before it replaces the target.
        FTP route (ftpd open on the console; no debugger needed): at most 4 MiB. Outside /3ds and /3ds-mcp it only ADDS a file (a
        name that is there is REFUSED). The bytes go to a temporary name beside the target
        (`<name>.mcp-ftp-<six hex>`), are read back and compared (length and SHA-256), and only then replace the old file: the old file is
        renamed to `<name>.mcp-ftp-old`, the new one renamed into place, checked, and the old copy deleted. OK only when every step
        answered. A cut ends FAILED with the state named, or UNKNOWN (latched) when it cannot be found out. A leftover `.mcp-ftp-old`
        beside a target means an earlier put stopped half way: the next put is REFUSED until you look (it holds the old file; rename it
        back with `n3ds_rename` or delete it with `n3ds_rm`). Over FTP these are REFUSED: a save (a path with a segment `saves` or
        `extdata`, a name ending `.sav`, `.srm`, `.dsv` or `.sav.<anything>`, or a manifest's save; use `route="stock"` with the app
        closed). With two consoles configured a change over FTP needs the link's answer or the card tag (`3ds-mcp ftp-tag`). A cut can leave a temporary copy `<name>.mcp-ftp-<six hex>`: find these with `n3ds_ls` and delete them with
        `n3ds_rm`. With ftpd open, auto uses FTP and not the stock road. ftpd has no password by default: the first reply says so."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        road = await link_files.runner.decide("n3ds_put", requested=requested) if link_files is not None else None
        if road is not None and requested == "link" and road.refusal is not None:
            return road.refusal  # the named road is not there: nothing sent, no other road
        on_link = road is not None and road.route == "link" and road.refusal is None
        if requested == "link" and not on_link:
            return refused(Reason.LINK_UNREACHABLE, "the link route is not set up on this server")
        missed: Any = None  # an FtpOutcome whose look found no ftpd: its note goes on the stock answer
        if not on_link:
            if road is not None and road.try_ftp and ftp is not None:
                outcome = await _ftp_put(session, local, path, requested)
                if outcome.result is not None:
                    return outcome.result
                missed = outcome
            elif requested == "ftp":
                return with_route(refused(Reason.FTP_UNREACHABLE, "put over FTP: FTP is not set up for this console (no address)"))
        # read_local counts a put's bytes twice (cap // 2 is the largest file); the link sends them once, so it gets twice its limit (KF1)
        if on_link:
            data = await anyio.to_thread.run_sync(
                partial(_check_local, local, 2 * LINK_PUT_CAP_BYTES, run_folder=run_folder(), sources=put_sources(), one_pass=True)
            )
            return await _link_put(session, data, path, road)

        async def stock_put() -> ToolResult:
            await session.require_gdb()
            data = await anyio.to_thread.run_sync(
                partial(_check_local, local, files.cap_bytes, run_folder=run_folder(), sources=put_sources(), one_pass=False)
            )
            if (stopped := _unnoted("a put over the debugger's file road")) is not None:
                return stopped
            try:
                info = await files.put(path, data)
            except FilesFailed as exc:
                return failed(exc.reason, exc.text, cap_bytes=files.cap_bytes)
            detail = files.last_put
            return ok(
                f"wrote {info.size} bytes to {info.path}, read back SHA-1 {info.sha1}", path=info.path, size=info.size,
                sha1=info.sha1, created=detail.created, backup=detail.backup or None, backup_sha1=detail.backup_sha1 or None,
                moved_bytes=detail.moved_bytes, cap_bytes=files.cap_bytes, tail_unverified=detail.tail_unverified,
                backup_tail=detail.backup_tail or None, route="stock",
            )  # fmt: skip

        result = await _stock_branch(session, stock_put)
        return missed.finish(result) if missed is not None else result

    async def n3ds_rm(session: GateSession, path: str, recursive: bool = False, route: str = "auto") -> ToolResult:
        """Delete from the SD card. `route`: auto (default: link, then FTP when ftpd is open, then stock), link, ftp or stock; a road that
        is not there is REFUSED and never replaced. Stock route: delete a file this server created in this run (nothing else, ever).
        Link route: delete a file or an empty folder strictly below /3ds-mcp, /3ds or a granted folder (never the probe tree, the
        evidence logs or a system path). With recursive=true (link or FTP route) the folder and everything in it go, one delete per
        entry; a folder that holds evidence logs, a save, a kit folder or the test app's folder is refused before anything is sent, and
        at most 300 entries are walked. FTP route (ftpd open on the console; no debugger needed): a file or an empty folder (a folder that
        is not empty is FAILED: use recursive=true); saves (a path with a segment `saves` or `extdata`, a name ending `.sav`, `.srm`, `.dsv` or `.sav.<anything>`, a manifest's save
        or a folder that holds one, found anywhere in a recursive walk), a recursive delete of `/3ds/Checkpoint`, `/3ds/JKSM` or `/3ds/JKSV` themselves, a
        folder that only a grant opens and the protected places are REFUSED; ftpd open widens auto: stock deletes only what this server made, FTP
        anything below /3ds and /3ds-mcp that is not one of these, and with two consoles configured no change goes over FTP. A run that stops half way is
        FAILED `partial` with the count: call again. Over FTP a folder walk reads at most 300 entries. Leftover copies of an interrupted
        FTP put (`<name>.mcp-ftp-<six hex>` and `<name>.mcp-ftp-old`) are found with `n3ds_ls` and cleared with this tool. The reply names its road.
        A save of an app (every save path in its manifest, kept copies too, a folder that holds one, a `.sav`) is not changed while that app runs."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        road = await link_files.runner.decide("n3ds_rm", requested=requested) if link_files is not None else None
        if road is not None and requested == "link" and road.refusal is not None:
            return road.refusal  # the named road is not there: nothing sent, no other road
        if road is not None and road.route == "link" and road.refusal is None:
            return await (_link_rm_tree if recursive else _link_rm)(session, path, road)
        if requested == "link":
            return refused(Reason.LINK_UNREACHABLE, "the link route is not set up on this server")
        missed: Any = None  # an FtpOutcome whose look found no ftpd: its note goes on the stock answer
        if requested != "stock":
            if road is not None and road.try_ftp and ftp is not None:
                target = link_files.path(path)  # type: ignore[union-attr]
                outcome = await ftp_change(link_files, ftp, session, "rm -r" if recursive else "rm", requested, target, None,  # type: ignore[arg-type]
                                           ftp_rm_tree if recursive else ftp_rm, console.run.record)
                if outcome.result is not None:
                    return outcome.result
                missed = outcome
            elif requested == "ftp":
                return with_route(refused(Reason.FTP_UNREACHABLE, "rm over FTP: FTP is not set up for this console (no address)"))

        async def stock_rm() -> ToolResult:
            if recursive:
                return refused(Reason.PATH_POLICY, "recursive rm needs the Rosalina link or ftpd; the stock route deletes one file this server created")
            await session.require_gdb()
            if (stopped := _unnoted("a delete over the debugger's file road")) is not None:
                return stopped
            try:
                gone = await files.rm(path)
            except FilesFailed as exc:
                return failed(exc.reason, exc.text)
            return ok(f"deleted {path}" if gone else f"{path} was already gone", deleted=gone)

        result = await _stock_branch(session, stock_rm)
        return missed.finish(result) if missed is not None else result

    async def n3ds_ls(session: GateSession, path: str, route: str = "auto") -> ToolResult:
        """List an SD directory: through the link (the read list, the folders `list_scope` in console.toml opens, and `/luma/dumps`)
        or over ftpd (open on the console; no debugger needed). Names that are title ids show as "[a title id]".
        Game file names are shown, and with them which games the card holds: the names enter this chat and its log.
        `list_scope = "read"` keeps the listing to the read list. `route`: auto (default: link, then FTP), link or ftp; the stock
        route has no listing and is REFUSED. At most 500 entries are shown, and `truncated` says when more
        exist. The FTP route lists the same scope as the link route; ftpd is the only app it needs. The reply names its road."""
        try:
            requested = check_requested(route)
        except ValueError as exc:
            return refused(Reason.BAD_ARGUMENT, str(exc))
        if (barred := image_refusal(path)) is not None:
            return barred
        if requested == "stock":
            return refused(Reason.BAD_ARGUMENT, "the stock route has no listing; use the link or ftpd")
        road = await link_files.runner.decide("n3ds_ls", link_only=True, requested=requested) if link_files is not None else None
        if road is not None and requested == "link" and road.refusal is not None:
            return road.refusal  # the named road is not there: nothing sent, no other road
        if road is not None and road.route == "link" and road.refusal is None:
            return await _link_ls(session, path, road)
        if requested == "link":
            return refused(Reason.LINK_UNREACHABLE, "the link route is not set up on this server")
        missed: Any = None  # an FtpOutcome whose look found no ftpd: its note goes on the refusal
        if road is not None and road.try_ftp and ftp is not None:
            outcome = await _ftp_ls(session, path, requested)
            if outcome.result is not None:
                return outcome.result
            missed = outcome
        elif requested == "ftp":
            return with_route(refused(Reason.FTP_UNREACHABLE, "ls over FTP: FTP is not set up for this console (no address)"))
        base = road.refusal if road is not None and road.refusal is not None else refused(Reason.LINK_UNREACHABLE, "ls needs the Rosalina-MCP link")
        result = dataclasses.replace(base, text=f"{base.text}; or open ftpd on the console")
        return missed.finish(result) if missed is not None else result

    return [
        ToolSpec("n3ds_exists", n3ds_exists, Kind.CONSOLE, n3ds_exists.__doc__ or "", SHORT_BUDGET, guard_free=by_ftp),
        ToolSpec("n3ds_get", n3ds_get, Kind.CONSOLE, n3ds_get.__doc__ or "", transfer_budget(), guard_free=by_ftp),
        ToolSpec("n3ds_put", n3ds_put, Kind.CONSOLE, n3ds_put.__doc__ or "", transfer_budget()),
        ToolSpec("n3ds_rm", n3ds_rm, Kind.CONSOLE, n3ds_rm.__doc__ or "", transfer_budget()),  # one entry over FTP needs 8 s and a finding out of 10.5 s
        ToolSpec("n3ds_ls", n3ds_ls, Kind.CONSOLE, n3ds_ls.__doc__ or "", SHORT_BUDGET, guard_free=by_ftp),
    ]


def build_save_copy_tool(console: Console, files: SdFiles) -> ToolSpec:
    """The ``n3ds_save_copy`` spec (PLAN 5.6). Not part of ``build_file_tools``: the main loop registers it with its row.

    The deadline is a function of the manifest named by ``app``: ``ceil(save_copy_kib / cap)`` transfers of 30 s plus
    10 s per file. An unknown app gets the single-transfer budget (the call then ends REFUSED).
    """

    def budget(args: Mapping[str, Any]) -> ToolBudget:
        manifest = console.manifests.get(str(args.get("app", "")))
        if manifest is None:
            return transfer_budget()
        required, optional = manifest_paths(manifest)
        bound = int(manifest.save_copy_kib) * 1024
        wanted = deadline_s(bound, files.cap_bytes, len(required) + len(optional))
        if wanted > SAVE_COPY_MAX_DEADLINE_S:
            return transfer_budget()  # the body refuses (SAVE_TOO_LARGE) before anything is sent; the lease is not the problem
        return ToolBudget.of(wanted)

    async def n3ds_save_copy(session: GateSession, app: str) -> ToolResult:
        """Copy an app's save files (the manifest's three save lists, nothing else) from the SD card
        into the run folder with a SHA-1 each. The app must not be running. A missing file in the saves list, or in
        the other required list, is REFUSED before anything is read; files in the optional_saves list may be
        missing; the copy must be whole (length = the console's stat size) and within save_copy_kib.
        The process list is read again after the copy: an app that started meanwhile makes the copy FAILED
        (FILES_CHANGED), not a usable copy. Lengths are checked against the console's advisory stat size, so a stat that is
        wrong the same way as a cut-short read cannot be caught. A restore is a manual n3ds_put."""
        if (held := catch_guard(getattr(console, "gdb", None))) is not None:  # R1.7: a live catch holds the debugger
            return held
        manifest = console.manifests.get(app)
        if manifest is None:
            raise Refused(Reason.BAD_ARGUMENT, f"no manifest called {app!r}")
        check_fits_a_lease(manifest, files.cap_bytes)
        info = console.run.current()
        if info is None or not Path(info.folder).is_dir():
            raise Refused(Reason.BAD_ARGUMENT, "save copy needs an open run folder to copy into; start a run first")
        async def running() -> bool:
            try:
                names = {p.name.casefold()[:8] for p in await console.gdb.processes()}
            except (OSError, RuntimeError, NotImplementedError, TimeoutError) as exc:
                raise Refused(Reason.BAD_ARGUMENT, "save copy refused: cannot tell what is running") from exc
            return manifest.process_name.casefold()[:8] in names

        if await running():
            raise Refused(Reason.APP_RUNNING, f"APP_RUNNING: {app} is running; close it first")
        try:
            from threeds_mcp.server.budgets import bulk_lock  # noqa: PLC0415 - budgets imports the screens, which import this package
            with bulk_lock(current_console_id(), "n3ds_save_copy"):  # S6 (MULTI-CONSOLE 2.4): one bulk job at a time across all consoles
                result = await save_copy(files, manifest, Path(info.folder), cap_bytes=files.cap_bytes)
        except FilesFailed as exc:
            return failed(exc.reason, exc.text, cap_bytes=files.cap_bytes)
        if await running():  # started during the copy: the files may be a mix of two states
            shutil.rmtree(result.folder, ignore_errors=True)
            return failed(
                Reason.FILES_CHANGED,
                f"FILES_CHANGED: {app} started during the save copy; the copy was discarded",
            )
        rows = [
            {"path": f.path, "status": f.status, "sha1": f.sha1, "length": f.length, "tail": f.tail}
            for f in result.files
        ]
        console.run.record({"event": "save_copy", "app": app, "files": rows, "total_bytes": result.total_bytes})
        copied = sum(1 for f in result.files if f.status == "copied")
        return ok(
            f"save copy: {copied} of {len(rows)} files, {result.total_bytes} bytes, in {result.folder}",
            files=rows, total_bytes=result.total_bytes, folder=str(result.folder),
        )  # fmt: skip

    return ToolSpec("n3ds_save_copy", n3ds_save_copy, Kind.CONSOLE, n3ds_save_copy.__doc__ or "", budget, needs_gdb=True)
