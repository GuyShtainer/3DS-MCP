"""P0.2b census (sitting 1 row 8): the full macro with the new combo, per context.

Test app: 10 shots, the gap before A swept here only.  HOME (unless dropped), then FBI contexts the user
navigates to by hand, 2 shots each.  A context stops at its FIRST changed screen and is never shot again.
Contexts that pass enter the allowed list.  With ``--cia`` and ``--lan-addr`` the install-prompt context
serves the test app's CIA and pushes the URL.  Usage:
``python -m probe.scripts.p02b_census [--contexts test_app,home,...] [--cia FILE --lan-addr IP]``.
"""
from __future__ import annotations

import dataclasses

from probe import fbipush, httpserve, shot
from probe.scripts import _common as c

GAP_SWEEP_MS = (50, 100, 150, 200, 300)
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


def run(probe: c.Probe) -> None:
    wanted = [x for x in probe.args.contexts.split(",") if x]
    gdb, vclient, mem, closed = c.open_app(probe)
    base = c.make_macro(probe, vclient, mem, combo_inert=True, closed_check=closed)
    census: dict = {}
    served = None
    detached = False
    confirmed = False
    try:
        for name in wanted:
            description, shots = CONTEXTS[name]
            inert = name == "test_app"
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
                    census[name] = {"rows": rows, "stopped": result.status, "note": result.note}
                    raise c.StopProbe(f"{name}: {result.status}; tell the user")
                changed = probe.yes("Did the screen change (first change ends this context)?")
                b_reached = probe.yes("Did either B reach the screen (a visible effect of B)?")
                rows.append({"shot": result.status, "gap_ms": macro.cfg.gap_ms, "delay_ms": result.delay_ms,
                             "hold_ms": result.hold_ms, "recovered": result.recovered, "slider_up": result.slider_up,
                             "screen_changed": changed, "b_reached": b_reached})
                if changed:
                    break
            census[name] = {"rows": rows, "passes": not any(r["screen_changed"] or r["b_reached"] for r in rows)}
        probe.note("census", census)
        probe.note("allowed_contexts", [n for n, v in census.items() if v.get("passes")])
    finally:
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
