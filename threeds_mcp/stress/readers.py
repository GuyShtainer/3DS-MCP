"""The real readers of the stop rules (MULTI-CONSOLE 4.1, 4.4): ``sysctl`` and ``ps`` through an injectable ``run`` so a test feeds text.

``run(argv) -> str`` returns stdout ("" on any failure); the default runs the program with no shell. Nothing here reads a console."""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Callable

Run = Callable[[list[str]], str]


def system_run(argv: list[str]) -> str:
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, timeout=5, check=False)  # noqa: S603 - a fixed argv, no shell
    except (OSError, subprocess.SubprocessError):
        return ""
    return done.stdout


def load1(run: Run = system_run) -> float:
    """The 1-minute load average from ``sysctl -n vm.loadavg`` ("{ 1.23 2.34 3.45 }"); raises ``ValueError`` when unreadable."""
    numbers = re.findall(r"[0-9]+(?:\.[0-9]+)?", run(["sysctl", "-n", "vm.loadavg"]))
    if not numbers:
        raise ValueError("vm.loadavg is unreadable")
    return float(numbers[0])


def pressure_level(run: Run = system_run) -> int:
    """``kern.memorystatus_vm_pressure_level``: 1 normal, 2 warn, 4 critical. Unreadable is treated as critical (fail closed)."""
    try:
        return int(run(["sysctl", "-n", "kern.memorystatus_vm_pressure_level"]).strip())
    except ValueError:
        return 4


def swap_mb(run: Run = system_run) -> tuple[float, float]:
    """(used, free) in MB from ``sysctl -n vm.swapusage``; raises ``ValueError`` when unreadable."""
    text = run(["sysctl", "-n", "vm.swapusage"])
    used, free = re.search(r"used = ([0-9.]+)([MG])", text), re.search(r"free = ([0-9.]+)([MG])", text)
    if not used or not free:
        raise ValueError("vm.swapusage is unreadable")

    def mb(match: re.Match[str]) -> float:
        return float(match[1]) * (1024.0 if match[2] == "G" else 1.0)

    return mb(used), mb(free)


def rss_mb(pid: int, run: Run = system_run) -> float:
    """The resident size of ``pid`` in MB from ``ps -o rss= -p``; raises ``ValueError`` when unreadable."""
    return int(run(["ps", "-o", "rss=", "-p", str(pid)]).strip()) / 1024.0


def cores() -> int:
    return os.cpu_count() or 1
