"""P0.4 vRun and k (sitting 2 row 5).

The test app was closed by P0.8's HOME-close path.  On a FRESH connection: confirm via osdata that it is
gone, ``vRun`` it with media type SD and ``c``; pass = g_frame advances.  Then ``k``; pass = osdata no
longer lists it and one HOME press shows HOME.  The probe never retries vRun.
Usage: ``python -m probe.scripts.p04_vrun --host IP --sym g_frame=0x... [--title-id HEX16]``.
"""
from __future__ import annotations

from probe.scripts import _common as c

TEST_APP_TITLE_ID = "000400000F3DE700"   # unique id 0xF3DE7 of docs/phase0/PLAN.md section 3.2
SETTLE_S = 1.0


def run(probe: c.Probe) -> None:
    if probe.args.title_id.upper() != TEST_APP_TITLE_ID and not probe.args.allow_other_title:
        raise c.StopProbe("vRun only for the test app's title id (pass --allow-other-title to override)")
    table = probe.symbols()
    probe.attended("Confirm the test app is closed (via HOME > Close), then continue.")
    client = probe.rsp()
    client.q_supported()
    client.start_no_ack()
    client.enable_extended()
    if any(name == c.TEST_APP_NAME for _, name in client.processes()):
        raise c.StopProbe("the test app is still listed by osdata")
    probe.note("gone_before", True)
    stop = client.v_run(probe.args.title_id)
    probe.note("vrun_reply", stop.decode(errors="replace"))
    if stop.startswith(b"E"):
        raise c.StopProbe(f"vRun was refused ({stop.decode(errors='replace')}); not retried, no c or k sent")
    client.cont()
    probe.deps.clock.sleep(SETTLE_S)
    mem = c.AppMemory(client, table)
    try:
        first = mem.g_frame()
        probe.deps.clock.sleep(SETTLE_S)
        probe.note("g_frame_advances", mem.g_frame() != first)
    except Exception as error:
        probe.note("g_frame_advances", f"unreadable: {error!r}")
    probe.note("kill_reply", client.kill().decode(errors="replace"))
    probe.deps.clock.sleep(SETTLE_S)
    probe.note("gone_after_k", all(name != c.TEST_APP_NAME for _, name in client.processes()))
    reply = probe.deps.guard.play([{"buttons": ["HOME"], "ms": 100}, {"buttons": [], "ms": 100}])
    probe.note("home_press_ok", reply.ok)
    probe.note("home_shows_home", probe.yes("After one HOME press: does the HOME menu show?"))
    probe.attended("Relaunch the test app from HOME (or reboot). The probe does not retry vRun.")


def _add_args(parser) -> None:
    parser.add_argument("--title-id", default=TEST_APP_TITLE_ID)
    parser.add_argument("--allow-other-title", action="store_true")


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p04_vrun", run, argv, deps, __doc__.splitlines()[0],
                       _add_args)


if __name__ == "__main__":
    raise SystemExit(main())
