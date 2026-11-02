"""Lane H2: the fake app with a skewed, drifting clock, starved polls, wakes and a FREEZE of arbitrary length between
every check and its action (review 2 B1 point 5), and a stalling fake vFile (review 2 B2 point 3). Randomised
interleavings of status / counters / log / hush / reset / frame calls; the invariants of PLAN 7.1 are asserted after each.
``PROBE_FUZZ_N`` raises the run count (default 250; the plan's bar is 10^4)."""

from __future__ import annotations

import collections
import os
import random
import shutil
import tempfile
from pathlib import Path

import pytest

from tests.test_appprobe_service import Rig, classify
from threeds_mcp.appprobe.hush import HushWindows
from threeds_mcp.appprobe.service import files_deadline_s
from threeds_mcp.appprobe.transport_files import Effect, Timing
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio
RUNS = int(os.environ.get("PROBE_FUZZ_N", "250"))
FREEZES = (0.0, 0.0, 0.0, 0.2, 1.0, 3.0, 9.0, 25.0, 700.0)  # 700 s: far longer than any request's whole life (review m14)
STALL_STEPS = ("exists", "size", "get", "req_stat", "go_stat", "req_open", "go_open", "req_write", "go_write", "exists_folder")
ALLOWED = {
    "FAILED": {Reason.PROBE_NO_ANSWER, Reason.PROBE_NO_EYE, Reason.PROBE_BAD_ANSWER, Reason.DEADLINE, Reason.PROBE_NO_FRAME,
               Reason.PROBE_NAME_TAKEN, Reason.BAD_ARGUMENT, Reason.PROBE_CLOCK},  # the last three: a refusal AFTER a write (M1)
    "UNKNOWN": {Reason.PROBE_HELLO_UNANSWERED, Reason.PROBE_HUSH_UNREADABLE, Reason.PROBE_MARKER_UNSURE},
    "REFUSED": {Reason.PROBE_NAME_TAKEN, Reason.PROBE_CLOCK, Reason.BAD_ARGUMENT, Reason.PROBE_HUSHED},
}


STATS: collections.Counter[str] = collections.Counter()


class GateDeadline(Exception):
    """The emulated gate deadline struck while the verdict wait was running."""


async def one_run(seed: int, hush_dir: Path) -> None:
    rng = random.Random(seed)
    rate = 1.0 + rng.uniform(-150e-6, 150e-6)
    freezes = {step: rng.choice(FREEZES) for step in ("after_check", "before_rename", "before_hush_set", "before_reset")}

    def freeze(step: str) -> float:
        return freezes[step] if rng.random() < 0.5 else 0.0

    rig = Rig(
        params={"probe_frame_max_s": 120.0}, rate=rate, boot_t=1000.0 - rng.uniform(1.0, 5000.0), poll_s=rng.choice((0.1, 0.25, 0.5)),
        hush_dir=hush_dir, freeze=freeze, starve=rng.choice((0.0, 0.0, 0.3, 0.6)), rng=rng, is3d=rng.random() < 0.5,
    )  # fmt: skip
    for step in rng.sample(STALL_STEPS, rng.randint(0, 3)):
        rig.files.stalls[step] = rng.choice((0.1, 0.5, 1.5, 7.0, 12.0))  # 7 s and 12 s are past P = 5 s: the fake put ignores its cap (B1)
    rig.files.drop_marker_reply = rng.random() < 0.15
    begins: list[tuple[float, float, int]] = []  # (server time, until_wall, files-log length)
    real_begin = HushWindows.begin

    def begin(self, app, pid, nonce, until):  # noqa: ANN001
        begins.append((rig.world.t, until, len(rig.files.log)))
        return real_begin(self, app, pid, nonce, until)

    narrows: list[tuple[float, float]] = []
    real_narrow = HushWindows.narrow

    def narrow(self, app, pid, nonce, until):  # noqa: ANN001
        narrows.append((rig.world.t, until))
        return real_narrow(self, app, pid, nonce, until)

    HushWindows.begin, HushWindows.narrow = begin, narrow  # type: ignore[method-assign]
    verdict_early: list[str] = []
    real_sleep = rig.world.sleep
    try:
        for _ in range(rng.randint(3, 9)):
            rig.world.advance(rng.choice((0.0, 0.3, 2.0, 15.0)))
            if rng.random() < 0.1:
                rig.app.wake()
            if rig.hush.active("testapp") is not None and rng.random() < 0.9:
                rig.world.advance(700.0)  # outwait a hush window (the precheck would refuse otherwise)
            op = rng.choice(("status", "counters", "counters_reset", "log", "hush", "frame"))
            if rng.random() < 0.1:  # a request name that is already on the card: the first or a later request of this call finds it taken
                taken = rig.service.transport.session, rig.service.transport._seq + rng.choice((1, 2, 3))  # noqa: SLF001
                rig.sd.names[f"req-{taken[0]:08x}-{taken[1]:08x}.bin"] = b"x"
            rig.app.log_line(f"event {rng.randint(0, 99)}")
            cal = rig.cal
            timing = Timing.of(cal)
            cmd = {"status": 1, "counters": 1, "counters_reset": 1, "log": 1, "hush": 3, "frame": 2}[op]
            deadline = files_deadline_s(timing, cmd, frame_bytes=400 * 240 * 2, reset=op == "counters_reset")
            end = rig.world.t + deadline
            effect = Effect(lambda text: rig.pending.append(text), rig.pending.clear, lambda: end - rig.world.t)
            marks_before, marker_calls = len(rig.files.marker_calls), len(rig.files.marker_calls)
            log_before = len(rig.files.log)
            seconds = rng.randint(1, 20)
            coro = {
                "status": lambda: rig.service.status("testapp", effect),
                "counters": lambda: rig.service.counters("testapp", effect),
                "counters_reset": lambda: rig.service.counters("testapp", effect, reset_max=True),
                "log": lambda: rig.service.log("testapp", effect, max_lines=5),
                "hush": lambda: rig.service.hush("testapp", seconds, effect),
                "frame": lambda: rig.service.frame("testapp", effect, screen=rng.choice(("top", "bottom")), eye=rng.choice(("left", "right"))),
            }[op]()
            try:
                rig.service.precheck({"counters_reset": "counters"}.get(op, op), "testapp", **({"seconds": seconds} if op == "hush" else {"screen": "top"} if op == "frame" else {}))
            except Refused as refusal:  # a hush window is open or the frame is too slow: refused before any packet
                STATS[f"precheck:{refusal.reason.value}"] += 1
                coro.close()
                continue
            real_sleep = rig.world.sleep

            async def sleeper(seconds, real_sleep=real_sleep, end=end):  # noqa: ANN001
                await real_sleep(seconds)
                if rig.world.t > end and rig.pending:
                    raise GateDeadline

            rig.world.sleep = sleeper  # type: ignore[method-assign]
            try:
                kind, reason, exc = await classify(rig, coro)
            except GateDeadline:
                STATS["gate_deadline_mid_verdict"] += 1
                assert rig.pending, "a deadline inside the verdict must leave the pending-effect marking set"
                rig.pending.clear()
                continue
            finally:
                rig.world.sleep = real_sleep  # type: ignore[method-assign]
            STATS[f"{op}:{kind}:{reason.value if reason else ''}"] += 1
            assert not rig.pending, f"seed {seed}: the marking was left set after a {kind}"
            if kind != "OK":
                assert reason in ALLOWED[kind], f"seed {seed}: {kind} {reason}"
            if kind == "REFUSED":  # PLAN 7.1 (review M1): REFUSED means nothing that changes console state was sent in this call
                written = [(step, name) for step, name, _ in rig.files.log[log_before:] if step in ("req_open_sent", "go_open_sent")]
                assert not written, f"seed {seed}: REFUSED {reason} after {written}"
            if reason is Reason.PROBE_NO_ANSWER and len(rig.files.marker_calls) > marks_before:
                window = (5.0 if op == "frame" else 3.0) + 5.0 + timing.settle_ms / 1000
                if rig.world.t < rig.files.marker_calls[-1] + window:
                    verdict_early.append(f"seed {seed} {op}: FAILED at {rig.world.t:.2f} < t_go {rig.files.marker_calls[-1]:.2f} + {window:.2f}")
        rig.world.advance(120.0)  # everything late happens now
    finally:
        HushWindows.begin, HushWindows.narrow = real_begin, real_narrow  # type: ignore[method-assign]
        rig.world.sleep = real_sleep
    assert not verdict_early, verdict_early
    assert not rig.sd.violations, f"seed {seed}: {rig.sd.violations}"
    wall = lambda t: rig.world.wall_base + (t - 1000.0)  # noqa: E731
    # (1) no hush outside [t_check, hush_until): set after its check, over by its absolute end, whatever the freezes
    STATS["hush_set"] += len(rig.app.hush_spans)
    STATS["expired_at_app"] += rig.app.expired
    STATS["late_answers"] += sum(1 for _t, what in rig.app.effects if what.startswith("answer"))
    for t_check, set_t, end_t, arg in rig.app.hush_spans:
        assert set_t >= t_check - 1e-6, f"seed {seed}"
        assert end_t <= t_check + arg / rate + 0.01, f"seed {seed}: a hush outlived t_check + arg ({end_t:.2f} > {t_check:.2f} + {arg})"
    # (2) the window was on disk BEFORE the hush request's first byte, and was extended before its marker's first byte
    for _t, _until, index in begins:
        assert index >= len(rig.files.log) or rig.files.log[index][0] in ("req_stat", "go_stat"), f"seed {seed}: bytes went out before the window"
    # (3) the server's window covered every possible hush: replay begin / narrow, check each value that was live in a span
    events = sorted([("begin", t, u) for t, u, _ in begins] + [("narrow", t, u) for t, u in narrows], key=lambda e: e[1])
    for t_check, set_t, end_t, arg in rig.app.hush_spans:
        value, live = None, []
        for kind, t, until in events:
            if t > end_t:
                break
            if kind == "begin":
                value = until if value is None or value < wall(t) else max(value, until)
            elif value is not None:
                value = min(value, until)
            live.append((t, value))
        at_set = [v for t, v in live if t <= set_t]
        assert at_set and at_set[-1] is not None and at_set[-1] >= wall(end_t) - 1e-6, f"seed {seed}: no window over the hush at its start"
        assert all(v >= wall(end_t) - 1e-6 for t, v in live if set_t <= t <= end_t and v is not None), f"seed {seed}: a window narrowed below a live hush"
    # (4) a late reset only moves frame_us_max / max_epoch, and the next counters report the epoch
    rig.world.advance(3000.0)  # up to four 700 s freezes in a row may still be running
    rig.app.starve, rig.app.freeze = 0.0, lambda step: 0.0
    rig.files.stalls.clear()
    rig.files.drop_marker_reply = False
    for _attempt in range(3):  # a wake or a nonce the server missed costs one NO_ANSWER, then a hello resyncs
        kind, _reason, data = await classify(rig, rig.service.counters("testapp", Effect(lambda t: None, lambda: None, lambda: 1e9)))
        if kind == "OK":
            assert data["max_epoch"] == rig.app.max_epoch, f"seed {seed}"
            break
    else:
        pytest.fail(f"seed {seed}: the service never recovered")


async def test_fuzz_with_freezes_stalls_skew_and_drift():
    for seed in range(RUNS):
        folder = Path(tempfile.mkdtemp(prefix="hush-"))
        try:
            await one_run(seed, folder)
        finally:
            shutil.rmtree(folder, ignore_errors=True)
    kinds = {key.split(":")[1] for key in STATS if ":" in key}
    assert {"OK", "FAILED"} <= kinds and STATS["hush_set"] > 10 and STATS["expired_at_app"] > 0, "\n".join(f"{k}: {v}" for k, v in sorted(STATS.items()))
    print(dict(STATS))
