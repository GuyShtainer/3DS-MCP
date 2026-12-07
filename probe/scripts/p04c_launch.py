"""P0.4c launch rows R0 to R10 (and R2b) of the launch-fix sitting (APP_LAUNCH / APP_CLOSE over the link; LAUNCH-FIX-PLAN.md section 8).

One row per run: ``--row R0`` .. ``--row R10``; each writes its own ``p04c_r<N>.json`` in the run folder with ``pass`` (True, False
or None when only a person can say) and the exact pass line.  Rows that can upset the console (the flag tries of R4, R8b) come last
in their block: run R0 .. R3 first, then R4 (stop at the first flag that shows the app), R5, R6, R8, R9, then R10 only if R4 failed.
Rows after R4 need ``--ns-flags`` (the winning value).  The test app only: another title id needs ``--allow-other-title``.
Usage: ``python -m probe.scripts.p04c_launch --row R2 --host IP --sym g_frame=0x...``.  The link key comes from the server's config
folder; this script never prints it.
"""
from __future__ import annotations

import re
import threading
from collections.abc import Callable
from dataclasses import asdict, is_dataclass

from probe.scripts import _common as c
from threeds_mcp.link import client as link
from threeds_mcp.link import frames

TEST_APP_TITLE_ID = "000400000F3DE700"   # unique id 0xF3DE7 of docs/phase0/PLAN.md section 3.2
FAKE_TITLE_ID = "000400000F3DE7E0"      # made up (tools/r14_fake_ids.txt): R6 launches a title that is not installed
ROWS = ("R0", "R1", "R2", "R2b", *(f"R{n}" for n in range(3, 11)))
BASE_PLUS_3 = 3                          # the debugger's next-application port is the base port plus 3
FLAG_TRIES = (0x4, 0x7, 0x0)             # R4: the NS launch flags, in order
HOME_WAIT_S = 3.0
PC_ENTRY = 0x00100000
R15_HEX = slice(15 * 8, 16 * 8)          # the pc in a ``g`` reply: sixteen 4-byte little-endian registers, hex
RUNNING_POLL_S = 6.0                     # R1: STATUS can be up to 5 s old (review minor 11): poll for 6 s after the hand launch
RUNNING_STEP_S = 0.5
RELEASE_WAIT_S = 20.0                    # R2b: the module frees a catch no client took after about 15 s; wait this long after the OK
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
            raise c.StopProbe(f"{name}: UNKNOWN {result.code}; the console's state is not proven: stop and read the journal")
        return result

    def close_app(self, name: str) -> link.Settled:
        result = self.lk.app_close(self.title)
        self.probe.note(name, settled_dict(result))
        if result.latches:
            raise c.StopProbe(f"{name}: UNKNOWN {result.code}; stop")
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
    """Mode 1, catch, wait 20000: Guy opens the app; BASE+3 holds it at its first instruction."""
    r.probe.attended("After Enter you have 20 s: open the test app from HOME.")
    result = r.launch("launch", mode=1, catch=True, wait_ms=20000)
    if result.kind is not link.ResultKind.OK or not result.value.caught:
        finish(r.probe, False, "OK caught = 1")
        return
    client = r.caught_session()
    stop = client.transact("?").decode(errors="replace")
    r.probe.note("stop_reply", stop)
    r.probe.note("stop_pid_parsed", stop_pid(stop) is not None)
    r.probe.note("pid_matches_reply", stop_pid(stop) == result.value.pid)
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
    r.probe.deps.clock.sleep(1.0)
    client.interrupt()
    client.recv_stop_reply()
    after = r.g_frame(client)
    r.probe.note("g_frame_after_c", after)
    client.cont()
    detach = client.transact(f"D;{result.value.pid:x}").decode(errors="replace")   # a non-extended D answers OK, then the socket closes
    r.probe.note("detach_reply", detach)
    moved = first == 0 and after is not None and after > 0
    ok = r.probe.results["bang_reply"] == "" and r.probe.results["pid_matches_reply"] and moved and detach == "OK"
    finish(r.probe, bool(ok) if pc == PC_ENTRY else None,
           "OK caught = 1, pid = BASE+3 ? pid; ! empty; pc 0x00100000 (else break at the ELF entry); g_frame 0 then moves; D;pid -> OK and the socket closes")


def row_r2b(r: Row) -> None:
    """Mode 1, catch, wait 20000, Guy opens the app, then NOBODY connects to BASE+3: the module frees the catch by itself (F2)."""
    r.probe.attended("After Enter you have 20 s: open the test app from HOME. Then touch nothing for about 20 s more; the probe connects to nothing.")
    result = r.launch("launch", mode=1, catch=True, wait_ms=20000)
    if result.kind is not link.ResultKind.OK or not result.value.caught:
        finish(r.probe, False, "OK caught = 1")
        return
    r.probe.deps.clock.sleep(RELEASE_WAIT_S)
    named = r.wait_running()
    r.probe.note("status_names_app", named)
    moves = r.probe.yes("No debugger client ever connected: does the app show and move (not frozen at its first instruction)?")
    again = r.launch("then_wait", mode=1, catch=True, wait_ms=1000)
    not_busy = again.code == "no_catch" and again.detail == 1
    r.probe.note("next_launch_not_busy", not_busy)
    closed = r.close_app("close")
    gone = closed.value.gone_ms if closed.value is not None else None
    home = r.home_shows()
    finish(r.probe, bool(named and moves and not_busy and closed.kind is link.ResultKind.OK and gone is not None and gone <= 5000 and home),
           "OK caught = 1; with no client the catch is freed after about 15 s (STATUS names the app, it moves, the next mode 1 is not BUSY); APP_CLOSE gone <= 5 s, HOME on screen")


def row_r3(r: Row) -> None:
    """APP_CLOSE of the running app."""
    result = r.close_app("close")
    gone = result.value.gone_ms if result.value is not None else None
    r.probe.deps.clock.sleep(HOME_WAIT_S)
    home = r.home_shows()
    listed = r.running()
    r.probe.note("listed_after", listed)
    finish(r.probe, bool(result.kind is link.ResultKind.OK and gone is not None and gone <= 5000 and home and listed is False),
           "OK, gone_ms <= 5000, HOME on screen, not listed")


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
        foreground = r.probe.yes(f"NS flags {flags:#x}: is the app in the FOREGROUND (SHOT or by eye)?")
        client = r.caught_session()
        try:
            client.cont()
            moves = r.g_frame_moves(client) if foreground else None
            r.probe.note("pm_flags_read_back", result.value.pm_flags)
            r.close_app("close")
        finally:
            client.close()  # review minor 11: an open BASE+3 client would give the next try BUSY 0x4402
        tries.append({"flags": flags, "caught": result.value.caught, "foreground": foreground, "moves": moves})
        if foreground and result.value.caught and moves:
            r.probe.note("winning_flags", flags)
            r.probe.note("tries", tries)
            finish(r.probe, True, "app in the foreground, caught = 1, c -> g_frame moves; PM flags recorded; closed by APP_CLOSE")
            return
    r.probe.note("tries", tries)
    r.probe.note("next", "no value shows the app: interrupt, read pc/lr against APT_ReceiveParameter / GSPGPU_AcquireRight, then route B (R10)")
    finish(r.probe, False, "for one value: app in the foreground")


def row_r5(r: Row) -> None:
    """Mode 0, no catch, the winning flags; then APP_CLOSE."""
    result = r.launch("launch", mode=0, catch=False, wait_ms=10000, ns_flags=r.flags)
    r.probe.deps.clock.sleep(2.0)
    shows = r.running()
    moves = r.probe.yes("Does the app show and move?")
    closed = r.close_app("close")
    gone = closed.value.gone_ms if closed.value is not None else None
    finish(r.probe, bool(result.kind is link.ResultKind.OK and shows and moves and gone is not None and gone <= 5000),
           "app shows, g_frame moves (STATUS), close gone <= 5 s")


def row_r6(r: Row) -> None:
    """A title that is not installed, then the next mode 1 is not BUSY."""
    first = r.launch("fake_title", mode=0, catch=True, wait_ms=5000, ns_flags=r.flags, title=int(FAKE_TITLE_ID, 16))
    second = r.launch("then_wait", mode=1, catch=True, wait_ms=1000)
    finish(r.probe, bool(first.code in ("ns", "no_catch") and second.code == "no_catch" and second.detail == 1),
           "NS (or NO_CATCH 1); the next APP_LAUNCH mode 1 is not BUSY 0x4401 and times out NO_CATCH 1")


def row_r7(r: Row) -> None:
    r.probe.note("ledger", "not made on hardware (no safe way); proven by test_app.c and test_launch_link.py")
    finish(r.probe, None, "stale same-title process: not made on hardware")


def row_r8(r: Row) -> None:
    """Catch, break in the main loop, APP_CLOSE while stopped."""
    result = r.launch("launch", mode=0, catch=True, wait_ms=10000, ns_flags=r.flags)
    if result.kind is not link.ResultKind.OK:
        finish(r.probe, False, "launch for the row")
        return
    client = r.caught_session()
    client.cont()
    r.probe.deps.clock.sleep(1.0)
    client.interrupt()
    r.probe.note("stop_before_close", client.recv_stop_reply().decode(errors="replace"))
    closed = r.close_app("close_while_stopped")
    try:
        end = client.recv_stop_reply().decode(errors="replace")
    except Exception as error:  # noqa: BLE001 - recorded: R8b follows
        end = f"none: {error!r}"
    r.probe.note("end_reply", end)
    gone = closed.value.gone_ms if closed.value is not None else None
    home = r.home_shows()
    if r.probe.args.r8b and not (end[:1] in ("W", "X")):
        r.probe.note("k_reply", client.kill().decode(errors="replace"))
        r.probe.note("gone_after_k", r.running() is False)
    finish(r.probe, bool(end[:1] in ("W", "X") and gone is not None and gone <= 5000 and home),
           "W or X on BASE+3 within 8 s, gone <= 5 s, HOME on screen")


def row_r9(r: Row) -> None:
    """A second launch + close, then a power-off."""
    for n in (1, 2):
        result = r.launch(f"launch_{n}", mode=0, catch=False, wait_ms=10000, ns_flags=r.flags)
        r.probe.deps.clock.sleep(2.0)
        closed = r.close_app(f"close_{n}")
        if result.kind is not link.ResultKind.OK or closed.kind is not link.ResultKind.OK:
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


ROW_FUNCS: dict[str, Callable[[Row], None]] = {row: globals()[f"row_{row.lower()}"] for row in ROWS}
NEEDS_FLAGS = ("R5", "R6", "R8", "R9")


def _add_args(parser) -> None:
    parser.add_argument("--row", required=True, choices=ROWS)
    parser.add_argument("--title-id", default=TEST_APP_TITLE_ID)
    parser.add_argument("--allow-other-title", action="store_true")
    parser.add_argument("--ns-flags", type=lambda text: int(text, 0), help="the winning NS launch flags of R4 (rows R5, R6, R8, R9)")
    parser.add_argument("--r8b", action="store_true", help="R8b: send k on BASE+3 if the stopped close left the process")


def make_link(probe: c.Probe) -> link.Link:
    from threeds_mcp.config import read_rosalina_key

    key = read_rosalina_key()
    if key is None:
        raise c.StopProbe("no link key: pair the console first")
    return link.Link(link.LinkTarget(probe.host, key))


def main(argv: list[str] | None = None, deps: c.Deps | None = None, link_factory: Callable[[c.Probe], link.Link] | None = None) -> int:
    row = next((argv[i + 1] for i, a in enumerate(argv or []) if a == "--row" and i + 1 < len(argv)), None)
    name = f"p04c_{row.lower()}" if row in ROWS else "p04c_launch"

    def run(probe: c.Probe) -> None:
        args = probe.args
        if args.title_id.upper() != TEST_APP_TITLE_ID and not args.allow_other_title:
            raise c.StopProbe("launch rows only for the test app's title id (pass --allow-other-title to override)")
        if args.row in NEEDS_FLAGS and args.ns_flags is None:
            raise c.StopProbe(f"{args.row} needs --ns-flags (the winning value of R4)")
        probe.note("row", args.row)
        with (link_factory or make_link)(probe) as lk:
            ROW_FUNCS[args.row](Row(probe, lk, int(args.title_id, 16), args.ns_flags or 0))

    return c.run_probe(name, run, argv, deps, __doc__.splitlines()[0], _add_args)


if __name__ == "__main__":
    raise SystemExit(main())
