"""P0.1b drill (sitting 1 row 5): what happens to a held input when things die.

1. Raw hold of R straight over UDP, ONLY while the guard is idle; self-ending after at most 10 s (the
   probe sends neutral itself).  The user tries the default combo and HOME meanwhile.  One neutral.
2. Through the guard, scripts that hold only R: the client is killed mid-script; the guard gets SIGTERM
   (the user runs the kill in the guard's terminal); the guard gets SIGKILL, then neutral is sent directly.
Usage: ``python -m probe.scripts.p01b_drill --host IP``.  (Internal: ``--child-hold-r`` plays the R hold.)
"""
from __future__ import annotations

import signal
import subprocess
import sys
from pathlib import Path
import threading

from probe import _b_api
from probe.scripts import _common as c

R_HOLD_SCRIPT = [{"buttons": ["R"], "ms": 2000}] * 5   # 10 s total, the script maximum
RAW_POLL_S = 0.1
KILL_AFTER_S = 1.5


def raw_hold(probe: c.Probe, button: str = "R") -> None:
    """Hold ``button`` over raw UDP until the user presses Enter or 10 s pass, then neutral."""
    if not probe.guard_idle():
        raise c.StopProbe("the guard is not idle: no raw hold while a script or tail is running")
    probe.note("raw_hold_lease_s", probe.deps.guard.status().get("lease_s"))   # raw UDP ignores the lease: record it
    address = (probe.host, probe.args.ir_port)
    clock = probe.deps.clock

    def terminate(signum, _frame):          # kill / closed terminal: end through the normal finally path
        raise KeyboardInterrupt(f"signal {signum} during the raw hold")

    old = {}
    if threading.current_thread() is threading.main_thread():
        for name in ("SIGTERM", "SIGHUP", "SIGTSTP"):   # a suspended terminal must not leave R held
            if hasattr(signal, name):
                old[getattr(signal, name)] = signal.signal(getattr(signal, name), terminate)
    probe.deps.say("    [Enter ends the hold early; it ends by itself after 10 s]")
    try:
        probe.deps.udp_send(_b_api.ir.build_packet([button]), address)
        started = clock.mono()
        # no reader thread: poll stdin, so nothing is left blocked on it to swallow the next answer
        while clock.mono() - started < c.RAW_HOLD_CAP_S:
            if probe.deps.key_ready(RAW_POLL_S):
                probe.deps.ask("")
                break
    finally:
        probe.deps.udp_send(_b_api.ir.neutral_packet(), address)   # exactly one neutral
        for number, handler in old.items():
            signal.signal(number, handler)


def spawn_child(probe: c.Probe):
    """The R-holding client as a separate process (so it can be killed)."""
    root = Path(__file__).resolve().parents[2]      # `-m probe...` must find the package whatever the caller's cwd
    return subprocess.Popen([sys.executable, "-m", "probe.scripts.p01b_drill", "--child-hold-r"], cwd=root)


def run(probe: c.Probe) -> None:
    probe.attended("The test app is in the foreground. Hands on the console: you will try the DEFAULT combo "
                   "and HOME while R is held.")
    raw_hold(probe)
    probe.note("raw_hold", {"combo_passed_while_held": probe.yes("Did the physical default combo pass while R was held?"),
                            "home_passed_while_held": probe.yes("Did the physical HOME pass while R was held?"),
                            "one_neutral_cleared_r": probe.yes("After the single neutral, is R released in the app?")})
    probe.send_neutral()
    probe.attended("Return to the test app (edges screen), then continue.")

    child = getattr(probe.deps, "spawn", None) or spawn_child
    proc = child(probe)
    probe.deps.clock.sleep(KILL_AFTER_S)
    proc.kill()
    probe.deps.clock.sleep(0.5)
    probe.note("client_killed", {"r_released": probe.yes("Client killed mid-script: is R released in the app?"),
                                 "guard_status": probe.deps.guard.status()})

    proc = child(probe)
    probe.attended("Within the next seconds run  kill -TERM <guard pid>  in the guard's terminal, then continue.")
    probe.note("guard_sigterm", {"r_released": probe.yes("After SIGTERM: is R released?")})
    proc.kill()
    probe.attended("Restart the guard (caffeinate -i ...) and re-grant a lease, then continue.")

    proc = child(probe)
    probe.attended("Within the next seconds run  kill -KILL <guard pid>  in the guard's terminal, then continue.")
    probe.note("guard_sigkill", {"r_stuck": probe.yes("After SIGKILL: is R still held (expected: yes)?")})
    proc.kill()
    probe.send_neutral()
    probe.note("after_direct_neutral", {"r_released": probe.yes("After the direct neutral: is R released?")})
    probe.attended("Restart the guard and re-grant the lease if later probes need it.")


def child_main() -> int:
    reply = _b_api.guard.play(R_HOLD_SCRIPT)   # dict steps need the adapter
    return 0 if reply.ok else 1


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if "--child-hold-r" in argv:
        return child_main()
    return c.run_probe("p01b_drill", run, argv, deps, __doc__.splitlines()[0])


if __name__ == "__main__":
    raise SystemExit(main())
