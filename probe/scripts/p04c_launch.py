"""P0.4c launch rows of the launch-fix sittings (APP_LAUNCH / APP_CLOSE over the link; LAUNCH-FIX-PLAN.md section 8, LF7-PLAN.md section 6).

One row per run: ``--row R0`` .. ``--row R10``, the R3 rows (R3b; R3a, R3c and R3route are withdrawn and send nothing), the tone rows T0 to T4, ``DBGFAIL`` and ``CREF`` (the module's refusal of APP_CLOSE; needs ``--close-refuse-build <n>``).  Each
writes its own ``p04c_<row>.json`` in the run folder (``--try N`` writes ``p04c_<row>_try<N>.json``; a second run never overwrites a
file) with ``pass`` (True, False or None when only a person can say) and the exact pass line.  Rows that can upset the console (the
flag tries of R4) come late: run the R3 rows and R2 first, then R4 (stop at the first flag that shows the app), R5, R6, R8, R9, then R10
only if R4 failed.  Rows after R4 need ``--ns-flags`` (the winning value).  T0, T1 and DBGFAIL need no link.  The test app only:
another title id needs ``--allow-other-title``.
Usage: ``python -m probe.scripts.p04c_launch --row R2 --host IP --sym g_frame=0x...`` (or ``sh probe/scripts/slf2.sh R2``).  The link
key comes from the server's config folder; this script never prints it.
"""
from __future__ import annotations

import argparse
import re
import sys
import threading
from collections.abc import Callable
from dataclasses import asdict, is_dataclass

from probe import runenv
from probe.scripts import _common as c
from threeds_mcp.config import ONE_CONSOLE_ID, console_state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server import latchfiles
from threeds_mcp.server.consolehold import HELD_TEXT, latched_text
from threeds_mcp.server.machinelock import MachineLock

TEST_APP_TITLE_ID = "000400000F3DE700"   # unique id 0xF3DE7 of docs/phase0/PLAN.md section 3.2
FAKE_TITLE_ID = "000400000F3DE7E0"      # made up (tools/r14_fake_ids.txt): R6 launches a title that is not installed
TONE_ROWS = {   # row: (debugger on, link on, over what, closing words of the prompt)
    "T0": (False, False, "the test app", ""),
    "T1": (True, False, "the test app", ""),
    "T2": (False, True, "the test app", ""),
    "T3": (True, True, "the test app", " Leave HOME in front for R3c."),
    "T4": (True, True, "another homebrew app (not the test app)", ""),
}
OFFLINE_ROWS = ("T0", "T1", "DBGFAIL")   # no link: the row only asks and records
ROWS = ("R0", "R1", "R2", "R2b", "R3a", "R3b", "R3c", "R3route", *(f"R{n}" for n in range(4, 11)), *TONE_ROWS, "DBGFAIL", "CREF")
# Luma shows every pid in GDB numbering, the kernel pid + 1 (L/sysmodules/rosalina/include/gdb/thread.h:12-20,
# GDB_ConvertFromRealPid), on a multiprocess session: the probe asks with ``qSupported:multiprocess+``.  APP_LAUNCH's reply pid is the
# kernel pid.  The probe keeps its own copy of the constant; it does not import the host's.
GDB_PID_OFFSET = 1
POLL_STEP_S = 0.25                       # R2: after ``c``, interrupt / read / continue every 250 ms ...
POLL_MAX_S = 5.0                         # ... for up to 5 s
CLOSE_POLL_S = 6.0                       # the hand close: STATUS must stop naming the app within this long of the person's Enter (its byte can be 5 s old, so 6 s)
CLOSE_POLL_STEP_S = 0.5
HOLD_S = 20.0                            # T rows: HOME over the app this long
BASE_PLUS_3 = 3                          # the debugger's next-application port is the base port plus 3
FLAG_TRIES = (0x4, 0x7, 0x0)             # R4: the NS launch flags, in order
HOME_WAIT_S = 3.0
PC_ENTRY = 0x00100000
R15_HEX = slice(15 * 8, 16 * 8)          # the pc in a ``g`` reply: sixteen 4-byte little-endian registers, hex
RUNNING_POLL_S = 6.0                     # R1: STATUS can be up to 5 s old (review minor 11): poll for 6 s after the hand launch
RUNNING_STEP_S = 0.5
RELEASE_WAIT_S = 20.0                    # R2b: the module frees a catch no client took after about 15 s; by this long (margin for a slow first frame) the app moves
DIAG_AT_S = 30.0                         # R2b: still on the splash screen this long after the OK: run the diagnostic
WITHDRAWN_TEXT = ("withdrawn 2026-12-21: a close sent behind HOME's back leaves HOME's card stale "
                  "(docs/rosalina-mcp/reviews/R3C-DIAGNOSIS.md)")
STOP_RULE = ("STOP RULE (F6): if the console gives no reply within wait_ms + 10 s, or the screen stops moving, do not wait: "
             "hold the POWER button until it is off, then tell Claude.")
_STOP_THREAD = re.compile(r"thread:(?:p([0-9a-fA-F]+)\.[0-9a-fA-F]+|([0-9a-fA-F]+))")


def settled_dict(result: link.Settled) -> dict:
    """What a row records of a Link result: kind, code, proof, the console's detail and the reply fields (never a title id)."""
    value = asdict(result.value) if is_dataclass(result.value) else None
    return {"kind": result.kind.value, "code": result.code, "proof": result.proof, "detail": result.detail, "message": result.message, "value": value}


def pc_of(reply: bytes) -> int | None:
    """The pc out of a ``g`` reply (little-endian hex); None when the reply is not 16 registers."""
    text = reply.decode(errors="replace")
    if len(text) < 16 * 8 or text.startswith("E"):
        return None
    return int.from_bytes(bytes.fromhex(text[R15_HEX]), "little")


def stop_pid(reply: str) -> int | None:
    """The pid in a stop reply's ``thread:`` field (``thread:<hex>`` or ``thread:p<pid>.<tid>``); None when there is none.
    The field is parsed and compared as a number: a substring of the whole reply could match another field."""
    found = _STOP_THREAD.search(reply)
    if found is None:
        return None
    return int(found.group(1) or found.group(2), 16)


def latch_unknown(row: str, result: link.Settled) -> str:
    """An UNKNOWN launch or close locks the server like any other (SITFIX M3): write the console's pending latch. Returns the words that end
    the stop text; a write that fails says so (the lock must then be set by hand), it is never swallowed."""
    try:
        latchfiles.write_pending(f"probe {row}: {result.code}", console_state_dir(ONE_CONSOLE_ID), console_id=ONE_CONSOLE_ID)
    except OSError as exc:
        return f"the lock could NOT be written ({exc.__class__.__name__}): latch the server by hand, look at the console, then c in the guard window"
    return "the server is locked: look at the console, then c in the guard window"


def start_refusal() -> str | None:
    """The sentence that stops a row before anything is sent: a latch is set, or another process holds the console. Only reads; the row
    never takes the machine lock itself (two rows let the server read a file while their last question is open)."""
    reason = latchfiles.read_latch(console_state_dir(ONE_CONSOLE_ID))
    if reason is not None:
        return latched_text(reason)
    holder = MachineLock(console_state_dir(ONE_CONSOLE_ID)).holder()
    return HELD_TEXT if holder is not None and not holder.is_self else None


class Row:
    """One row's tools: the link, the title, the debugger port and the result."""

    def __init__(self, probe: c.Probe, lk: link.Link, title: int, flags: int) -> None:
        self.probe, self.lk, self.title, self.flags = probe, lk, title, flags

    @property
    def say(self) -> Callable[[str], None]:
        return self.probe.deps.say

    def launch(self, name: str, *, mode: int, catch: bool, wait_ms: int, ns_flags: int = 0, title: int | None = None) -> link.Settled:
        result = self.lk.app_launch(self.title if title is None else title, mode=mode, catch=catch, wait_ms=wait_ms, ns_flags=ns_flags)
        self.probe.note(name, settled_dict(result))
        if result.latches:
            locked = latch_unknown(self.probe.args.row, result)
            raise c.StopProbe(f"{name}: UNKNOWN {result.code}; the console's state is not proven: stop and read the journal; {locked}")
        return result

    def running(self) -> bool | None:
        """True when STATUS names the title as running, False when not, None when STATUS cannot say."""
        status = self.lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
        if status.kind is not link.ResultKind.OK or status.value.running_title is None:
            return None
        return status.value.running_title == self.title

    def wait_running(self) -> bool | None:
        """R1: poll STATUS for up to RUNNING_POLL_S until it names the title (its byte can be 5 s old). The last answer."""
        answer: bool | None = None
        for _ in range(int(RUNNING_POLL_S / RUNNING_STEP_S) + 1):
            answer = self.running()
            if answer is True:
                return True
            self.probe.deps.clock.sleep(RUNNING_STEP_S)
        return answer

    def close_by_hand(self, name: str) -> bool:
        """LF-CLOSE: the only close a row makes. The probe sends no APP_CLOSE (it leaves HOME's card stale, R3C-DIAGNOSIS): the person closes
        the app from HOME, STATUS is polled for up to CLOSE_POLL_S until it no longer names the title, and the person says whether the
        app's card is gone. Both are noted under ``name``; True only when both hold."""
        self.probe.attended("Close the test app from HOME: press HOME, tap Close, confirm; press Enter when HOME is back.")
        gone = False
        for _ in range(int(CLOSE_POLL_S / CLOSE_POLL_STEP_S) + 1):
            if self.running() is False:
                gone = True
                break
            self.probe.deps.clock.sleep(CLOSE_POLL_STEP_S)
        card_gone = self.probe.yes("Is the app's card gone from HOME?")
        self.probe.note(name, {"status_gone": gone, "card_gone": card_gone})
        return bool(gone and card_gone)

    def home_shows(self) -> bool:
        return self.probe.yes("Is the HOME menu on screen (SHOT or by eye)?")

    def caught_session(self):
        """BASE+3: ``qSupported`` with no ``!``, then ``?``; the stop's thread id is the pid."""
        client = self.probe.rsp(self.probe.args.gdb_port + BASE_PLUS_3)
        client.q_supported()
        client.start_no_ack()
        self.probe.note("bang_reply", client.transact("!").decode(errors="replace"))   # pass line: empty
        return client

    def g_frame(self, client) -> int | None:
        try:
            return c.AppMemory(client, self.probe.symbols()).g_frame()
        except Exception as error:  # noqa: BLE001 - recorded, never fatal: a person can still say it moves
            self.probe.note("g_frame_error", repr(error))
            return None

    def g_frame_moves(self, client) -> bool | None:
        first = self.g_frame(client)
        if first is None:
            return self.probe.yes("g_frame unreadable: does the app visibly move?")
        self.probe.deps.clock.sleep(1.0)
        return self.g_frame(client) != first


def thread_count(client) -> int | None:
    """The number of threads ``qfThreadInfo`` / ``qsThreadInfo`` list; None when the stub does not answer."""
    try:
        reply = client.transact("qfThreadInfo").decode(errors="replace")
    except Exception:  # noqa: BLE001 - a count that cannot be read is recorded as None
        return None
    count = 0
    for _ in range(16):
        if not reply.startswith("m"):
            break
        count += len(reply[1:].split(","))
        try:
            reply = client.transact("qsThreadInfo").decode(errors="replace")
        except Exception:  # noqa: BLE001
            break
    return count


def is_stop_reply(reply: str) -> bool:
    return reply[:1] in ("T", "S")


def diagnose_untaken(r: Row, pid: int) -> dict:
    """R2b, still on the splash at 30 s (LF7-PLAN 1.3): was the catch released?  BASE+3 first (a stop reply there means the release never
    ran), else BASE with ``vAttach`` (vAttach succeeds only when no debug object holds the process, so a stop means the object is gone;
    ``E..`` means it still holds the process and the handle close did not detach).  Ends with ``D`` on whichever socket answered.  Never ``k`` or ``vKill``."""
    probe, gdb_pid = r.probe, pid + GDB_PID_OFFSET
    out: dict = {}

    def open_port(port: int):
        client = None
        try:
            client = probe.rsp(port)
            client.q_supported()
            client.start_no_ack()
            return client
        except Exception as error:  # noqa: BLE001 - a refused or closed port is an answer
            if client is not None:
                probe.release(client)
            out[f"port_{port}"] = f"refused or closed: {error!r}"
            return None

    client = open_port(probe.args.gdb_port + BASE_PLUS_3)
    if client is not None:
        try:
            reply = client.transact("?").decode(errors="replace")
        except Exception as error:  # noqa: BLE001
            reply = ""
            out["base3_question"] = f"closed: {error!r}"
        out["base3_reply"] = reply
        if is_stop_reply(reply):
            out["release_ran"] = False
            out["base3_detach"] = _detach(client, gdb_pid)
            probe.release(client)
            return out
        probe.release(client)
    client = open_port(probe.args.gdb_port)
    if client is not None:
        try:
            reply = client.transact(f"vAttach;{gdb_pid:x}").decode(errors="replace")
            out["vattach_reply"] = reply
            if is_stop_reply(reply):
                out["debug_object_gone"] = True
            elif reply.startswith("E"):
                out["debug_object_gone"] = False
            out["base_detach"] = _detach(client, gdb_pid)
        except Exception as error:  # noqa: BLE001
            out["vattach_error"] = repr(error)
        probe.release(client)
    return out


def _detach(client, gdb_pid: int) -> str:
    try:
        return client.transact(f"D;{gdb_pid:x}").decode(errors="replace")
    except Exception as error:  # noqa: BLE001 - the socket may close with the reply
        return f"none: {error!r}"


def _release_running(r: Row, client, gdb_pid: int) -> None:
    """Let a caught app that was continued go: stop it, ``D;<pid>`` (a socket closed without it leaves the app held by the debugger), then
    close (review minor 11: an open BASE+3 client would give the next try BUSY 0x4402)."""
    try:
        client.interrupt()
        client.recv_stop_reply()
    except Exception as error:  # noqa: BLE001 - recorded; the D is tried all the same
        r.probe.note("stop_error", repr(error))
    r.probe.note("detach_reply", _detach(client, gdb_pid))
    client.close()


def finish(probe: c.Probe, passed: bool | None, line: str) -> None:
    probe.note("pass", passed)
    probe.note("pass_line", line)


def row_r0(r: Row) -> None:
    """STATUS with HOME idle: the running title reads 0."""
    r.probe.attended("Go to HOME with no application open.")
    status = r.lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
    title = status.value.running_title if status.kind is link.ResultKind.OK else None
    r.probe.note("status_read", f"{status.kind.value} {status.code}")
    r.probe.note("running_title_is_zero", None if title is None else title == 0)
    finish(r.probe, None if title is None else title == 0, "running title reads 0")


def row_r1(r: Row) -> None:
    """Mode 1 with catch, nobody launches: NO_CATCH 1; then a launch by hand is NOT caught."""
    result = r.launch("wait_nobody", mode=1, catch=True, wait_ms=3000)
    ok = result.code == "no_catch" and result.detail == 1
    r.probe.attended("Now open the test app by hand from HOME. It must start normally (not stopped).")
    shows = r.wait_running()
    r.probe.note("status_names_app", shows)
    moves = r.probe.yes("Does the app show and move (not frozen)?")
    r.probe.attended("Close the app with HOME.")
    finish(r.probe, bool(ok and shows and moves), "frame = NO_CATCH 1; the hand launch is not caught: app shows, g_frame moves, STATUS names it")


def row_r2(r: Row) -> None:
    """Mode 1, catch, wait 20000: Guy opens the app; BASE+3 holds it at its first instruction; g_frame is polled for up to 5 s after ``c``."""
    r.probe.attended("After Enter you have 20 s: open the test app from HOME. After the row ends, leave the app in front.")
    result = r.launch("launch", mode=1, catch=True, wait_ms=20000)
    if result.kind is not link.ResultKind.OK or not result.value.caught:
        finish(r.probe, False, "OK caught = 1")
        return
    gdb_pid = result.value.pid + GDB_PID_OFFSET
    client = r.caught_session()
    stop = client.transact("?").decode(errors="replace")
    r.probe.note("stop_reply", stop)
    r.probe.note("stop_pid_parsed", stop_pid(stop) is not None)
    r.probe.note("pid_matches_reply", stop_pid(stop) == gdb_pid)
    client.transact("Hg0")
    pc = pc_of(client.transact("g"))
    r.probe.note("pc", None if pc is None else hex(pc))
    first = r.g_frame(client)
    r.probe.note("g_frame_at_stop", first)
    try:
        r.probe.note("osdata_via_base3", [name for _pid, name in client.processes()])
    except Exception as error:  # noqa: BLE001 - the question is whether it is served at all
        r.probe.note("osdata_via_base3", f"not served: {error!r}")
    client.cont()
    after: int | None = None
    first_move_ms: int | None = None
    last_pc: int | None = None
    threads: int | None = None
    for step in range(1, int(POLL_MAX_S / POLL_STEP_S) + 1):
        r.probe.deps.clock.sleep(POLL_STEP_S)
        client.interrupt()
        client.recv_stop_reply()
        after = r.g_frame(client)
        last_pc = pc_of(client.transact("g"))
        threads = thread_count(client)
        client.cont()
        if after is not None and after > 0:
            first_move_ms = round(step * POLL_STEP_S * 1000)
            break
    r.probe.note("g_frame_after_c", after)
    r.probe.note("g_frame_first_move_ms", first_move_ms)
    r.probe.note("last_pc", None if last_pc is None else hex(last_pc))
    r.probe.note("thread_count", threads)
    detach = client.transact(f"D;{gdb_pid:x}").decode(errors="replace")   # a non-extended D answers OK, then the socket closes
    r.probe.note("detach_reply", detach)
    moved = first == 0 and first_move_ms is not None
    ok = r.probe.results["bang_reply"] == "" and r.probe.results["pid_matches_reply"] and moved and detach == "OK"
    finish(r.probe, bool(ok) if pc == PC_ENTRY else None,
           "OK caught = 1, BASE+3 ? pid = reply pid + 1; ! empty; pc 0x00100000 (else break at the ELF entry); g_frame 0 then moves within 5 s; "
           "D;pid+1 -> OK and the socket closes; the app is left in front")


def row_r2b(r: Row) -> None:
    """Mode 1, catch, wait 20000, Guy opens the app, then NOBODY connects to BASE+3: the module frees the catch by itself (F2).
    Still on the splash at 30 s: the diagnostic of LF7-PLAN 1.3."""
    r.probe.attended("After Enter you have 20 s: open the test app from HOME. Then touch nothing for about 30 s more; the probe connects to nothing "
                     "(unless the app is still frozen after 30 s).")
    result = r.launch("launch", mode=1, catch=True, wait_ms=20000)
    if result.kind is not link.ResultKind.OK or not result.value.caught:
        finish(r.probe, False, "OK caught = 1")
        return
    r.probe.deps.clock.sleep(RELEASE_WAIT_S)
    named = r.wait_running()
    r.probe.note("status_names_app", named)
    moves = r.probe.yes("No debugger client ever connected: does the app show and move (not frozen at its first instruction)?")
    if not moves:
        r.probe.deps.clock.sleep(max(DIAG_AT_S - RELEASE_WAIT_S, 0.0))
        moves = r.probe.yes("About 30 s after the launch reply: does the app show and move (not frozen)?")   # m2: ask again before failing
    r.probe.note("moves_by_deadline", moves)
    if not moves:
        if r.probe.yes("Is the app STILL on the splash screen (not moving)?"):
            r.probe.note("diagnostic", diagnose_untaken(r, result.value.pid))
            after = r.probe.yes("After the diagnostic: does the app move now?")
            r.probe.note("moves_after_diagnostic", after)
            if not after:
                recover_close(r, "recovery_close")
                finish(r.probe, False, "still frozen after the diagnostic: F6 (hold POWER until off)")
                return
        recover_close(r, "recovery_close")
        finish(r.probe, False, "the app did not move by about 20 s (the diagnostic ran if it was still on the splash at 30 s)")
        return
    # A1: the module refuses any APP_LAUNCH while an application runs (RUNNING_TITLE), so close the test app first (HOME route),
    # then prove the next mode 1 wait is not BUSY with nothing running.
    closed_ok = r.close_by_hand("close")
    home = r.home_shows()
    if not closed_ok:
        r.probe.note("app_left_open", "the hand close was not confirmed: close the test app from HOME before the next row")
    again = r.launch("then_wait", mode=1, catch=True, wait_ms=1000) if closed_ok else None
    not_busy = bool(again is not None and again.code == "no_catch" and again.detail == 1)
    r.probe.note("next_launch_not_busy", not_busy)
    finish(r.probe, bool(named and moves and not_busy and closed_ok and home),
           "OK caught = 1; with no client the catch is freed after about 15 s (STATUS names the app, it moves by ~20 s); closed by hand from HOME "
           "(STATUS no longer names it within 5 s, the card gone), HOME on screen; with nothing running the next mode 1 is not BUSY")


def recover_close(r: Row, name: str) -> None:
    """End a failed row with the app closed when it can be: the hand close, result recorded, never fatal."""
    if not r.close_by_hand(name):
        r.probe.note("app_left_open", "the recovery close was not confirmed: close the test app from HOME (or hold POWER if it is frozen)")


def _withdrawn(r: Row) -> None:
    """A row that sent APP_CLOSE: withdrawn 2026-12-21. It sends nothing and records why, with no verdict (like R7)."""
    r.probe.note("withdrawn", WITHDRAWN_TEXT)
    finish(r.probe, None, WITHDRAWN_TEXT)


def row_r3a(r: Row) -> None:
    """Withdrawn: APP_CLOSE with the app in front."""
    _withdrawn(r)


def row_r3b(r: Row) -> None:
    """Sitting row C2: HOME's own Close with the debugger on, then the reopen. The close goes through ``close_by_hand`` (STATUS polled for 6 s, the card asked about);
    then the app is opened again from HOME: it must start fresh and move, and ``boot.txt`` must gain exactly one start block."""
    r.probe.attended("HOME must be in front over the suspended test app, the debugger on. " + STOP_RULE)
    before = r.running()
    r.probe.note("running_before", before)
    card_before = r.probe.yes("Is the test app's card there in HOME now?")
    closed = r.close_by_hand("close")
    intact = r.probe.yes("Is HOME on screen with its theme intact and no error screen?")
    r.probe.attended("Now open the test app again from HOME (its card should be gone, so open it from the menu).")
    fresh = r.probe.yes("Does the app start fresh (its counter from 0) and move?")
    one_block = r.probe.yes("Does the test app's boot.txt now hold exactly ONE new start block (read it on the SD card)?")
    r.probe.note("card_before", card_before)
    finish(r.probe, bool(before is True and card_before and closed and intact and fresh and one_block),
           "STATUS named the app before and stopped naming it within 6 s; the card went; HOME intact; the reopen starts fresh and moves; one new boot.txt block")


def row_r3c(r: Row) -> None:
    """Withdrawn: APP_CLOSE with HOME in front over the suspended app (the R3c diagnosis row)."""
    _withdrawn(r)


def row_r3route(r: Row) -> None:
    """Withdrawn: the runner's old route (APP_CLOSE, one HOME press, APP_CLOSE)."""
    _withdrawn(r)


def row_r4(r: Row) -> None:
    """Mode 0, catch: the NS flags 0x4, then 0x7, then 0x0 (stop at the first that shows the app in the foreground)."""
    r.probe.attended("R4 launches the test app by flag value. " + STOP_RULE)
    tries = []
    for flags in FLAG_TRIES:
        result = r.launch(f"try_{flags:#x}", mode=0, catch=True, wait_ms=10000, ns_flags=flags)
        if result.kind is not link.ResultKind.OK:
            tries.append({"flags": flags, "kind": result.kind.value, "code": result.code})
            continue
        if r.running() is not True:
            raise c.StopProbe("a reply that shows a non-app launch stops the sweep: reboot the console")
        client = r.caught_session()
        try:
            client.cont()   # M2: the app runs on first; an uncollected catch goes after ~15 s, so a slow answer must not come before this
            moves = r.g_frame_moves(client)
            r.probe.note("pm_flags_read_back", result.value.pm_flags)
        finally:
            _release_running(r, client, result.value.pid + GDB_PID_OFFSET)
        foreground = r.probe.yes(f"NS flags {flags:#x}: is the app in the FOREGROUND (SHOT or by eye)?")
        closed = r.close_by_hand("close")   # LF-CLOSE-FIX2 K: asked for only after the debugger client has let go (HOME's Close with a client on the port is a different case)
        if not closed:
            r.probe.note("tries", tries)
            r.probe.note("app_left_open", "close it from HOME")
            raise c.StopProbe("app left open: close it from HOME, then rerun R4")
        tries.append({"flags": flags, "caught": result.value.caught, "foreground": foreground, "moves": moves})
        if foreground and result.value.caught and moves:
            r.probe.note("winning_flags", flags)
            (r.probe.run_dir / "ns_flags.txt").write_text(f"{flags:#x}\n")   # slf2.sh reads it for R5, R6, R8, R9
            r.probe.note("tries", tries)
            finish(r.probe, True, "app in the foreground, caught = 1, c -> g_frame moves; PM flags recorded; closed by hand from HOME")
            return
    r.probe.note("tries", tries)
    r.probe.note("next", "no value shows the app: interrupt, read pc/lr against APT_ReceiveParameter / GSPGPU_AcquireRight, then route B (R10)")
    finish(r.probe, False, "for one value: app in the foreground")


def row_r5(r: Row) -> None:
    """Mode 0, no catch, the winning flags; then the hand close (no APP_CLOSE is sent)."""
    result = r.launch("launch", mode=0, catch=False, wait_ms=10000, ns_flags=r.flags)
    r.probe.deps.clock.sleep(2.0)
    shows = r.running()
    moves = r.probe.yes("Does the app show and move?")
    closed = r.close_by_hand("close")
    finish(r.probe, bool(result.kind is link.ResultKind.OK and shows and moves and closed),
           "app shows, g_frame moves (STATUS), closed by hand from HOME (STATUS no longer names it within 5 s, the card gone)")


def row_r6(r: Row) -> None:
    """A title that is not installed, then the next mode 1 is not BUSY.  Starts from a closed app (R5 closed it; checked here)."""
    if r.running() is True:
        raise c.StopProbe("R6 must start from a closed app: close the test app from HOME, then rerun R6")
    first = r.launch("fake_title", mode=0, catch=True, wait_ms=5000, ns_flags=r.flags, title=int(FAKE_TITLE_ID, 16))
    second = r.launch("then_wait", mode=1, catch=True, wait_ms=1000)
    finish(r.probe, bool(first.code in ("ns", "no_catch") and second.code == "no_catch" and second.detail == 1),
           "NS (or NO_CATCH 1); the next APP_LAUNCH mode 1 is not BUSY 0x4401 and times out NO_CATCH 1")


def row_r7(r: Row) -> None:
    r.probe.note("ledger", "not made on hardware (no safe way); proven by test_app.c and test_launch_link.py")
    finish(r.probe, None, "stale same-title process: not made on hardware")


def row_r8(r: Row) -> None:
    """Catch, ``c``, a break in the main loop (the app stops and stays listed); no close is sent: ``D``, the app moves, then the hand close."""
    result = r.launch("launch", mode=0, catch=True, wait_ms=10000, ns_flags=r.flags)
    if result.kind is not link.ResultKind.OK or not result.value.caught:
        finish(r.probe, False, "launch for the row")
        return
    gdb_pid = result.value.pid + GDB_PID_OFFSET
    client = r.caught_session()
    client.cont()
    r.probe.deps.clock.sleep(1.0)
    client.interrupt()
    r.probe.note("stop_before_detach", client.recv_stop_reply().decode(errors="replace"))
    listed = r.running()
    r.probe.note("listed_while_stopped", listed)
    try:
        still = client.transact("?").decode(errors="replace")
    except Exception as error:  # noqa: BLE001 - recorded
        still = f"none: {error!r}"
    r.probe.note("stop_still", still)
    detach = _detach(client, gdb_pid)
    r.probe.note("detach_reply", detach)
    moves = r.probe.yes("After the detach: does the app show and move?")
    closed = r.close_by_hand("hand_close")
    home = r.home_shows()
    ok = listed is True and is_stop_reply(still) and detach == "OK" and moves
    finish(r.probe, bool(ok and closed and home),
           "the app is listed and stopped; D;pid+1 -> OK and the app moves; closed by hand from HOME (STATUS no longer names it, the card gone), HOME on screen")


def row_r9(r: Row) -> None:
    """A second launch + close, then a power-off."""
    for n in (1, 2):
        result = r.launch(f"launch_{n}", mode=0, catch=False, wait_ms=10000, ns_flags=r.flags)
        r.probe.deps.clock.sleep(2.0)
        closed = r.close_by_hand(f"close_{n}")
        if result.kind is not link.ResultKind.OK or not closed:
            finish(r.probe, False, "no BUSY, no leftover context")
            return
    clean = r.probe.yes("Now power the console off (hold the power button, Power Off): was it clean (no error screen)?")
    finish(r.probe, clean, "no BUSY, no leftover context; power-off clean (no error screen)")


def row_r10(r: Row) -> None:
    """Only if R4 failed: mode 1 catch + IR A on the test app in HOME."""
    r.probe.attended("Put the test app's icon under the HOME cursor. The probe presses A through IR after 2 s.")
    outcome: dict = {}

    def press() -> None:
        r.probe.deps.clock.sleep(2.0)
        reply = r.probe.deps.guard.play([{"buttons": ["A"], "ms": 100}, {"buttons": [], "ms": 100}])
        outcome["ir_ok"] = reply.ok

    pressing = threading.Thread(target=press)
    pressing.start()
    result = r.launch("launch", mode=1, catch=True, wait_ms=20000)
    pressing.join()
    r.probe.note("ir", outcome)
    finish(r.probe, bool(result.kind is link.ResultKind.OK and result.value.caught), "as R2, with no hands on the console")


def tone_row(name: str):
    debugger, linked, over, tail = TONE_ROWS[name]

    def row(r: Row) -> None:
        r.probe.note("state", {"debugger": debugger, "link": linked, "over": over})
        r.probe.attended(f"{name}: set the console to debugger {'ON' if debugger else 'OFF'}, link {'ON' if linked else 'OFF'}. Open {over}, press HOME so "
                         f"HOME is over it, and leave it there for {HOLD_S:.0f} s; listen for a high tone with the HOME music.{tail}")
        if r.lk is not None:
            r.probe.note("status_read_before", r.running() is not None)
        r.probe.deps.clock.sleep(HOLD_S)
        tone = r.probe.yes("Did you hear the high tone with the HOME music?")
        r.probe.note("tone", tone)
        finish(r.probe, None, f"Guy's tone y/n recorded for {name}")

    row.__doc__ = f"{name}: debugger {'on' if debugger else 'off'}, link {'on' if linked else 'off'}, HOME over {over} for {HOLD_S:.0f} s; Guy says whether the tone is there."
    return row


CREF_STOP = ("CREF stopped: {why}. Do not reopen anything. Reboot by hand: hold POWER until the console is off, then tell Claude.")


def _cref_stop(r: Row, why: str) -> None:
    """Record why and stop the row: no reopen question may follow, because reopening an app that really closed freezes the console."""
    r.probe.note("cref_stopped", why)
    raise c.StopProbe(CREF_STOP.format(why=why) + " (reboot by hand: hold POWER)")


REFUSES_CLOSES = "this build refuses closes"
CLOSE_SET = "launch-close"  # the debug set whose module really closes an app (CLOSE-SWITCH)


def _build_set(number: int) -> str | None:
    """The set of the build named ``number`` from the build folder's manifests; None when no manifest says (kept apart so a test can set it)."""
    from threeds_mcp.rosalina import install

    return install.set_for_number(None, number)


def _cref_build_refuses(r: Row, wanted: int) -> None:
    """Stop (nothing sent) when the named build's manifest is the set that really closes an app; with no manifest at hand a person must type
    that the build refuses closes. The build number alone does not say it: a build made with the switch on can carry the same number."""
    built = _build_set(wanted)
    r.probe.note("build_set", built)
    if built == CLOSE_SET:
        raise c.StopProbe(f"build {wanted} was made with the set {CLOSE_SET}, which really closes an app: nothing was sent")
    if built is None and r.probe.question(f"No manifest names build {wanted}. To send a real close type exactly: {REFUSES_CLOSES}").strip() != REFUSES_CLOSES:
        raise c.StopProbe(f"no manifest names build {wanted} and it was not confirmed that it refuses closes: nothing was sent")


def row_cref(r: Row) -> None:
    """Sitting row C1: the module's refusal of APP_CLOSE (PROTOCOL.md v3.9). One raw APP_CLOSE goes out with HOME in front over the suspended test app;
    the console must answer POLICY with detail 0x4504 and change nothing: the screen is unchanged, HOME's card stays, STATUS still names the app, and the
    app reopens from where it stopped with no new start block in the test app's boot.txt.  Runs only against the build named by --close-refuse-build
    (an older build would really close the app), only with STATUS naming the test app, and only for the test app's own title (``--allow-other-title``
    does not lift that here).  Any reply but the refusal, a changed screen or a missing card stops the row; no reopen question follows a stop."""
    if r.title != int(TEST_APP_TITLE_ID, 16):
        raise c.StopProbe("CREF sends a close only for the test app: --allow-other-title does not lift that here (nothing was sent)")
    wanted = r.probe.args.close_refuse_build
    if wanted is None:
        raise c.StopProbe("CREF needs --close-refuse-build <n> (the build number of the module with the refusal)")
    hello = r.lk.read_only(frames.ROLE_CONTROL, lambda client: client.hello)
    build = hello.value.build if hello.kind is link.ResultKind.OK and hello.value is not None else None
    r.probe.note("build_seen", build)
    if build != wanted:
        raise c.StopProbe(f"the console runs build {build}, not {wanted}: nothing was sent (an older build would really close the app)")
    _cref_build_refuses(r, wanted)
    named_before = r.running()
    r.probe.note("status_names_app_before", named_before)
    if named_before is not True:
        raise c.StopProbe("STATUS does not name the test app: nothing was sent (open the test app, press HOME over it, and run the row again)")
    r.probe.attended("HOME must be in front over the suspended test app. " + STOP_RULE)
    result = r.lk.app_close(r.title)
    r.probe.note("close", settled_dict(result))
    refused = bool(result.kind is link.ResultKind.FAILED and result.code == "policy" and result.detail == frames.APP_REFUSE_HOME)
    if not refused:
        locked = f"; {latch_unknown('CREF', result)}" if result.latches else ""
        _cref_stop(r, f"the reply was {result.kind.value} {result.code}, not the refusal; the module may have closed the app{locked}")
    if not r.probe.yes("Does the screen look unchanged (HOME still in front, nothing closed)?"):
        _cref_stop(r, "the screen changed")
    if not r.probe.yes("Is the test app's card still there in HOME?"):
        _cref_stop(r, "the app's card is gone")
    named = r.running()
    r.probe.note("status_names_app", named)
    if named is not True:
        _cref_stop(r, "STATUS no longer names the app")
    r.probe.attended("Now reopen the app from HOME's card.")
    reopened = r.probe.yes("Does the app show and move on from where it stopped?")
    no_new_block = r.probe.yes("Is there NO new start block in the test app's boot.txt since before the row (read it on the SD card)?")
    finish(r.probe, bool(reopened and no_new_block),
           "FAILED policy detail 0x4504; screen unchanged, card still there, STATUS names the app, the reopen moves on from where it stopped, "
           "no new start block in the test app's boot.txt")


def row_dbgfail(r: Row) -> None:
    """After an error screen: was 'debugger failed' shown, with which hex code, and was the link up."""
    seen = r.probe.yes("Did the Rosalina menu say 'debugger failed' when you enabled the debugger?")
    r.probe.note("debugger_failed_seen", seen)
    if seen:
        r.probe.note("hex_code", r.probe.question("The exact hex code on the screen (0x........)?"))
        r.probe.note("link_was_up", r.probe.yes("Was the link up (Rosalina-MCP page on) at that moment?"))
    finish(r.probe, None, "debugger failed seen: " + ("yes, code and link state recorded" if seen else "no"))


for _name in TONE_ROWS:
    globals()[f"row_{_name.lower()}"] = tone_row(_name)

ROW_FUNCS: dict[str, Callable[[Row], None]] = {row: globals()[f"row_{row.lower()}"] for row in ROWS}
NEEDS_FLAGS = ("R5", "R6", "R8", "R9")


def _add_args(parser) -> None:
    parser.add_argument("--row", required=True, choices=ROWS)
    parser.add_argument("--title-id", default=TEST_APP_TITLE_ID)
    parser.add_argument("--allow-other-title", action="store_true")
    parser.add_argument("--ns-flags", type=lambda text: int(text, 0), help="the winning NS launch flags of R4 (rows R5, R6, R8, R9)")
    parser.add_argument("--try", dest="try_n", type=int, help="write p04c_<row>_try<N>.json (a second run never overwrites a file)")
    parser.add_argument("--close-refuse-build", type=int, help="CREF: the build number of the module that refuses APP_CLOSE; any other build stops the row with nothing sent")


def make_link(probe: c.Probe) -> link.Link:
    from threeds_mcp.config import read_rosalina_key

    key = read_rosalina_key()
    if key is None:
        raise c.StopProbe("no link key: pair the console first")
    return link.Link(link.LinkTarget(probe.host, key))


def result_name(row: str | None, try_n: int | None, run_dir: str | None) -> str:
    """The run file's stem: ``p04c_<row>``, or ``p04c_<row>_try<N>`` (the next free number when the file is there already)."""
    if row not in ROWS:
        return "p04c_launch"
    stem = f"p04c_{row.lower()}"
    try:
        folder = runenv.run_dir(run_dir)
    except Exception:  # noqa: BLE001 - the real parser and Probe report a bad run folder
        return stem
    if try_n is None:
        if not (folder / f"{stem}.json").exists():
            return stem
        try_n = 1
    while (folder / f"{stem}_try{try_n}.json").exists():
        try_n += 1
    return f"{stem}_try{try_n}"


def main(argv: list[str] | None = None, deps: c.Deps | None = None, link_factory: Callable[[c.Probe], link.Link] | None = None) -> int:
    pre = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    pre.add_argument("--row")
    pre.add_argument("--run-dir")
    pre.add_argument("--try", dest="try_n", type=int)
    known, _rest = pre.parse_known_args(sys.argv[1:] if argv is None else argv)   # review M6: the command line, not an empty list
    if known.row in ROWS and known.row not in OFFLINE_ROWS:
        refusal = start_refusal()
        if refusal is not None:   # before run_probe: its stop rule sends neutral packets, and this says "nothing was sent"
            print(f"p04c_launch {known.row}: {refusal}", file=sys.stderr)
            return 1
    name = result_name(known.row, known.try_n, known.run_dir)

    def run(probe: c.Probe) -> None:
        args = probe.args
        if args.title_id.upper() != TEST_APP_TITLE_ID and not args.allow_other_title:
            raise c.StopProbe("launch rows only for the test app's title id (pass --allow-other-title to override)")
        if args.row in NEEDS_FLAGS and args.ns_flags is None:
            raise c.StopProbe(f"{args.row} needs --ns-flags (the winning value of R4)")
        probe.note("row", args.row)
        if args.row in OFFLINE_ROWS:
            ROW_FUNCS[args.row](Row(probe, None, int(args.title_id, 16), args.ns_flags or 0))
            return
        with (link_factory or make_link)(probe) as lk:
            ROW_FUNCS[args.row](Row(probe, lk, int(args.title_id, 16), args.ns_flags or 0))

    return c.run_probe(name, run, argv, deps, __doc__.splitlines()[0], _add_args)


if __name__ == "__main__":
    raise SystemExit(main())
