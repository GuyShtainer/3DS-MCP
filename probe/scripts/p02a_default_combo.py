"""P0.2a default combo (sitting 1 row 6): still the default combo, in the test app only.

Three shots: combo (120 ms) -> A -> fixed 3-s wait -> B held 500 ms -> 300 ms -> B.  After each the user
reads aloud the result screen's "converting" and "writing" times (they seed T).  g_shot gives each name;
edges.csv shows which combo keys and which B the app saw.  Usage: ``python -m probe.scripts.p02a_default_combo``.
"""
from __future__ import annotations

from probe import analyze_edges as ae
from probe import runenv, shot
from probe.scripts import _common as c

SHOTS = 3
EDGES = f"{c.TEST_APP_DIR}/edges.csv"


def run(probe: c.Probe) -> None:
    default = "+".join(runenv.DEFAULT_COMBO)
    probe.attended(f"The test app runs in the foreground, the Rosalina combo is still the default ({default}).")
    gdb, vclient, mem, closed = c.open_app(probe)
    baseline = c.file_size(vclient.vfile, EDGES)             # stat only: the running app holds the file open
    macro = c.make_macro(probe, vclient, mem, combo_inert=True, fixed_wait=True, closed_check=closed,
                          combo=runenv.DEFAULT_COMBO)      # the console still has the default: never console.toml
    lines = []
    for index in range(1, SHOTS + 1):
        readings: dict = {}

        def ask_times(_result, readings=readings) -> None:
            """Asked while the result screen is up, before any B is sent."""
            for _attempt in range(2):
                converting = probe.number("Result screen 'converting' ms (read aloud):")
                writing = probe.number("Result screen 'writing' ms:")
                readings.update(converting_ms=converting, writing_ms=writing)
                if all(v is not None and shot.SEED_MIN_MS <= v <= shot.SEED_MAX_MS for v in (converting, writing)):
                    return
                probe.deps.say("    readings must be numbers between 1 and 10000 ms; asking again")

        result = macro.take(f"default-combo-{index}", before_close=ask_times)
        if result.must_stop:
            raise c.StopProbe(f"shot {index}: {result.status}: {result.note}")
        if result.ok and all(readings.get(k) is not None and shot.SEED_MIN_MS <= readings[k] <= shot.SEED_MAX_MS
                             for k in ("converting_ms", "writing_ms")):
            macro.seed_result_lines(readings["converting_ms"], readings["writing_ms"])
        lines.append({**readings, "delay_ms": result.delay_ms, "closed": result.closed,
                      "last_shot_match": result.last_shot_match, "status": result.status})
    probe.note("shots", lines)
    probe.note("seeded_T_ms", c.shot.b_hold_ms(macro.max_convert_write_ms))
    macro.save_calibration(probe.run_dir / c.CALIBRATION_FILE)
    probe.note("loss", mem.loss())
    gdb.detach()
    probe.attended("Close the test app now so its logs are complete and released, then continue.")
    text = c.read_tail(vclient.vfile, EDGES, baseline)
    downs = ae.down_inputs(ae.parse_edges_csv(text))
    probe.note("keys_the_app_saw", {name: downs.count(name) for name in sorted(set(downs))})


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p02a_default_combo", run, argv, deps, __doc__.splitlines()[0])


if __name__ == "__main__":
    raise SystemExit(main())
