"""P0.9 soak (sitting 2 row 4): 30-60 min, all in the test app, the first 10 minutes attended.

Every 5 s a neutral-only script through the guard and a GDB qSupported; every 30 s g_frame/g_ms by ``m``;
every 5 min a shot with the full macro and its recovery.  Records every drop with host time and the last
g_ms.  Run ``p01_count --phase post-soak`` afterwards for the second loss rate.
Usage: ``python -m probe.scripts.p09_soak --minutes 45``.
"""
from __future__ import annotations

from dataclasses import asdict

from probe import soak
from probe.scripts import _common as c


def run(probe: c.Probe) -> None:
    probe.attended("Relaunch the test app. Stay near the console for the first 10 minutes.")
    gdb, vclient, mem, closed = c.open_app(probe)
    macro = c.make_macro(probe, vclient, mem, combo_inert=True, closed_check=closed)
    try:
        report = soak.run_soak(duration_s=probe.args.minutes * 60.0, guard=probe.deps.guard, rsp=gdb, mem=mem,
                               macro=macro, clock=probe.deps.clock, ping_s=probe.args.ping_s,
                               read_s=probe.args.read_s, shot_s=probe.args.shot_s)
        probe.note("soak", asdict(report))
        probe.note("loss", mem.require_no_loss())
        if report.stopped_early:
            raise c.StopProbe(f"soak stopped early: {report.stopped_early}")
    finally:
        macro.save_calibration(probe.run_dir / c.CALIBRATION_FILE)
        gdb.detach()


def add_args(parser) -> None:
    parser.add_argument("--minutes", type=float, default=30.0)
    parser.add_argument("--ping-s", type=float, default=soak.PING_S)
    parser.add_argument("--read-s", type=float, default=soak.READ_S)
    parser.add_argument("--shot-s", type=float, default=soak.SHOT_S)


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p09_soak", run, argv, deps, __doc__.splitlines()[0], add_args)


if __name__ == "__main__":
    raise SystemExit(main())
