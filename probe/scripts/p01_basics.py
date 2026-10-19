"""P0.1 basics (sitting 1 row 1): every input of the table except HOME, one script each.

In the test app each input should act exactly once (counted from edges.csv).  On HOME only the d-pad,
B and HOME are sent, with the user watching; an A on HOME is sent only after the user confirms the
cursor is on the test app.  Usage: ``python -m probe.scripts.p01_basics [--host IP] [--skip-home]``.
"""
from __future__ import annotations

from probe import analyze_edges
from probe.scripts import _common as c

IN_APP_INPUTS = ("A", "B", "X", "Y", "L", "R", "ZL", "ZR", "START", "SELECT", "UP", "DOWN", "LEFT",
                 "RIGHT", "CS_UP", "CS_DOWN", "CS_LEFT", "CS_RIGHT", "CP_UP", "CP_DOWN", "CP_LEFT",
                 "CP_RIGHT", "TOUCH")
HOME_INPUTS = ("UP", "DOWN", "LEFT", "RIGHT", "B", "HOME")
HOLD_MS = 100
GAP_MS = 100
TOUCH_POINT = [160, 120]


def press_script(name: str) -> list[dict]:
    """One press then neutral; TOUCH carries a point in the middle of the bottom screen."""
    step = {"buttons": [name], "ms": HOLD_MS}
    if name == "TOUCH":
        step["touch"] = TOUCH_POINT
    return [step, {"buttons": [], "ms": GAP_MS}]


def play_checked(probe: c.Probe, script: list[dict]) -> None:
    reply = probe.deps.guard.play(script)
    if not reply.ok:
        raise c.StopProbe(f"guard refused or failed: {reply.error}")


EDGES = f"{c.TEST_APP_DIR}/edges.csv"


def run(probe: c.Probe) -> None:
    probe.attended("Launch the test app from HOME, hands off the console, then continue.")
    vclient = probe.vfile_client()
    before = c.file_size(vclient.vfile, EDGES)      # stat only: the running app holds edges.csv open
    for name in IN_APP_INPUTS:
        play_checked(probe, press_script(name))
        probe.deps.clock.sleep(0.3)
    probe.note("physical_input_between_scripts", probe.yes("Does physical input still work on the console?"))
    probe.attended("Close the test app now so its log is complete and released (nothing opens a file the app "
                   "holds), then continue.")
    text = c.read_tail(vclient.vfile, EDGES, before)
    rows = analyze_edges.parse_edges_csv(text)
    downs = analyze_edges.down_inputs(rows)
    counts = {name: downs.count(name) for name in IN_APP_INPUTS}
    probe.note("edge_counts", counts)
    probe.note("each_acts_once", all(v == 1 for v in counts.values()))
    if getattr(probe.args, "skip_home", False):
        return
    probe.attended("Go to HOME (the test app is closed now); watch the screen for the next presses.")
    home = {}
    for name in HOME_INPUTS:
        play_checked(probe, press_script(name) if name != "HOME" else
                     [{"buttons": ["HOME"], "ms": HOLD_MS}, {"buttons": [], "ms": GAP_MS}])
        home[name] = probe.question(f"HOME: what did {name} do?")
    probe.note("home_effects", home)
    if probe.yes("Is the HOME cursor on the test app now (A on HOME relaunches it; only after yes)?"):
        play_checked(probe, press_script("A"))


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p01_basics", run, argv, deps, __doc__.splitlines()[0],
                       lambda p: p.add_argument("--skip-home", action="store_true"))


if __name__ == "__main__":
    raise SystemExit(main())
