"""P0.8 install, launch and HOME close (sitting 2 rows 1-3).  Runs only if the census cleared the contexts.

``--stage install``: FBI main menu (item 0) -> Up, Up -> Remote Install (shot at the destination) -> A ->
Receive URL(s) (shot) -> serve the CIA, push its URL -> shot of "Install from the received URL(s)?" ->
A -> poll with shots every 5 s (NEVER a B while installing; the combo is inert there) -> B, B.  Outcomes
are verified by effect: the server logged the whole file, then the build id after launch.
``--stage launch``: from the main menu (cursor on 11): five Up -> Titles, shots until two agree that the
test app is at index 0, A, A, shot of "Launch the selected title?" with the title info -> A.  Anything
else: exactly one B and stop.  ``--stage close``: HOME is opened by the guard, the user touches Close and confirms by hand.
Needs the calibration of P0.2 in the run folder (use --run-dir).  Usage:
``python -m probe.scripts.p08_fbi --stage install --cia FILE --lan-addr IP``.
"""
from __future__ import annotations

import json

from probe import fbipush, httpserve, shot
from probe.scripts import _common as c

POLL_S = 5.0
MAX_POLLS = 120
PRESS_MS = 100
GAP_MS = 150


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

    def shoot(self, label: str, expect: str, *, is_prompt: bool = False) -> bool:
        """One macro shot, then the user judges the pulled image.  A mismatch stops (one B first on a prompt)."""
        result = self.macro.take(label)
        if not result.ok:
            raise c.StopProbe(f"{label}: macro {result.status}: {result.note}")
        shown = self.probe.yes(f"Shot '{label}' ({result.files[:1]}) in the run folder: does it show {expect}?")
        if not shown:
            if is_prompt:
                self.press("B")
            raise c.StopProbe(f"{label}: not the expected screen; stopped")
        return True


FBI_CONTEXTS = ("fbi_main", "fbi_remote_install", "fbi_receive_url", "fbi_install_prompt", "fbi_titles",
                "fbi_launch_prompt")
NEEDED_CONTEXTS = {"install": FBI_CONTEXTS, "launch": FBI_CONTEXTS, "close": ("home",)}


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


def install(probe: c.Probe, nav: Navigator) -> None:
    if not probe.args.cia or not probe.args.lan_addr:
        raise c.StopProbe("--cia and --lan-addr are required for the install stage (checked before any input)")
    for round_no in range(1, probe.args.repeat + 1):
        probe.attended(f"Install round {round_no}: open FBI on its main menu with the cursor on item 0.")
        nav.press("UP", "UP")
        nav.shoot(f"install{round_no}-remote-install", "the Remote Install list")
        nav.press("A")
        nav.shoot(f"install{round_no}-receive-urls", "the Receive URL(s) view")
        with httpserve.serve_file(probe.args.cia, probe.args.lan_addr) as served:
            fbipush.push(probe.host, served.url, port=probe.args.fbi_port, connect=probe.deps.connect)
            nav.shoot(f"install{round_no}-prompt", "'Install from the received URL(s)?'", is_prompt=True)
            nav.press("A")
            for poll in range(MAX_POLLS):
                probe.deps.clock.sleep(POLL_S)
                nav.shoot(f"install{round_no}-poll{poll}", "either the Installing view or the Receive URL(s) view")
                state = probe.question("Installing view = 1, Receive URL(s) view (done) = 2, other = 3:")
                if state == "2":
                    break
                if state != "1":
                    raise c.StopProbe("unexpected screen while installing; no B was sent")
            else:
                raise c.StopProbe("the install did not finish within the polling limit; no B was sent")
            probe.note(f"round{round_no}", {"served_bytes": served.bytes_sent, "file_size": served.size,
                                           "whole_file_served": served.complete})
        nav.press("B")
        nav.press("B")
    probe.note("fbi_version", probe.question("FBI version shown on the main menu (if visible):"))
    probe.note("home_icon_and_gift_box", probe.question("Where did the HOME icon land after reinstall; gift box?"))


def launch(probe: c.Probe, nav: Navigator, vclient) -> None:
    boot = f"{c.TEST_APP_DIR}/boot.txt"
    boot_before = c.file_size(vclient.vfile, boot)       # boot.txt only grows: each start appends a block
    probe.attended("FBI main menu, cursor on 11 (Remote Install).")
    nav.press(*["UP"] * 5)
    agreeing = []
    for attempt in range(6):
        probe.deps.clock.sleep(1.0)
        result = nav.macro.take(f"launch-titles-{attempt}")
        if not result.ok:
            raise c.StopProbe(f"titles shot failed: {result.status}")
        agreeing.append(probe.yes("Is the test app at index 0 in this Titles shot?"))
        if len(agreeing) >= 2 and agreeing[-1] and agreeing[-2]:
            break
    else:
        raise c.StopProbe("two consecutive shots never agreed")
    nav.press("A")
    nav.press("A")
    nav.shoot("launch-prompt", "'Launch the selected title?' AND the test app's title info on the top screen",
              is_prompt=True)
    nav.press("A")
    probe.deps.clock.sleep(3.0)
    fresh = c.read_tail(vclient.vfile, boot, boot_before)      # only what this launch wrote counts
    probe.note("boot_txt_grew", bool(fresh))
    build_id = probe.args.build_id or probe.saved_p03().get("build_id")
    if build_id:
        probe.note("build_id_after_launch", build_id in fresh)


def close_home(probe: c.Probe, nav: Navigator) -> None:
    """HOME opened by the guard's HOME press; the user closes the application by hand (no coordinates typed)."""
    probe.attended("Return to the test app (it is in the foreground).")
    nav.press("HOME")
    nav.shoot("close-home", "the HOME menu")
    probe.attended("On the console touch the Close control of the HOME menu yourself, so HOME's close prompt shows.")
    nav.shoot("close-prompt", "HOME's close prompt")
    probe.attended("Confirm the close prompt on the console yourself, then the application closes and HOME shows.")
    probe.note("close_by_hand", True)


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
         "close": lambda: close_home(probe, nav)}[probe.args.stage]()
    finally:
        base.save_calibration(probe.run_dir / c.CALIBRATION_FILE)


def add_args(parser) -> None:
    parser.add_argument("--stage", choices=("install", "launch", "close"), required=True)
    parser.add_argument("--fbi-port", type=int, default=fbipush.FBI_PORT)
    parser.add_argument("--cia", help="the test app CIA to serve (install)")
    parser.add_argument("--lan-addr", help="this machine's LAN address to bind to (install)")
    parser.add_argument("--repeat", type=int, default=2)


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    stage = argv[argv.index("--stage") + 1] if argv and "--stage" in argv else "stage"
    return c.run_probe(f"p08_fbi-{stage}", run, argv, deps, __doc__.splitlines()[0], add_args)


if __name__ == "__main__":
    raise SystemExit(main())
