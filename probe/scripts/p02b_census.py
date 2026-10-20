"""P0.2b census (sitting 1 row 8): the full macro with the new combo, per context.

Test app: 10 shots, the gap before A swept here only.  HOME (unless dropped), then FBI contexts the user
navigates to by hand, 2 shots each.  A context stops at its FIRST changed screen and is never shot again.
Contexts that pass enter the allowed list.  With ``--cia`` and ``--lan-addr`` the install-prompt context
serves the test app's CIA and pushes the URL.  Usage:
``python -m probe.scripts.p02b_census [--contexts test_app,home,...] [--cia FILE --lan-addr IP]``.
"""
from __future__ import annotations

import dataclasses
import json

from probe import _b_api, fbipush, httpserve, runenv, shot
from probe.scripts import _common as c

GAP_SWEEP_MS = (50, 100, 150, 200, 300)
OUTSIDE_START_MAX_AGE_S = 1800.0     # the macro's own limit is an hour; the hand work in FBI takes a while
CONTEXTS = {
    "test_app": ("the test app in the foreground", 10),
    "home": ("HOME menu (you watch the screen)", 2),
    "fbi_main": ("FBI main menu", 2),
    "fbi_remote_install": ("FBI Remote Install list", 2),
    "fbi_receive_url": ("FBI Receive URL(s) view (its shots stay in the run folder)", 2),
    "fbi_install_prompt": ("FBI install prompt (the probe pushes the test app's URL; answer B by hand afterwards)", 2),
    "fbi_titles": ("FBI Titles list after it has loaded", 2),
    "fbi_launch_prompt": ("FBI launch prompt (answer B by hand afterwards)", 2),
}
# Phase 2 errata E18, run in sitting 2 only (never part of the default list, so sitting 1 is unchanged): the main
# menu with the cursor on the two items the install and launch walks shoot first.
EXTRA_CONTEXTS = {
    "fbi_main_remote_install": ("FBI main menu with the cursor on Remote Install (item 11)", 2),
    "fbi_main_titles": ("FBI main menu with the cursor on Titles (item 6)", 2),
}
ALL_CONTEXTS = {**CONTEXTS, **EXTRA_CONTEXTS}


def load_prior_census(probe: c.Probe, combo: str) -> dict:
    """Contexts an earlier run left in the run folder: a re-run adds to them, never erases them.  Entries
    taken with another combo (or recorded without one) are dropped: they say nothing about this one."""
    path = probe.run_dir / f"{probe.name}.json"
    prior = json.loads(path.read_text()).get("census", {}) if path.is_file() else {}
    return {name: entry for name, entry in prior.items() if entry.get("combo") == combo}


def run(probe: c.Probe) -> None:
    wanted = [x for x in probe.args.contexts.split(",") if x]
    unknown = [name for name in wanted if name not in ALL_CONTEXTS]
    if unknown:
        raise c.StopProbe(f"unknown context {unknown}; known: {', '.join(ALL_CONTEXTS)}")
    outside = [name for name in wanted if name != "test_app"]
    refusal = _b_api.validate_combo_for_outside(runenv.combo_from_config()) if outside else None
    if refusal:       # before any input: the combo in console.toml is not safe in FBI/HOME (remap declined?)
        raise c.StopProbe(f"combo {'+'.join(runenv.combo_from_config())} is unsafe outside the test app: "
                          f"{refusal}; remap it by hand first, or run with --contexts test_app")
    if outside:           # the macro refuses an old clock model outside the test app; fail now, not after the hand work
        age = c.clock_age_s(probe)      # no clock.json + the test app wanted: the script bootstraps a fresh one
        stale = age is not None and not -60 <= age <= OUTSIDE_START_MAX_AGE_S
        if stale or (age is None and "test_app" not in wanted):
            raise c.StopProbe("clock.json is missing or older than 30 minutes: run clock_refresh first "
                              "(it re-measures the clock and takes 3 test-app shots), then this census")
    census: dict = load_prior_census(probe, "+".join(runenv.combo_from_config()))
    probe.note("contexts_this_run", wanted)
    gdb = None
    if "test_app" in wanted:
        probe.attended("Launch the test app from HOME and leave it in the foreground, then continue.")
        gdb, vclient, mem, closed = c.open_app(probe)
    else:                  # only HOME/FBI contexts: the test app is not running, nothing to attach to
        vclient, mem, closed = probe.vfile_client(), c.AppMemory(None, {}), shot.human_closed_check(probe.question)
    base = c.make_macro(probe, vclient, mem, combo_inert=True, closed_check=closed)
    served = None
    detached = gdb is None
    confirmed = False
    clock_checked = False
    entry_info = {"combo": "+".join(base.cfg.combo), "clock_taken_utc": base.model.taken_utc}
    try:
        for name in wanted:
            description, shots = ALL_CONTEXTS[name]
            inert = name == "test_app"
            if not inert and not clock_checked:
                age = c.clock_age_s(probe)          # after the test-app shots and before the hand navigation
                if age is None or not -60 <= age <= OUTSIDE_START_MAX_AGE_S:
                    raise c.StopProbe("the clock model is older than 30 minutes: run clock_refresh first")
                clock_checked = True
            # outside the test app g_frame belongs to a suspended app: the closed check is a human one there
            if not inert and not confirmed:
                c.confirm_console_combo(probe, base.cfg.combo)
                confirmed = True
            if not inert and not detached:
                # the test app is closed to reach HOME/FBI: its memory is gone, detach before anything else
                probe.note("loss", mem.loss())
                gdb.detach()
                detached = True
            if inert:
                macro = base.with_config(dataclasses.replace(base.cfg, combo_inert=True))
            else:
                macro = base.with_config(dataclasses.replace(base.cfg, combo_inert=False),
                                         closed_check=shot.human_closed_check(probe.question),
                                         read_g_frame=None, read_last_shot=None)
            census.pop(name, None)      # an old pass must not survive a re-run that is interrupted
            probe.attended(f"Context {name}: go to {description}. Do not touch it afterwards.")
            if name == "fbi_install_prompt" and probe.args.cia:
                served = httpserve.serve_file(probe.args.cia, probe.args.lan_addr)
                fbipush.push(probe.host, served.url, port=probe.args.fbi_port, connect=probe.deps.connect)
                probe.attended("The URL was pushed. Confirm the 'Install from the received URL(s)?' prompt is showing.")
            rows = []
            for index in range(shots):
                if inert:
                    macro.cfg = dataclasses.replace(macro.cfg, gap_ms=GAP_SWEEP_MS[index % len(GAP_SWEEP_MS)])
                result = macro.take(f"{name}-{index + 1}")
                if result.must_stop:
                    census[name] = {**entry_info, "rows": rows, "stopped": result.status, "note": result.note}
                    raise c.StopProbe(f"{name}: {result.status}; tell the user")
                changed = probe.yes("Did the screen change (first change ends this context)?")
                b_reached = probe.yes("Did either B reach the screen (a visible effect of B)?")
                rows.append({"shot": result.status, "gap_ms": macro.cfg.gap_ms, "delay_ms": result.delay_ms,
                             "hold_ms": result.hold_ms, "recovered": result.recovered, "slider_up": result.slider_up,
                             "screen_changed": changed, "b_reached": b_reached})
                if changed:
                    break
            census[name] = {**entry_info, "rows": rows, "passes": not any(r["screen_changed"] or r["b_reached"] for r in rows)}
    finally:
        # saved on every path, a stop included: what was learned so far must reach the run folder, and a
        # context stays out of allowed_contexts unless it finished and passed
        probe.note("census", census)
        probe.note("allowed_contexts", [n for n in ALL_CONTEXTS if census.get(n, {}).get("passes")])
        base.save_calibration(probe.run_dir / c.CALIBRATION_FILE)
        if served is not None:
            probe.note("served_bytes", served.bytes_sent)
            served.close()
        if not detached:
            try:
                probe.note("loss", mem.loss())
                gdb.detach()
            except Exception as error:     # the app may be gone; the original error must not be masked
                probe.note("detach_error", repr(error))


def add_args(parser) -> None:
    parser.add_argument("--contexts", default=",".join(CONTEXTS))
    parser.add_argument("--fbi-port", type=int, default=fbipush.FBI_PORT)
    parser.add_argument("--cia", help="the test app's CIA to serve for the install-prompt context")
    parser.add_argument("--lan-addr", help="this machine's LAN address to bind the one-file server to")


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p02b_census", run, argv, deps, __doc__.splitlines()[0], add_args)


if __name__ == "__main__":
    raise SystemExit(main())
