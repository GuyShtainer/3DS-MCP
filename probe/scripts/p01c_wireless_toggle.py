"""P0.1c wireless toggle (sitting 1 row 11), LAST.

Close the test app and ftpd and every host connection (guard idle).  On HOME, with the remote word
neutral and the user's hands on the console, the user turns wireless off and on in HOME settings.  Then
one HOME d-pad press (the user watching) and a GDB ``qSupported``.  If IR is dead the script prints the
by-hand ladder: read the InputRedirection entry in the Rosalina menu, close any dialog with B, B, reboot,
and NEVER press "Start" there.  Usage: ``python -m probe.scripts.p01c_wireless_toggle --host IP``.
"""
from __future__ import annotations

from probe.rsp import RspClient
from probe.scripts import _common as c


def run(probe: c.Probe) -> None:
    if not probe.guard_idle():
        raise c.StopProbe("guard not idle")
    probe.attended("Close the test app and ftpd; every host connection is closed by this script. Go to HOME.")
    probe.send_neutral()
    probe.attended("Hands on the console: turn wireless OFF and back ON in HOME settings, wait for reconnect.")
    reply = probe.deps.guard.play([{"buttons": ["DOWN"], "ms": 100}, {"buttons": [], "ms": 100}])
    probe.note("ir_play_ok", {"ok": reply.ok, "error": reply.error})
    probe.note("home_moved", probe.yes("Did the HOME cursor move down (one d-pad press from IR)?"))
    try:
        with RspClient(probe.host, probe.args.gdb_port, connect=probe.deps.connect) as client:
            probe.note("gdb_after_toggle", {"alive": True, "features": client.q_supported()})
    except Exception as error:
        probe.note("gdb_after_toggle", {"alive": False, "error": repr(error)})
    if not probe.results["home_moved"]:
        probe.deps.say("IR looks dead. By hand: open the Rosalina menu, READ the InputRedirection entry "
                       "(is it 'Start' while the patches are still on?), close any dialog with B, B, then "
                       "reboot. NEVER press 'Start' there.")
        probe.note("ir_menu_reading", probe.question("What does the InputRedirection entry read?"))


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p01c_wireless_toggle", run, argv, deps, __doc__.splitlines()[0])


if __name__ == "__main__":
    raise SystemExit(main())
