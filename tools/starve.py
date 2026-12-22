#!/usr/bin/env python3
"""Run a command the way a loaded machine would: freeze it, and every fakeconsole below it, on random beats (SIGSTOP, SIGCONT).
It loads nothing, so it is fair to the other work on the Mac.

    python tools/starve.py --stop-ms 300 --run-ms 40 --seed 1 --timeout-s 300 -- python -m pytest -q tests/link/test_m6b_fix.py

Only processes this script started are signalled. The exit code is the command's (124 after the timeout)."""

from __future__ import annotations

import argparse
import os
import random
import signal
import subprocess
import sys
import threading
import time


def descendants(pid: int) -> list[int]:
    out = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True, check=False).stdout.split()
    found = [int(x) for x in out]
    return found + [below for child in found for below in descendants(child)]


def is_fake_console(pid: int) -> bool:
    out = subprocess.run(["ps", "-o", "comm=", "-p", str(pid)], capture_output=True, text=True, check=False).stdout.strip()
    return out.endswith("/fakeconsole")  # never the compiler that builds it: a frozen build only wastes time


def send(pid: int, sig: signal.Signals) -> bool:
    try:
        os.kill(pid, sig)
    except ProcessLookupError:
        return False
    return True


def beat(pid: int, stop_s: float, run_s: float, rng: random.Random, over: threading.Event) -> None:
    while not over.wait(run_s * rng.uniform(0.5, 1.5)):
        if not send(pid, signal.SIGSTOP):
            return
        over.wait(stop_s * rng.uniform(0.5, 1.5))
        if not send(pid, signal.SIGCONT):
            return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--stop-ms", type=float, default=300.0)
    parser.add_argument("--run-ms", type=float, default=40.0)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--timeout-s", type=float, default=300.0)
    parser.add_argument("command", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        parser.error("no command")
    rng, over = random.Random(args.seed), threading.Event()
    child = subprocess.Popen(command)
    beaten = {child.pid}
    threads = [threading.Thread(target=beat, args=(child.pid, args.stop_ms / 1e3, args.run_ms / 1e3, rng, over))]
    threads[0].start()
    end, code = time.monotonic() + args.timeout_s, 124
    try:
        while time.monotonic() < end:
            if child.poll() is not None:
                code = child.returncode
                break
            for pid in descendants(child.pid):
                if pid not in beaten and is_fake_console(pid):
                    beaten.add(pid)
                    threads.append(threading.Thread(target=beat, args=(pid, args.stop_ms / 1e3, args.run_ms / 1e3, rng, over)))
                    threads[-1].start()
            time.sleep(0.2)
    finally:
        over.set()
        for thread in threads:
            thread.join()
        if child.poll() is None:  # timed out or interrupted: nothing may stay frozen
            below = descendants(child.pid)
            child.kill()
            child.wait()
            for pid in below:
                send(pid, signal.SIGKILL)
    return code


if __name__ == "__main__":
    sys.exit(main())
