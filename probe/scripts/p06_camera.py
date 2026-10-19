"""P0.6 camera (sitting 1 row 10).  CAMERA CAPTURE IS A STUB: Phase 0 has no camera library.

Without ``--real`` it only writes a "stub" result.  With ``--real`` it records the device list from
``system_profiler SPCameraDataType`` and then asks the user for what no code here can measure yet: the
chosen mode and fps, whether both screens are in view, which app holds the grant, and the hand-labelled
menu open/closed classifier test (10 frames of each).  Usage: ``python -m probe.scripts.p06_camera [--real]``.
"""
from __future__ import annotations

from probe.scripts import _common as c

CLASSIFIER_FRAMES = 10


def run(probe: c.Probe) -> None:
    if not probe.args.real:
        probe.note("status", "stub: camera capture not implemented; rerun with --real for the device list")
        return
    probe.note("device_list", probe.deps.run_command(["system_profiler", "SPCameraDataType"]))
    probe.attended("Prop the console in view of the laptop camera, both screens visible.")
    probe.note("mode_and_fps", probe.question("Chosen mode and measured fps (type it):"))
    probe.note("both_screens_in_view", probe.yes("Are both screens in view?"))
    probe.note("grant_holder", probe.question("Which app holds the camera grant:"))
    verdicts = {}
    for state in ("open", "closed"):
        probe.attended(f"Put the Rosalina menu in the {state.upper()} state, then continue.")
        verdicts[state] = [probe.yes(f"Frame {i + 1}/{CLASSIFIER_FRAMES}: does the (manual) classifier say {state}?")
                           for i in range(CLASSIFIER_FRAMES)]
    probe.note("classifier_accuracy", {k: sum(v) / len(v) for k, v in verdicts.items()})
    probe.note("classifier_note", "manual labels; the automatic classifier is a Phase 1 item")


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p06_camera", run, argv, deps, __doc__.splitlines()[0],
                       lambda p: p.add_argument("--real", action="store_true"))


if __name__ == "__main__":
    raise SystemExit(main())
