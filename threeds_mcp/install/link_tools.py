"""The title tools on the Rosalina-MCP link (PLAN 7.2, 7.3): ``n3ds_title_list``, ``n3ds_title_install``, ``n3ds_title_delete``.

Link only, and only when HELLO_R reports the capability (bits 6, 7, 8): a fork without it is REFUSED, naming its build, with
nothing sent. The agent can never answer the guard prompt: ``guard.confirm`` goes to the human at the guard window (no guard,
or an answer that is not an explicit ``y``, is REFUSED). Every state-changing call is proven by reading the title list after it.
"""

from __future__ import annotations

import functools
import hashlib
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import anyio.to_thread

from threeds_mcp.config import current_console_id
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.gdb.catch import catch_guard
from threeds_mcp.install import kit_guard
from threeds_mcp.install.cia import CiaError, InstallFacts, inspect_install
from threeds_mcp.install.confirm import InstallConfirms
from threeds_mcp.install.job import InstallJob
from threeds_mcp.install.link_install import MODES, LinkTitles, TitleListing, decide_replace
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.armctl import after_disarm, release_link_armed_bits
from threeds_mcp.link.detect import CAP_APP_LAUNCH, CAP_DELETE, CAP_INSTALL, CAP_TITLE_LIST
from threeds_mcp.link.frames import TITLE_SCAN_MAX, TitleEntry
from threeds_mcp.screens.consent import guard_error
from threeds_mcp.server import lastwrite, switches
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.linkrun import FILE_MARGIN_S, LinkRunner, render
from threeds_mcp.server.results import Reason, ResultClass, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.standing.scope import install_problem
from threeds_mcp.unattended.installs import InstallPolicy, InstallRefused
from threeds_mcp.unattended.toolswitch import Refusal

CONFIRM_BOUND_S = 130.0  # the guard client's confirm reply bound (asyncguard.confirm)
LIST_BUDGET = ToolBudget.of(30.0)
UPLOAD_BYTES_PER_S = 200 * 1024  # a slow Wi-Fi floor for the budget, not a promise
INSTALL_MAX_BUDGET_S = 1800.0
REBOOT_FIRST = "If an install was cancelled in FBI or another installer since the last boot, reboot first."
ROUTE = "link"  # the install confirm's route (Phase 2 AMENDMENT-1): the link asks its own question
APP_OPEN_TEXT = "an app is open on the console: close it first, then ask again"
APP_UNREPORTED_TEXT = ("the console does not say whether an app is open: close any app first, look at the screens with n3ds_screenshot, "
                       "then ask again with apps_closed=true (in a recipe: apps_closed = true on the install step)")
APP_UNREAD = -1  # a build that does report the open app gave no reading: not the same as a build that never reports it
APP_UNREAD_TEXT = "the console could not read whether an app is open: close any app, wait a few seconds, then ask again"
ADOPT_STEP = "delete the old copy once at the console"
INCOMPLETE_NOTE = (f"the list can be incomplete: the console's AM scan stops at {TITLE_SCAN_MAX} SD titles, and this list "
                   "holds that many")


@dataclass(frozen=True)
class TitleManifest:
    """What the link install needs of an accepted manifest: its title id, its ``install_proof`` and the widening digest the
    install confirm is recorded against (Phase 2 PLAN 7.3)."""

    name: str
    title_id: int
    install_proof: str
    digest: str
    save_size: int  # the manifest's save_size (0 when the file leaves it out: schema.py defaults it to 0); must be 0 to install
    repo: str | None = None  # the manifest's repo line: the scan of an install with nobody at the window reads it


def _tid_text(title_id: int) -> str:
    return f"{title_id:016X}"


def entry_dict(entry: TitleEntry) -> dict[str, Any]:
    return {"title_id": _tid_text(entry.title_id), "version": entry.version, "size": entry.size, "product": entry.product,
            "owned": entry.owned}


def install_budget(args: Mapping[str, Any]) -> ToolBudget:
    """Two confirm bounds (the install confirm and a replace prompt may both be asked), the list reads, the upload at a floor rate, and the console's finish."""
    try:
        size = os.path.getsize(str(args.get("path", "")))
    except OSError:
        size = 0
    return ToolBudget.of(min(INSTALL_MAX_BUDGET_S, 2 * CONFIRM_BOUND_S + 90.0 + size / UPLOAD_BYTES_PER_S))


def delete_budget(_args: Mapping[str, Any]) -> ToolBudget:
    return ToolBudget.of(CONFIRM_BOUND_S + 90.0)


def app_problem(running_title: int | None, apps_closed: bool) -> str | None:
    """Why an install must not go on, from STATUS ``running_title`` (0: no app, None: this build never reports it, ``APP_UNREAD``: it
    does, but has no reading); None: go on. The running title's id is never put in the text (privacy). ``apps_closed`` speaks only
    for a build that never reports it."""
    if running_title == APP_UNREAD:
        return APP_UNREAD_TEXT
    if running_title:
        return APP_OPEN_TEXT
    if running_title is None and not apps_closed:
        return APP_UNREPORTED_TEXT
    return None


def _read_running(lk: link.Link) -> link.Settled:
    """A fresh STATUS; OK carries the running title in ``value`` (None: this build never reports it, ``APP_UNREAD``: no reading)."""
    def read(client: link.LinkClient) -> int | None:
        title = client.status_info().running_title
        reports = client.hello is not None and bool(client.hello.caps >> CAP_APP_LAUNCH & 1)
        return APP_UNREAD if title is None and reports else title

    return lk.read_only(frames.ROLE_CONTROL, read)


def parse_title_id(text: str) -> int | None:
    """16 hex digits (an optional 0x), or None."""
    raw = text.strip().lower().removeprefix("0x")
    if len(raw) != 16:
        return None
    try:
        return int(raw, 16)
    except ValueError:
        return None


def build_link_title_tools(runner: LinkRunner, console: Console, *, manifest_of: Callable[[str], TitleManifest | None] | None = None,
                           confirms: InstallConfirms | None = None, kit_title_id: int | None = None,
                           reviewed_hashes: Callable[[], frozenset[str]] | None = None,
                           policy: InstallPolicy | None = None, jobs: TreeJobs | None = None, records: Path | None = None,
                           latched: Callable[[], str | None] | None = None,
                           on_unknown: Callable[[str], bool | None] | None = None,
                           note_end: Callable[[str, str, str, str], None] | None = None) -> list[ToolSpec]:
    """``manifest_of(app)``: the accepted manifest's install facts (None: no such manifest). ``confirms``: the install confirm
    record (``state/installs.json``). Without ``manifest_of`` every install is REFUSED (Phase 2's rules cannot be applied).
    ``kit_title_id`` and ``reviewed_hashes`` are the kit install guard's seams (R5.1; default: ``kit_guard.KIT_TITLE_ID`` and
    ``kitapp/REVIEWED-HASHES.txt`` read at each install). ``policy`` decides installs and deletes while nobody is at the
    guard window (None: they are REFUSED then).

    ``jobs`` makes the chat's own direct install a background job (``install/job.py``); it then needs ``records`` (the gate's
    state folder, for the open-install record), ``latched`` (``Gate.latch_reason``) and ``on_unknown``
    (``Gate.latch_from_thread``). ``note_end(job_id, class, reason, call_id)`` writes the job's end into the run transcript
    (``Gate.note_job_end``). Without ``jobs`` every install waits for its end."""
    if jobs is not None and (records is None or latched is None or on_unknown is None):
        raise ValueError("an install job needs records, latched and on_unknown")

    async def read_listing(session: GateSession, tool: str, decision,  # noqa: ANN001
                           running: list[int | None] | None = None) -> tuple[TitleListing | None, ToolResult | None]:
        """The title list as one read-only link call: (listing, None), or (None, the rendered failure). With ``running`` the
        same call first reads STATUS and puts the running title in it."""
        box: list[TitleListing] = []

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            if running is not None:
                seen = _read_running(lk)
                if seen.kind is not link.ResultKind.OK:
                    return seen
                running.append(seen.value)  # type: ignore[arg-type]
            got = LinkTitles(lk).list(budget_s)
            if got.kind is link.ResultKind.OK:
                box.append(got.value)  # type: ignore[arg-type]
            return got

        out = await runner.run(session, tool, "title list", call, decision=decision, margin_s=FILE_MARGIN_S,
                               render_with=lambda s: ok("title list read") if s.kind is link.ResultKind.OK else render(s, "title list"))
        return (box[0], None) if box else (None, out)

    async def ask(session: GateSession, tool: str, question: str) -> ToolResult | None:
        """The human's answer at the guard. None: yes. Else the REFUSED result (no guard, a no, no answer)."""
        guard = getattr(session.console, "guard", None)
        if guard is None:
            return refused(Reason.NEEDS_CONFIRM, "this needs a human at the guard window, and there is no guard")
        try:
            answer = await guard.confirm(question, tool)
        except OSError:
            return refused(Reason.NEEDS_CONFIRM, "this needs a human at the guard window, and the guard did not answer")
        if answer.reason == "unattended":  # a keeper took over from the window between the mode's check and the question
            return refused(Reason.NEEDS_HUMAN, "nobody is at the guard window; nothing was sent")
        if answer.yes is not True and guard_error(answer.reason):  # no one answered: the guard failed, which is not a no
            return refused(Reason.NEEDS_CONFIRM, "this needs a human at the guard window, and the guard did not answer")
        if answer.yes is not True:
            return refused(Reason.ANSWERED_NO, f"the human did not say yes ({answer.reason or 'no answer'}); nothing was sent")
        return None

    def no_policy() -> ToolResult:
        return refused(Reason.POLICY_REFUSED, "nobody is at the guard window and this server has no install policy; nothing was sent")

    def policy_slot(facts: InstallFacts, listing: TitleListing, entry: TitleEntry | None, mode: str) -> ToolResult | None:
        """The slot's rule with nobody at the window: empty, or a copy the link installed. None: install."""
        tid = _tid_text(facts.title_id)
        if mode == "never" and entry is not None:
            verdict = decide_replace(mode, entry)
            return refused(Reason.TITLE_EXISTS, f"{tid}: {verdict.message}")
        if entry is not None and not entry.owned:  # replace own and any alike: a yes of the policy is not a person's yes
            return refused(Reason.NEEDS_ADOPT, f"{tid}: the link did not install the copy on the console; {ADOPT_STEP}; nothing was sent")
        if entry is None and listing.truncated:
            return refused(Reason.NEEDS_HUMAN, f"{tid}: {INCOMPLETE_NOTE}, so whether a copy is installed cannot be known; nothing was sent")
        problem = install_problem(tid, {"cia_title_id": tid, "slot": "absent" if entry is None else "owned", "save_size": facts.save_size,
                                        "nocrypto": facts.nocrypto, "seed": facts.needs_seed, "vet": "clean", "c10_hits": 0})
        if problem is not None:
            return refused(Reason.NEEDS_HUMAN, f"{tid}: the install rule says {problem}; nothing was sent")
        return None

    async def ask_install(session: GateSession, tool: str, app: str, manifest: TitleManifest, facts: InstallFacts,
                          entry: TitleEntry | None, over_foreign: bool) -> ToolResult | None:
        """The window's questions: over a copy the link did not install, then the first install of a manifest. None: go on."""
        if over_foreign:
            assert entry is not None
            question = (f"Install over {_tid_text(facts.title_id)} (product {entry.product}, installed {entry.size} bytes, new CIA "
                        f"{facts.size} bytes)? The link did not install the copy on the console.\n{REBOOT_FIRST}\n"
                        "Replace? The installed copy is deleted first. If the install then fails, no copy is left: the old one is gone "
                        "and the new one is not installed. y/N")
            denied = await ask(session, tool, question)
            if denied is not None:
                return denied
        if confirms is None or not confirms.has(ROUTE, manifest.digest, facts.title_id):  # Phase 2 PLAN 7.3: once per (digest, title id, route)
            question = (f"Install {app} ({_tid_text(facts.title_id)}) through the link? An installed title with this ID and its own save "
                        f"archive will be replaced.\n{REBOOT_FIRST}\nInstall? y/N")
            denied = await ask(session, tool, question)
            if denied is not None:
                return denied
            try:
                if confirms is not None:
                    confirms.record(ROUTE, manifest.digest, facts.title_id)
            except OSError:
                pass  # the yes stands for this call; the human is asked again next time
        return None

    async def n3ds_title_list(session: GateSession) -> ToolResult:
        """List the SD titles the console reports (title id, version, size, product code, and whether the link installed
        them: owned). Link only, read-only. The console's scan stops at 512 titles; a list that long may be incomplete."""
        decision = await runner.decide("n3ds_title_list", bit=CAP_TITLE_LIST, link_only=True)
        listing, failure = await read_listing(session, "n3ds_title_list", decision)
        if listing is None:
            return failure  # type: ignore[return-value]
        note = INCOMPLETE_NOTE if listing.truncated else ""
        return ok(f"{len(listing.entries)} SD titles" + (f"; {note}" if note else ""),
                  titles=[entry_dict(e) for e in listing.entries], incomplete=listing.truncated, route="link")

    async def n3ds_title_install(session: GateSession, path: str, app: str, replace: str = "own", apps_closed: bool = False) -> ToolResult:
        """Install a .cia from this computer on the console through the link (no FBI). Phase 2's rules apply first, before any
        byte is sent: app must have an accepted manifest whose title id is the CIA's, the CIA must carry no save archive
        (SaveDataSize 0), and the first install of a manifest asks the human at the guard window once (the agent cannot answer).
        replace is own (default: replace a copy this link installed; any other installed title is REFUSED), never (an installed
        title is REFUSED) or any (replace any SD title: a human at the guard window must say yes first). A replace deletes the
        installed copy first, and if the install then fails no copy is left. The CIA's content must not need a seed, and content 0 must be unencrypted (NoCrypto) so its save size can be read. A system
        title, a running title and a protected title are refused by the console. After an OK the title list is read again and
        must show the title with the TMD's version. No install goes while an app is open on the console: that is REFUSED before anyone
        is asked and again before the first byte. Only for a console that does not say whether an app is open, apps_closed=true
        says that none is: look at n3ds_screenshot first. It never overrides a console that reports an open app. If an install was cancelled in FBI or another installer since the last
        boot, reboot first. If AM refuses a cancel, the next install needs a reboot: call n3ds_reboot. With nobody at the guard
        window nothing is asked: the unattended policy must list the app, the title ID and every scan find, and the slot must be empty or ours.
        Called directly it returns a job id once everything is checked and the send runs in the background: follow it with
        n3ds_job_status, and count the title as there only when that says done (other console calls are refused as busy meanwhile).
        In a recipe, a group or n3ds_reset_to the call waits for the end."""
        if (held := catch_guard(getattr(console, "gdb", None))) is not None:  # R1.7: a live catch holds the debugger
            return held
        tool = "n3ds_title_install"
        if replace not in MODES:
            return refused(Reason.BAD_ARGUMENT, f"replace is one of {', '.join(MODES)}")
        manifest = manifest_of(app) if manifest_of is not None else None
        if manifest is None:
            return refused(Reason.BAD_ARGUMENT, f"no accepted manifest for {app!r}; the link install keeps Phase 2's rules and needs one")
        try:
            facts, data = await anyio.to_thread.run_sync(inspect_install, Path(path))
        except CiaError as exc:
            return refused(Reason[exc.reason], exc.text)
        except (OSError, ValueError) as exc:
            return refused(Reason.BAD_ARGUMENT, f"the CIA could not be read: {exc}")
        unreviewed = kit_guard.check_install(facts.title_id, facts.sha256, kit_title_id=kit_title_id,
                                             reviewed=reviewed_hashes() if reviewed_hashes is not None else None)
        if unreviewed is not None:  # R5.1: before the manifest, the guard window and any byte
            return refused(Reason.KIT_HASH_UNREVIEWED, unreviewed)
        if manifest.title_id != facts.title_id:
            return refused(Reason.TITLE_MISMATCH, f"the CIA's title ID {_tid_text(facts.title_id)} is not {app}'s {_tid_text(manifest.title_id)}")
        if manifest.save_size != 0:
            return refused(Reason.SAVE_IN_TITLE, f"the manifest of {app} says save_size {manifest.save_size}: a reinstall would delete a save archive; "
                           "the link installs only titles with save_size 0 (keep saves on the SD card)")
        if facts.content0_encrypted or not facts.nocrypto:
            return refused(Reason.CIA_ENCRYPTED, "content 0 is encrypted or its NCCH is not marked NoCrypto, so its SaveDataSize is unknown "
                           "and a save archive cannot be ruled out; 3DS-MCP never decrypts; nothing was sent")
        if facts.save_size is None:
            return refused(Reason.SAVE_IN_TITLE, "the CIA's SaveDataSize is unknown (no readable extended header), so a save archive "
                           "cannot be ruled out; nothing was sent")
        if facts.save_size != 0:
            return refused(Reason.SAVE_IN_TITLE, f"the CIA carries a save archive (SaveDataSize {facts.save_size}): a reinstall would delete it; "
                           "keep saves on the SD card")
        if facts.needs_seed:
            return refused(Reason.NEEDS_SEED, "the CIA's content needs a seed (NCCH flag 0x18F, bit 0x20); the console cannot install it")
        unattended = await session.is_unattended()
        if unattended:  # nobody can be asked: the policy decides, and refuses before any link call
            if policy is None:
                return no_policy()
            try:
                title = policy.check_listed(app, facts.title_id)
                await anyio.to_thread.run_sync(policy.check_scan, title, app, Path(path), data, manifest.repo)
            except InstallRefused as exc:
                return refused(exc.reason, exc.text)
        decision = await runner.decide(tool, bit=CAP_INSTALL, link_only=True)
        running: list[int | None] = []
        listing, failure = await read_listing(session, tool, decision, running)
        if listing is None:
            return failure  # type: ignore[return-value]
        problem_text = app_problem(running[0], apps_closed)  # before anyone is asked
        if problem_text is not None:
            return refused(Reason.APP_RUNNING, f"{problem_text}; nothing was sent")
        entry = listing.find(facts.title_id)
        if unattended:
            denied = policy_slot(facts, listing, entry, replace)
            if denied is not None:
                return denied
            replace_old = entry is not None
        else:
            verdict = decide_replace(replace, entry)
            if verdict.action == "refuse":
                reason = Reason.NOT_OWNED if verdict.code == "not_owned" else Reason.TITLE_EXISTS
                return refused(reason, f"{_tid_text(facts.title_id)}: {verdict.message}")
            replace_old = verdict.replace
            denied = await ask_install(session, tool, app, manifest, facts, entry, verdict.action == "ask")
            if denied is not None:
                return denied
        note = ""
        if manifest.install_proof == "build_id":
            note += "; the build id is read at the next launch"
        if replace_old and entry is not None and not entry.owned:  # the console keeps it unowned (cmd_title.c, INSTALL_END)
            note += ("; the link did not install the copy this replaced, so the new one does not count as the link's either: the next "
                     "update needs 'delete any' on the console's MCP page again")
        what = f"install {_tid_text(facts.title_id)}"
        changed: list[bool] = []
        blocked: list[bool] = []
        stopped: list[Refusal] = []  # a job's last look before the first byte said no

        def call(lk: link.Link, budget_s: float, before_first_byte: Callable[[], Refusal | None] | None = None) -> link.Settled:
            titles = LinkTitles(lk)
            end = lk.clock.now() + budget_s
            again = titles.list(budget_s)  # the decision stands only if the title is as it was when it was made
            if again.kind is not link.ResultKind.OK:
                return again
            now = again.value.find(facts.title_id)  # type: ignore[union-attr]
            if now != entry:
                changed.append(True)
                return link._refused("title_changed", "the title changed on the console since the decision; nothing was sent")
            problem, stopped_bits = release_link_armed_bits(lk, max(end - lk.clock.now(), 0.0), arm_carried=runner.arm_carried)  # PLAN 2.5: an install disarms what the link armed first
            if problem is not None:
                return after_disarm(problem, stopped_bits)
            seen = _read_running(lk)  # again, right before the first byte: an app may have been opened since
            if seen.kind is not link.ResultKind.OK:
                return after_disarm(seen, stopped_bits)
            late = app_problem(seen.value, apps_closed)  # type: ignore[arg-type]
            if late is not None:
                blocked.append(True)
                return after_disarm(link._refused("app_open", f"{late}; the install was not sent"), stopped_bits)
            if before_first_byte is not None and (no := before_first_byte()) is not None:
                stopped.append(no)
                return after_disarm(link._refused("job_stopped", no.text), stopped_bits)
            return after_disarm(titles.install(data, facts, replace_old=replace_old, before=now, budget_s=max(end - lk.clock.now(), 0.0)),
                                stopped_bits)  # a refusal after the DISARM (no budget left) is FAILED, naming what was stopped

        def done(settled: link.Settled) -> ToolResult:
            if changed:
                return refused(Reason.FILES_CHANGED, f"{what}: {settled.message}")
            if stopped:
                how = refused if settled.kind is link.ResultKind.REFUSED else failed
                return how(stopped[0].reason, f"{what}: {settled.message}")
            if blocked:  # FAILED instead of REFUSED when the link's input or debugger was stopped first
                how = refused if settled.kind is link.ResultKind.REFUSED else failed
                return how(Reason.APP_RUNNING, settled.message)
            if settled.kind is link.ResultKind.OK:
                shown = settled.value
                return ok(f"{what}: installed{note}", title=entry_dict(shown) if isinstance(shown, TitleEntry) else None,
                          proof=settled.proof, install_proof=manifest.install_proof, replaced=replace_old and entry is not None, route="link",
                          cia_sha1=hashlib.sha1(data).hexdigest())  # the recipe runner compares it with the pinned CIA (K7-3)
            if settled.kind is link.ResultKind.FAILED and settled.value in ("old_copy_removed", "old_copy_kept"):
                return failed(Reason.LINK_ERROR, f"{what}: {settled.message}", code=settled.code, proof=settled.proof,
                              old_copy=settled.value)
            return render(settled, what)

        async def send(sender, before_first_byte: Callable[[], Refusal | None] | None = None) -> ToolResult:  # noqa: ANN001
            """The install from the bulk lock on. The waiting call and the job both run this."""
            if unattended:  # written before anything is sent; a line that cannot be written stops the install
                try:
                    await anyio.to_thread.run_sync(policy.write_line, "install_own", facts.sha256, tool, current_console_id())  # type: ignore[union-attr]
                except InstallRefused as exc:
                    return refused(exc.reason, exc.text)
            old = None if entry is None else entry.version
            return await runner.run(sender, tool, what, functools.partial(call, before_first_byte=before_first_byte), decision=decision,
                                    render_with=done, effect=what,
                                    wrote=lambda: lastwrite.note_title(lastwrite.here(), lastwrite.INSTALL, facts.title_id, old, facts.version))

        from threeds_mcp.server.budgets import bulk_lock, release_bulk, take_bulk  # noqa: PLC0415 - budgets imports the screens, which import this package
        # SPEED S5: only the chat's own call of this tool. A step, a group and n3ds_reset_to (which runs this body in its own
        # call, under its own name) need the proven end and its cia_sha1.
        if jobs is not None and session.call.by_client and session.spec.name == tool:
            return start_job(send, what, path, session.call.call_id, take_bulk(current_console_id(), tool), release_bulk)
        with bulk_lock(current_console_id(), tool):  # S6 (MULTI-CONSOLE 2.4): one bulk job at a time across all consoles
            return await send(session)

    def start_job(send, what: str, path: str, call_id: str, bulk: object | None, release_bulk: Callable[[object | None], None]) -> ToolResult:  # noqa: ANN001
        """Hand the send to a background job that holds the bulk lock until it ends."""
        assert jobs is not None and records is not None and latched is not None and on_unknown is not None
        switch_state = switches.CURRENT.get()  # the owner's switches as this call was judged; the job asks them again

        def switched_off() -> Refusal | None:
            if switch_state is None:
                return None
            return switches.refuse_ended() or switches.require_in_call(switch_state, "install")

        def ended(result: ToolResult) -> None:
            try:
                if note_end is not None:
                    try:
                        note_end(job.job_id, result.cls.value, result.reason.value if result.reason else "", call_id)
                    except RecordError as exc:  # an end with no line is unrecorded evidence: latch, as for a call
                        on_unknown(f"transcript write failed: {exc}")
                if result.cls is ResultClass.REFUSED:  # nothing was sent: a yes the call took is still there
                    switches.give_back(switch_state)
            finally:
                release_bulk(bulk)

        from threeds_mcp.run import RecordError  # noqa: PLC0415 - deferred: the run package imports the gate's users

        try:
            job = InstallJob(current_console_id(), what, send, budget_s=install_budget({"path": path}).deadline_s, records=records,
                             latched=latched, on_unknown=on_unknown, switched_off=switched_off, on_end=ended)
            jobs.start(job)  # type: ignore[arg-type]  # the job fits TreeJobs
        except BaseException:  # the job thread never ran: the bulk lock is given back here
            release_bulk(bulk)
            raise
        return ok(f"{what}: job {job.job_id} started; follow it with n3ds_job_status. It is done only when that says done.",
                  job_id=job.job_id, route="link")

    async def n3ds_title_delete(session: GateSession, title_id: str, also_ticket: bool = False) -> ToolResult:
        """Delete an installed SD title through the link (title_id: 16 hex digits; also_ticket removes its ticket too). A title the
        link installed is deleted at once; any other title needs a human at the guard window to say yes (the agent cannot). The
        console refuses system, running and protected titles, and obeys its own delete setting. Proven by the title list. With
        nobody at the guard window only a title the link installed is deleted: nothing is asked, and any other is REFUSED."""
        tool = "n3ds_title_delete"
        tid = parse_title_id(title_id)
        if tid is None:
            return refused(Reason.BAD_ARGUMENT, "title_id is 16 hex digits")
        unattended = await session.is_unattended()
        if unattended and policy is None:
            return no_policy()
        decision = await runner.decide(tool, bit=CAP_DELETE, link_only=True)
        listing, failure = await read_listing(session, tool, decision)
        if listing is None:
            return failure  # type: ignore[return-value]
        entry = listing.find(tid)
        if entry is None and not listing.truncated:
            return refused(Reason.BAD_ARGUMENT, f"{_tid_text(tid)} is not in the console's title list; nothing was sent")
        if unattended:
            if entry is None:
                return refused(Reason.NEEDS_HUMAN, f"{_tid_text(tid)}: {INCOMPLETE_NOTE}, and this title is not in it; nothing was sent")
            if not entry.owned:
                return refused(Reason.NEEDS_ADOPT, f"{_tid_text(tid)}: the link did not install it; {ADOPT_STEP}; nothing was sent")
        elif entry is None or not entry.owned:
            product = "unknown" if entry is None else entry.product
            denied = await ask(session, tool, f"Delete {_tid_text(tid)} (product {product})? The link did not install it"
                               f"{' and its ticket goes too' if also_ticket else ''}. Delete? y/N")
            if denied is not None:
                return denied
        what = f"delete {_tid_text(tid)}"

        changed: list[bool] = []

        def call(lk: link.Link, budget_s: float) -> link.Settled:
            titles = LinkTitles(lk)
            end = lk.clock.now() + budget_s
            again = titles.list(budget_s)  # the decision (and the human's yes) was for this title as it was listed
            if again.kind is not link.ResultKind.OK:
                return again
            if again.value.find(tid) != entry:  # type: ignore[union-attr]
                changed.append(True)
                return link._refused("title_changed", "the title changed on the console since the decision; nothing was sent")
            return titles.delete(tid, also_ticket, max(end - lk.clock.now(), 0.0))

        def done(settled: link.Settled) -> ToolResult:
            if changed:
                return refused(Reason.FILES_CHANGED, f"{what}: {settled.message}")
            return render(settled, what)

        if unattended:
            try:
                digest = hashlib.sha256(_tid_text(tid).encode()).hexdigest()
                await anyio.to_thread.run_sync(policy.write_line, "delete_own", digest, tool, current_console_id())  # type: ignore[union-attr]
            except InstallRefused as exc:
                return refused(exc.reason, exc.text)
        old = None if entry is None else entry.version
        return await runner.run(session, tool, what, call, decision=decision, render_with=done, effect=what,
                                wrote=lambda: lastwrite.note_title(lastwrite.here(), lastwrite.DELETE, tid, old, None))

    return [
        ToolSpec("n3ds_title_list", n3ds_title_list, Kind.CONSOLE, n3ds_title_list.__doc__ or "", LIST_BUDGET),
        ToolSpec("n3ds_title_install", n3ds_title_install, Kind.CONSOLE, n3ds_title_install.__doc__ or "", install_budget,
                 reasons=frozenset({Reason.KIT_HASH_UNREVIEWED, Reason.POLICY_REFUSED, Reason.NEEDS_HUMAN, Reason.NEEDS_ADOPT,
                                    Reason.C10_UNTRACKED, Reason.C10_SCAN_HIT, Reason.C10_SECURE_VALUE})),
        ToolSpec("n3ds_title_delete", n3ds_title_delete, Kind.CONSOLE, n3ds_title_delete.__doc__ or "", delete_budget,
                 reasons=frozenset({Reason.POLICY_REFUSED, Reason.NEEDS_HUMAN, Reason.NEEDS_ADOPT})),
    ]


__all__ = ["build_link_title_tools", "install_budget", "parse_title_id"]
