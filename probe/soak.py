"""P0.9: the unattended soak runner (all in the test app).

Every ``ping_s`` a neutral-only script through the guard plus a GDB ``qSupported``; every ``read_s``
``g_frame``/``g_ms`` over ``m``; every ``shot_s`` one full screenshot macro with its recovery.  Every
failure is a *drop*, recorded with its host time and the last ``g_ms`` seen; an unattended menu left
open is not assumed to heal: the soak ends when ``max_shot_failures`` shots fail in a row, when a shot ends in
a state that needs the user (``must_stop``), or when ``g_frame`` stops advancing (the test app is gone and
something else is in front)
"""
from __future__ import annotations

from dataclasses import dataclass, field

PING_S = 5.0
READ_S = 30.0
SHOT_S = 300.0
MAX_SHOT_FAILURES = 3


@dataclass
class SoakReport:
    """What the soak saw."""

    pings: int = 0
    reads: int = 0
    shots: int = 0
    drops: list[dict] = field(default_factory=list)
    stopped_early: str | None = None


def run_soak(*, duration_s: float, guard, rsp, mem, macro, clock, ping_s: float = PING_S,
             read_s: float = READ_S, shot_s: float = SHOT_S, max_shot_failures: int = MAX_SHOT_FAILURES,
             should_stop=lambda: False) -> SoakReport:
    """Run for ``duration_s`` seconds of ``clock`` time; ``rsp`` is a connected, attached client."""
    report = SoakReport()
    start = clock.mono()
    due = {"ping": start + ping_s, "read": start + read_s, "shot": start + shot_s}
    last_ms: int | None = None
    last_frame: int | None = None
    shot_failures = 0

    def drop(kind: str, detail: str) -> None:
        report.drops.append({"kind": kind, "host_wall": clock.wall(), "t": round(clock.mono() - start, 3),
                             "last_g_ms": last_ms, "detail": detail})

    while clock.mono() - start < duration_s and not should_stop():
        name = min(due, key=due.get)
        clock.sleep(max(0.0, due[name] - clock.mono()))
        if clock.mono() - start >= duration_s:
            break
        if name == "ping":
            due["ping"] += ping_s
            report.pings += 1
            reply = guard.play([{"buttons": [], "ms": 17}])
            if not reply.ok:
                drop("guard_ping", str(reply.error))
            try:
                rsp.q_supported()
            except Exception as error:  # a stalled stub is exactly what the soak looks for
                drop("gdb_ping", repr(error))
        elif name == "read":
            due["read"] += read_s
            report.reads += 1
            try:
                frame, millis = mem.frame_and_ms()
            except Exception as error:
                drop("read", repr(error))
                continue
            if last_frame is not None and frame == last_frame:
                drop("frame_stalled", f"g_frame stayed {frame}")
                report.stopped_early = "frame_stalled: the test app is not running in front; stopping"
                break
            last_frame, last_ms = frame, millis
        else:
            due["shot"] += shot_s
            report.shots += 1
            result = macro.take(f"soak-{report.shots}")
            if result.ok:
                shot_failures = 0
            else:
                shot_failures += 1
                drop("shot", f"{result.status}: {result.note}")
                if result.must_stop:      # a menu left open, an unknown screen or the app gone: no more input
                    report.stopped_early = f"{result.status}: {result.note}"
                    break
                if shot_failures >= max_shot_failures:
                    report.stopped_early = f"{shot_failures} shots failed in a row"
                    break
    return report
