"""P0.8 install, launch, HOME close and the ack timing (sitting 2 rows 1-3, plus Phase 2 errata E1-E4c).  Runs only
if the census cleared the contexts.

``--stage install`` (E1): FBI main menu (item 0) -> UP, UP -> shot of the main menu with the cursor on Remote Install
(S1') -> A -> shot of the Remote Install list (S1) -> A -> shot of Receive URL(s) (S2) -> serve the CIA and push its URL,
HOLDING the connection -> wait -> shot of the install prompt (S3) -> A -> wait for the GET, the delivery and the
end-of-install ack on the held connection.  NEVER a B while installing (the combo is inert there, but a B in
a notice is not).  Outcomes are verified by effect: the server logged the whole file and FBI sent its ack.
``--stage launch`` (E2, route F's exact path): from a fresh FBI's main menu on item 0: DOWN x6 -> shot of the main
menu on Titles (F1) -> A (opens the list) -> Titles shots until two agree on the test app's index (recorded) -> A
(Title Action) -> A -> shot of "Launch the selected title?" -> A (``--answer yes``) or B (``--answer no``: no launch
within 10 s, A36).  Anything unexpected: exactly one B and stop.
``--stage close`` (E3): a touch pre-check inside the test app, then HOME, a local shot, the Close point the main loop
marks and Guy confirms, ONE touch with Guy watching, a local shot of the close prompt, and which input confirms.
``--stage ack`` (E4, E4c): three timed pushes answered No (prompt timing), a push answered No (no request in 30 s,
ack logged), and a push answered Yes at least 10 s after the prompt (no request before it; t(answer) noted).
Needs the calibration of P0.2 in the run folder (use --run-dir).  Usage:
``python -m probe.scripts.p08_fbi --stage install --cia FILE --lan-addr IP``.
"""
from __future__ import annotations

import argparse
import contextlib
import json
import shutil
import time

from probe import fbipush, httpserve, runenv, shot
from probe.scripts import _common as c

POLL_S = 5.0
MAX_POLLS = 120
PRESS_MS = 100
GAP_MS = 150
PROMPT_WAIT_S = 3.0               # S3 waits this long after the push (Phase 2 prompt_ms; E4c measures it)
INSTALL_LIMIT_S = 300.0           # the install must end (ack) within this; no B is ever sent while waiting
ACK_POLL_REAL_S = 0.25            # real seconds spent waiting on the held connection per poll
ACK_POLL_SLEEP_S = 0.75           # plus this much on the probe clock (virtual in tests)
DELAYED_YES_S = 10.0              # E4: the Yes comes at least this long after the prompt appears
NO_WAIT_S = 30.0                  # E4: a No must produce no request at all in this window
ACK_AFTER_NO_REAL_S = 5.0
NO_LAUNCH_WAIT_S = 10.0           # E2 (A36): after B at the launch prompt nothing may start within this
TOUCH_TOLERANCE_PX = 4            # E3: the coordinates the test app reads must agree with the planned ones
TOUCH_HOLD_MS = 150
SERVER_SLEEP = time.sleep         # the throttled server's sleep; tests replace it
PROMPT_SHOTS_MAX = 4


class Navigator:
    """Presses and shot-and-confirm steps shared by all stages."""

    def __init__(self, probe: c.Probe, macro):
        self.probe, self.macro = probe, macro

    def press(self, *names: str) -> None:
        script = []
        for name in names:
            script += [{"buttons": [name], "ms": PRESS_MS}, {"buttons": [], "ms": GAP_MS}]
        reply = self.probe.deps.guard.play(script)
        if not reply.ok:
            raise c.StopProbe(f"guard failed: {reply.error}")

    def shoot_result(self, label: str) -> shot.ShotResult:
        result = self.macro.take(label)
        if not result.ok:
            raise c.StopProbe(f"{label}: macro {result.status}: {result.note}")
        return result

    def shoot(self, label: str, expect: str, *, is_prompt: bool = False) -> bool:
        """One macro shot, then the user judges the pulled image.  A mismatch stops (one B first on a prompt)."""
        result = self.shoot_result(label)
        shown = self.probe.yes(f"Shot '{label}' ({result.files[:1]}) in the run folder: does it show {expect}?")
        if not shown:
            if is_prompt:
                self.press("B")
            raise c.StopProbe(f"{label}: not the expected screen; stopped")
        return True


FBI_CONTEXTS = ("fbi_main", "fbi_remote_install", "fbi_receive_url", "fbi_install_prompt", "fbi_titles",
                "fbi_launch_prompt")
# E18: the install walk shoots the main menu with the cursor on Remote Install (S1'); route F's walk shoots it on Titles
# (F1).  Both are census contexts run in sitting 2 (p02b_census --contexts fbi_main_remote_install,fbi_main_titles).
NEEDED_CONTEXTS = {"install": (*FBI_CONTEXTS, "fbi_main_remote_install"),
                   "launch": (*FBI_CONTEXTS, "fbi_main_titles"),
                   "close": ("home",),
                   "ack": ("fbi_receive_url", "fbi_install_prompt")}


MAX_THROTTLE_S = 60.0


def bounded_throttle(text: str) -> float:
    """argparse type: a throttle must stay well under the server's 300 s timeout."""
    value = float(text)
    if not 0.0 <= value <= MAX_THROTTLE_S:
        raise argparse.ArgumentTypeError(f"must be between 0 and {MAX_THROTTLE_S:g} seconds")
    return value


def require_census(probe: c.Probe, stage: str) -> None:
    """P0.8 runs only in contexts the census (P0.2b) cleared: the macro's combo and A must be inert there."""
    path = probe.run_dir / "p02b_census.json"
    if not path.is_file():
        raise c.StopProbe("no census result in this run folder: run p02b_census first (or pass --run-dir). "
                          "Fallback without a cleared census: take no automatic shots, work by hand")
    allowed = set(json.loads(path.read_text()).get("allowed_contexts", []))
    missing = [name for name in NEEDED_CONTEXTS[stage] if name not in allowed]
    if missing:
        raise c.StopProbe(f"the census did not clear {missing}: no automatic shots there; work by hand")


# ---- the held push ---------------------------------------------------------------------------------------------
def _need_cia(probe: c.Probe) -> None:
    if not probe.args.cia or not probe.args.lan_addr:
        raise c.StopProbe("--cia and --lan-addr are required for this stage (checked before any input)")


@contextlib.contextmanager
def push_session(probe: c.Probe, *, throttle_s: float = 0.0):
    """Serve the CIA, push its URL holding the connection; yields ``(served, held, push_wall)``.  Closes both."""
    clock = probe.deps.clock
    with httpserve.serve_file(probe.args.cia, probe.args.lan_addr, timer=clock.mono, throttle_s=throttle_s,
                              sleep=lambda s: SERVER_SLEEP(s)) as served:
        held = fbipush.push(probe.host, served.url, port=probe.args.fbi_port, connect=probe.deps.connect,
                            hold=True, timer=clock.mono)
        wall = clock.wall()
        try:
            yield served, held, wall
        finally:
            held.close()


def gets(served: httpserve.ServedFile) -> list[httpserve.RequestRecord]:
    return [r for r in list(served.log) if r.method == "GET" and r.path_ok]


def await_install(probe: c.Probe, served, held, *, on_installing=None, limit_s: float | None = None) -> dict:
    """Wait for the GET, the delivery and the end-of-install ack on the held connection.  ``on_installing`` runs
    once, as soon as the GET is in and the delivery is not complete (E13's A in the Installing view).  No key
    is sent here except what ``on_installing`` sends.  Returns the numbers; the caller decides pass or stop."""
    clock = probe.deps.clock
    limit = INSTALL_LIMIT_S if limit_s is None else limit_s
    started, fired = clock.mono(), False
    ack = None
    while clock.mono() - started < limit:
        ack = held.wait_ack(ACK_POLL_REAL_S)
        if on_installing is not None and not fired and gets(served) and not served.complete:
            fired = True
            on_installing()
        if ack is not None:
            break
        clock.sleep(ACK_POLL_SLEEP_S)
    return {"ack": ack, "fired": fired}


def install_numbers(served, held, t_push: float) -> dict:
    """Seconds-and-bytes facts of one push, relative to t(push); no addresses."""
    first = gets(served)[0].t if gets(served) else None
    ack = held.ack
    out = {"requests": len(served.log), "gets": len(gets(served)), "heads": sum(r.method == "HEAD" for r in served.log),
           "range_seen": any(r.range for r in served.log), "served_bytes": served.bytes_sent,
           "file_size": served.size, "whole_file_served": served.complete,
           "get_after_push_ms": None if first is None else round((first - t_push) * 1000),
           "delivery_ms": None if first is None or served.finished_t is None
           else round((served.finished_t - first) * 1000),
           "ack_byte": None if ack is None else ack.byte,
           "ack_closed_without_byte": None if ack is None else ack.closed,
           "ack_after_push_ms": None if ack is None else round((ack.t - t_push) * 1000),
           "ack_after_delivery_ms": None if ack is None or served.finished_t is None
           else round((ack.t - served.finished_t) * 1000)}
    if out["delivery_ms"] and out["whole_file_served"]:
        out["delivery_bytes_per_s"] = round(served.size / (out["delivery_ms"] / 1000))
    return out


def log_for_result(served) -> list[dict]:
    """The request log for the (local) result file; the random token is never in it."""
    return served.log_dicts()


# ---- E1: install -----------------------------------------------------------------------------------------------
def install(probe: c.Probe, nav: Navigator) -> None:
    _need_cia(probe)
    clock = probe.deps.clock
    for round_no in range(1, probe.args.repeat + 1):
        probe.attended(f"Install round {round_no}: open FBI on its main menu with the cursor on item 0.")
        nav.press("UP", "UP")
        nav.shoot(f"install{round_no}-main-remote-install", "the FBI main menu with the cursor on Remote Install (S1')")
        nav.press("A")
        nav.shoot(f"install{round_no}-remote-install", "the Remote Install list (S1)")
        nav.press("A")
        nav.shoot(f"install{round_no}-receive-urls", "the Receive URL(s) view (S2)")
        with push_session(probe, throttle_s=probe.args.throttle_s) as (served, held, _wall):
            t_push = held.t_push
            clock.sleep(probe.args.prompt_wait)                      # the prompt needs prompt_ms to appear
            nav.shoot(f"install{round_no}-prompt", "'Install from the received URL(s)?' (S3)", is_prompt=True)
            nav.press("A")
            outcome = await_install(probe, served, held)
            numbers = install_numbers(served, held, t_push)
            probe.note(f"round{round_no}", {**numbers, "request_log": log_for_result(served)})
            if outcome["ack"] is None:
                raise c.StopProbe("no end-of-install ack within the limit; no B was sent (never a B while installing)")
            if outcome["ack"].byte is None:
                raise c.StopProbe("the connection closed without an ack byte; no B was sent")
            if not gets(served):
                raise c.StopProbe("the ack came before any request: the prompt was answered No or the install did "
                                  "not start; no further input")
        shows = probe.question("FBI now shows: 1 = the install-finished notice, 2 = the Receive URL(s) view, "
                               "3 = anything else (stops):")
        if shows not in {"1", "2"}:
            raise c.StopProbe("unexpected screen after the ack; no B was sent")
        if shows == "1":
            nav.press("B")                                    # dismiss the notice; the install is over
        nav.press("B")
        nav.press("B")
        probe.note(f"round{round_no}_back_on_main_menu", probe.yes("FBI is on its main menu again?"))
    probe.note("fbi_version", probe.question("FBI version shown on the main menu (if visible):"))
    probe.note("home_icon_and_gift_box", probe.question("Where did the HOME icon land after reinstall; gift box?"))


# ---- E2: launch (route F's exact path) -------------------------------------------------------------------------
def launch(probe: c.Probe, nav: Navigator, vclient) -> None:
    boot = f"{c.TEST_APP_DIR}/boot.txt"
    boot_before = c.file_size(vclient.vfile, boot)       # boot.txt only grows: each start appends a block
    answer = probe.args.answer
    probe.attended("A fresh FBI on its main menu with the cursor on item 0 (start it fresh; the walk counts from item 0).")
    nav.press(*["DOWN"] * 6)
    nav.shoot("launch-main-titles", "the FBI main menu with the cursor on Titles (F1)")
    nav.press("A")
    indexes: list[str] = []
    for attempt in range(6):
        probe.deps.clock.sleep(1.0)
        nav.shoot_result(f"launch-titles-{attempt}")
        indexes.append(probe.question("Index of the test app in this Titles shot (0 = first row; '-' if absent):"))
        if len(indexes) >= 2 and indexes[-1] == indexes[-2] and indexes[-1] != "-":
            break
    else:
        raise c.StopProbe("two consecutive shots never agreed on the test app's index")
    probe.note("test_app_index", indexes[-1])
    probe.note("titles_index_answers", indexes)
    if indexes[-1] != "0":
        raise c.StopProbe(f"the test app is at index {indexes[-1]}, not 0: route F needs index 0; no A was sent "
                          "(back out of the list by hand)")
    nav.press("A")
    nav.press("A")
    nav.shoot("launch-prompt", "'Launch the selected title?' AND the test app's title info on the top screen",
              is_prompt=True)
    if answer == "no":
        nav.press("B")
        probe.deps.clock.sleep(NO_LAUNCH_WAIT_S)
        fresh = c.read_tail(vclient.vfile, boot, boot_before)
        probe.note("launch_answer", "no")
        probe.note("no_launch_within_10s", not fresh)         # A36: B at the prompt launches nothing
        probe.attended("Bring FBI back to its main menu (item 0) or restart it before the next stage.")
        return
    nav.press("A")
    probe.deps.clock.sleep(3.0)
    fresh = c.read_tail(vclient.vfile, boot, boot_before)      # only what this launch wrote counts
    probe.note("launch_answer", "yes")
    probe.note("boot_txt_grew", bool(fresh))
    build_id = probe.args.build_id or probe.saved_p03().get("build_id")
    if build_id:
        probe.note("build_id_after_launch", build_id in fresh)


# ---- E3: touch pre-check, the Close point, the close prompt -----------------------------------------------------
def _touch(probe: c.Probe, x: int, y: int) -> None:
    reply = probe.deps.guard.play([{"buttons": ["TOUCH"], "ms": TOUCH_HOLD_MS, "touch": [x, y]},
                                   {"buttons": [], "ms": GAP_MS}])
    if not reply.ok:
        raise c.StopProbe(f"guard failed on the touch: {reply.error}")


def _parse_point(text: str) -> tuple[int, int] | None:
    parts = text.replace(",", " ").split()
    if len(parts) == 2 and all(p.lstrip("-").isdigit() for p in parts):
        return int(parts[0]), int(parts[1])
    return None


def save_local_template(probe: c.Probe, result: shot.ShotResult, name: str) -> list[str]:
    """Copy a close-prompt shot into the state folder's templates (local only, never committed)."""
    target = runenv.state_dir() / "templates"
    target.mkdir(parents=True, exist_ok=True)
    saved = []
    for file in result.files:
        if file.endswith(".bmp"):
            screen = "top" if "_top" in file else "bot"
            shutil.copyfile(probe.run_dir / "shots" / file, target / f"{name}_{screen}.bmp")
            saved.append(f"{name}_{screen}.bmp")
    return saved


def close_home(probe: c.Probe, nav: Navigator) -> None:
    """E3.  The probe touches the screen exactly twice, Guy watching: once inside the test app (the pre-check) and
    once at the Close point.  Everything else on the console is Guy's."""
    planned = (probe.args.close_x, probe.args.close_y)
    if None in planned:
        raise c.StopProbe("--close-x and --close-y (the planned Close coordinates) are required for this stage")
    probe.attended("The test app is in the foreground. The probe will touch the bottom screen ONCE at the planned "
                   f"Close point ({planned[0]}, {planned[1]}) to check the touch mapping; the app prints what it reads.")
    _touch(probe, *planned)
    read_x = probe.number("The test app printed touch x:")
    read_y = probe.number("The test app printed touch y:")
    agree = (read_x is not None and read_y is not None and abs(read_x - planned[0]) <= TOUCH_TOLERANCE_PX
             and abs(read_y - planned[1]) <= TOUCH_TOLERANCE_PX)
    probe.note("touch_precheck", {"planned": list(planned), "read": [read_x, read_y], "within_4px": agree})
    if not agree:
        raise c.StopProbe("the test app read other coordinates than the planned ones (more than 4 px apart): "
                          "no touch at HOME")
    nav.press("HOME")
    nav.shoot("close-home", "the HOME menu (the shot stays in the run folder)")
    probe.attended("The main loop now marks the Close control's centre on the bottom picture of the 'close-home' "
                   "shot in the run folder. Look at the mark; it is the point that will be touched.")
    marked = _parse_point(probe.question("Marked Close point 'x y' (typed by the main loop):"))
    if marked is None:
        raise c.StopProbe("no Close point given")
    if max(abs(marked[0] - planned[0]), abs(marked[1] - planned[1])) > TOUCH_TOLERANCE_PX:
        raise c.StopProbe(f"the marked point {marked} differs from the pre-checked one by more than "
                          f"{TOUCH_TOLERANCE_PX} px: re-run with --close-x/--close-y at the marked point; no touch at HOME")
    if not probe.yes("The Close point is the mark shown:"):
        raise c.StopProbe("the Close point was not confirmed; no touch at HOME")
    probe.note("close_point", list(marked))
    _touch(probe, *marked)                                  # the second and last touch
    probe.attended("Look at the console: the Close prompt should be showing. Do not touch anything.")
    confirm_input = probe.question("Which input confirms the close prompt: A / touch Yes / other?")
    probe.note("close_confirm_input", confirm_input)
    # F7: the macro presses A.  On a screen the census has not cleared (the close prompt) an A may be the confirming
    # input, so the shot is taken only if the census cleared 'home_close_prompt' or Guy confirms right now that
    # A does not confirm it; the default is declined.
    cleared = "home_close_prompt" in set(json.loads((probe.run_dir / "p02b_census.json").read_text())
                                         .get("allowed_contexts", []))
    a_confirms = "a" in confirm_input.lower().replace("/", " ").replace(",", " ").split()
    if a_confirms:
        probe.note("home_close_prompt_template", "declined: A confirms the prompt")
    elif cleared or probe.yes("The close prompt is NOT a census-cleared screen and the macro presses A on it. You have "
                              "just said A does not confirm it. Send the macro for the local template?"):
        result = nav.shoot_result("close-prompt")
        probe.note("home_close_prompt_template", save_local_template(probe, result, "home_close_prompt"))
    else:
        probe.note("home_close_prompt_template", "declined")
    probe.attended("Confirm the close prompt on the console yourself; the application closes and HOME shows.")
    probe.note("home_recovered", probe.yes("HOME shows again?"))
    probe.note("one_tap_select_behaviour", "unverified")
    probe.deps.say("\n    Add to console.toml (local only):\n    [home_close]\n"
                   f"    x = {marked[0]}\n    y = {marked[1]}\n    confirm = \"guard\"\n")


# ---- E4 / E4c: ack timing and the fetch rule --------------------------------------------------------------------
def prompt_timing(probe: c.Probe, nav: Navigator, served, held, push_wall: float) -> dict:
    """E4c: timed shots after the push until Guy says the prompt is on screen; ms are shot-capture time minus push."""
    rows = []
    prompt_ms = None
    model = nav.macro.model
    for index in range(PROMPT_SHOTS_MAX):
        result = nav.shoot_result(f"ack-prompt-timing-{index}")
        if result.top_console_ms is None:
            continue
        capture_wall = (result.top_console_ms - model.offset_ms) / 1000.0 - shot.EPOCH_1900_TO_1970_S
        after_ms = round((capture_wall - push_wall) * 1000)
        visible = probe.yes(f"Shot {result.files[:1]}: is the install prompt on screen in it?")
        rows.append({"shot_after_push_ms": after_ms, "prompt_visible": visible})
        if visible:
            prompt_ms = after_ms
            break
    camera = probe.question("Prompt time by camera in ms after the push (blank if none):")
    return {"shots": rows, "prompt_ms_upper_bound": prompt_ms, "camera_ms": camera}


def answer_no(probe: c.Probe, served, held, *, wait_s: float) -> dict:
    """The user answers No: no request at all within ``wait_s`` after the cue, and the ack is logged.  The ack is
    polled during the whole window so its time is the arrival, not the end of the wait."""
    clock = probe.deps.clock
    t_cue = clock.mono()
    probe.attended("Answer NO on the console now (the prompt's No), then press Enter.")
    started, ack = clock.mono(), None
    while clock.mono() - started < wait_s:
        if ack is None:
            ack = held.wait_ack(ACK_POLL_REAL_S)
        clock.sleep(ACK_POLL_SLEEP_S)
    if ack is None:
        ack = held.wait_ack(ACK_AFTER_NO_REAL_S)
    return {"requests_after_no": len(served.log), "gets_after_no": len(gets(served)), "waited_s": wait_s,
            "ack_byte": None if ack is None else ack.byte,
            "ack_closed_without_byte": None if ack is None else ack.closed,
            "ack_after_cue_ms": None if ack is None else round((ack.t - t_cue) * 1000)}


def ack_stage(probe: c.Probe, nav: Navigator) -> None:
    _need_cia(probe)
    clock = probe.deps.clock
    probe.attended("FBI is on its Receive URL(s) view (menu closed; nothing else running). If your Mac shows a "
                   "firewall prompt for the interpreter, note it and allow it.")
    probe.note("firewall_prompt_seen", probe.yes("Did a macOS firewall prompt appear (now or before)?"))
    # E4c: three pushes, each answered No, timed by shots
    timing = []
    for index in range(3):
        with push_session(probe) as (served, held, wall):
            clock.sleep(probe.args.prompt_wait)
            row = prompt_timing(probe, nav, served, held, wall)
            row["no"] = answer_no(probe, served, held, wait_s=2.0)
            timing.append(row)
    probe.note("e4c_prompt_timing", timing)
    seen = [r["prompt_ms_upper_bound"] for r in timing if r["prompt_ms_upper_bound"] is not None]
    probe.note("prompt_ms", max(seen) if seen else None)
    # E4: a push answered No: no request at all within 30 s, ack logged
    with push_session(probe) as (served, held, _wall):
        clock.sleep(probe.args.prompt_wait)
        nav.shoot("ack-no-prompt", "'Install from the received URL(s)?'", is_prompt=True)
        probe.note("e4_no", {**answer_no(probe, served, held, wait_s=NO_WAIT_S), "request_log": log_for_result(served)})
    # E4: a push answered Yes at least 10 s after the prompt appears
    with push_session(probe) as (served, held, _wall):
        t_push = held.t_push
        clock.sleep(probe.args.prompt_wait)
        nav.shoot("ack-yes-prompt", "'Install from the received URL(s)?'", is_prompt=True)
        t_prompt = clock.mono()
        clock.sleep(DELAYED_YES_S)
        t_cue = clock.mono()
        probe.attended("Answer YES on the console now, then press Enter here at once.")
        t_answer = clock.mono()
        outcome = await_install(probe, served, held)
        numbers = install_numbers(served, held, t_push)
        first = gets(served)[0].t if gets(served) else None
        early = [r for r in served.log if r.t < t_cue]
        probe.note("e4_yes", {**numbers, "prompt_to_cue_s": round(t_cue - t_prompt, 1),
                              "requests_before_cue": len(early),
                              "first_get_after_cue_ms": None if first is None else round((first - t_cue) * 1000),
                              "answer_after_cue_ms": round((t_answer - t_cue) * 1000),
                              "ack_after_answer_ms": None if outcome["ack"] is None
                              else round((outcome["ack"].t - t_answer) * 1000),
                              "request_log": log_for_result(served)})
        if outcome["ack"] is None:
            raise c.StopProbe("no end-of-install ack within the limit; no B was sent")
    probe.attended("Dismiss FBI's install-finished notice by hand (B), then continue. The probe sends no key here.")


# ---- the stage runner ---------------------------------------------------------------------------------------------
def run(probe: c.Probe) -> None:
    """FBI and HOME are not the test app: no GDB attach; the closed check is the user's confirmation."""
    require_census(probe, probe.args.stage)
    vclient = probe.vfile_client()
    mem = c.AppMemory(None, {})   # no test-app memory here; the clock model must come from P0.3's clock.json
    base = c.make_macro(probe, vclient, mem, combo_inert=False, closed_check=shot.human_closed_check(probe.question))
    if len(base.delays_ms) < shot.MIN_SAMPLES_NARROW:
        raise c.StopProbe("no calibration in this run folder: run P0.2 first or pass --run-dir")
    c.confirm_console_combo(probe, base.cfg.combo)       # before any input
    nav = Navigator(probe, base)
    try:
        {"install": lambda: install(probe, nav), "launch": lambda: launch(probe, nav, vclient),
         "close": lambda: close_home(probe, nav), "ack": lambda: ack_stage(probe, nav)}[probe.args.stage]()
    finally:
        base.save_calibration(probe.run_dir / c.CALIBRATION_FILE)


def add_args(parser) -> None:
    parser.add_argument("--stage", choices=("install", "launch", "close", "ack"), required=True)
    parser.add_argument("--fbi-port", type=int, default=fbipush.FBI_PORT)
    parser.add_argument("--cia", help="the test app CIA to serve (install, ack)")
    parser.add_argument("--lan-addr", help="this machine's LAN address to bind to (install, ack)")
    parser.add_argument("--repeat", type=int, default=2)
    parser.add_argument("--prompt-wait", type=float, default=PROMPT_WAIT_S,
                        help="seconds between the push and the prompt shot (install, ack)")
    parser.add_argument("--throttle-s", type=bounded_throttle, default=0.0,
                        help="spread the CIA over at least this many seconds (0 to 60)")
    parser.add_argument("--answer", choices=("yes", "no"), default="yes", help="launch stage: the launch prompt's answer")
    parser.add_argument("--close-x", type=int, help="close stage: the planned Close x on the 320x240 bottom screen")
    parser.add_argument("--close-y", type=int, help="close stage: the planned Close y")


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    stage = argv[argv.index("--stage") + 1] if argv and "--stage" in argv else "stage"
    return c.run_probe(f"p08_fbi-{stage}", run, argv, deps, __doc__.splitlines()[0], add_args)


if __name__ == "__main__":
    raise SystemExit(main())
