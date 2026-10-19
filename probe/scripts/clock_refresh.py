"""Clock refresh (sitting 2 row 0): P0.3's clock bootstrap again, then 3 test-app shots with the full macro.

The macro outside the test app refuses a clock model older than an hour, so this runs first in every sitting
(``clock.json`` is rewritten with a fresh ``taken_utc``).  The shots use the combo in console.toml (the one
the console was remapped to) and add their delays to the run folder's calibration.  The test app must be
running in the foreground.  Usage: ``python -m probe.scripts.clock_refresh [--run-dir DIR]``.
"""
from __future__ import annotations

from probe.scripts import _common as c
from probe.scripts import p03_gdb_clock

SHOTS = 3


def run(probe: c.Probe) -> None:
    probe.attended("Launch the test app from HOME and leave it in the foreground, then continue.")
    p03_gdb_clock.run(probe)                    # writes clock.json (fresh taken_utc) and detaches
    for client in list(probe.clients):          # Luma allows one client per port: free them for open_app
        probe.release(client)
    c.confirm_console_combo(probe, c.runenv.combo_from_config())
    gdb, vclient, mem, closed = c.open_app(probe)
    macro = c.make_macro(probe, vclient, mem, combo_inert=True, closed_check=closed)
    rows = []
    try:
        for index in range(1, SHOTS + 1):
            result = macro.take(f"refresh-{index}")
            rows.append({"status": result.status, "delay_ms": result.delay_ms, "closed": result.closed,
                         "last_shot_match": result.last_shot_match})
            if result.must_stop:
                raise c.StopProbe(f"refresh shot {index}: {result.status}: {result.note}")
        probe.note("shots", rows)
        probe.note("loss", mem.require_no_loss())
    finally:
        macro.save_calibration(probe.run_dir / c.CALIBRATION_FILE)
        gdb.detach()
    probe.attended("Close the test app now (HOME, Close), then continue.")


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("clock_refresh", run, argv, deps, __doc__.splitlines()[0])


if __name__ == "__main__":
    raise SystemExit(main())
