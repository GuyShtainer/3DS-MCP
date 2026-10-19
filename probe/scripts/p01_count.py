"""P0.1 count (sitting 1 row 4; sitting 2 row 4's extra 200).

Phases: ``sweep`` = seeded sequences at hold/gap pairs 50/50, 100/100, 150/150 x 150 presses;
``final`` = 1000 presses at the best pair of the last sweep; ``post-soak`` = 200 presses after the soak.
The test app must be in the foreground.  After the presses the user closes the app so its logs flush; they
are read over vFile (only the bytes added since this phase began) and aligned to the expected sequence.
Loss, duplicate and reorder rates get the rule-of-three bound (zero events) or the Clopper-Pearson 95 %
upper bound.  Usage: ``python -m probe.scripts.p01_count --phase sweep [--presses 150]``.
"""
from __future__ import annotations

import json

from probe import analyze_edges as ae
from probe.scripts import _common as c

DEFAULT_PAIRS = ((50, 50), (100, 100), (150, 150))
PHASE_PRESSES = {"sweep": 150, "final": 1000, "post-soak": 200}
EDGES = f"{c.TEST_APP_DIR}/edges.csv"
FRAMES = f"{c.TEST_APP_DIR}/frames.csv"
FLUSH_WAIT_S = 1.2                                       # testapp main.c flushes the logs every 1000 ms


def parse_pairs(text: str) -> list[tuple[int, int]]:
    return [tuple(int(x) for x in part.split("/")) for part in text.split(",")]


def play_sequence(probe: c.Probe, presses: list[ae.Press], vfile=None, path: str = EDGES) -> None:
    """Play the presses chunk by chunk.  With ``vfile``, edges.csv is stat-ed after every chunk and the run
    stops when it did not grow: the test app is gone and the presses would go to HOME or another app."""
    size = c.file_size(vfile, path) if vfile is not None else 0
    for chunk in ae.chunk_sequence(presses):
        script = []
        for press in chunk:
            script += [{"buttons": [press.input], "ms": press.hold_ms}, {"buttons": [], "ms": press.gap_ms}]
        reply = probe.deps.guard.play(script)
        if not reply.ok:
            raise c.StopProbe(f"guard failed mid-sequence: {reply.error}")
        probe.deps.clock.sleep(FLUSH_WAIT_S if vfile is not None else 0.2)
        if vfile is not None:                 # the app flushes once a second: a short chunk
            now = c.file_size(vfile, path)                       # could otherwise look like no growth
            if now <= size:
                raise c.StopProbe("edges.csv stopped growing: the test app is not receiving the presses; stopped")
            size = now


def best_pair(report: dict) -> str:
    """Fewest events per press; ties go to the longer (safer) period."""
    def key(item):
        label, data = item
        hold, gap = (int(x) for x in label.split("/"))
        return (data["events"] / max(data["presses"], 1), -(hold + gap))
    return min(report["per_segment"].items(), key=key)[0]


def recorded_best_pair(probe: c.Probe) -> str:
    """The best pair on record in this run folder: the final count's, else the sweep's, else 100/100."""
    for name in ("p01_count-final.json", "p01_count-sweep.json"):
        path = probe.run_dir / name
        if path.is_file():
            return json.loads(path.read_text())["best_pair"]
    return "100/100"


def run(probe: c.Probe) -> None:
    args = probe.args
    presses_each = args.presses or PHASE_PRESSES[args.phase]
    if args.phase == "sweep":
        pairs = parse_pairs(args.pairs)
    elif args.pair and args.pair != "auto":
        pairs = parse_pairs(args.pair)
    else:
        pairs = parse_pairs(recorded_best_pair(probe))
    probe.note("pairs", pairs)
    probe.note("seed", args.seed)
    vclient = probe.vfile_client()
    baseline = c.file_size(vclient.vfile, EDGES)             # stat only: the running app holds both files open
    frames_baseline = c.file_size(vclient.vfile, FRAMES)
    probe.attended("The test app is in the foreground and nobody touches the console; continue to start.")
    expected, segments = [], []
    for index, (hold, gap) in enumerate(pairs):
        seq = ae.gen_sequence(args.seed + index, presses_each, hold, gap)
        play_sequence(probe, seq, vclient.vfile)
        expected += [p.input for p in seq]
        segments.append((f"{hold}/{gap}", len(seq)))
    probe.attended("Close the test app now (HOME, Close, or Start+Select held 1 s) so it flushes its logs; then continue.")
    rows = ae.parse_edges_csv(c.read_tail(vclient.vfile, EDGES, baseline))
    report = ae.summarize(expected, rows, segments)
    drops = ae.drop_seconds(c.read_tail(vclient.vfile, FRAMES, frames_baseline, header=True))
    report["app_drop_seconds"] = drops
    downs = [r for r in rows if r[3] == "down"]
    times = [downs[e["observed_index"]][0] if e["observed_index"] is not None and e["observed_index"] < len(downs)
             else -1 for e in report["events"]]
    report["event_in_app_drop_second"] = ae.mark_app_drops(times, drops)
    probe.note("report", report)
    probe.note("best_pair", best_pair(report) if len(pairs) > 1 else f"{pairs[0][0]}/{pairs[0][1]}")
    if args.phase == "post-soak":     # sitting 2 row 5 (vRun) needs the app closed: the probe starts it itself
        probe.attended("Leave the test app closed (P0.4 starts it with vRun next).")
    else:
        probe.attended("Relaunch the test app from HOME.")


def add_args(parser) -> None:
    parser.add_argument("--phase", choices=sorted(PHASE_PRESSES), default="sweep")
    parser.add_argument("--presses", type=int, help="presses per pair (default by phase)")
    parser.add_argument("--pairs", default="50/50,100/100,150/150", help="hold/gap ms pairs (sweep)")
    parser.add_argument("--pair", default="auto", help="hold/gap for final and post-soak, or auto")
    parser.add_argument("--seed", type=int, default=20261019)


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    phase = "sweep"
    if argv and "--phase" in argv:
        phase = argv[argv.index("--phase") + 1]
    return c.run_probe(f"p01_count-{phase}", run, argv, deps, __doc__.splitlines()[0], add_args)


if __name__ == "__main__":
    raise SystemExit(main())
