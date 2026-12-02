"""The audio compare of ``n3ds_emu_vs_hw`` (KIT-PORT-AMENDMENT A7): one cable clip from the console against one clip from the
emulator's own audio out, for the same recipe. Standard library only.

* Both clips go to mono and then to 10 ms RMS envelopes (``envelope``). The cross-correlation of the two envelopes gives the
  **offset** in ms and its peak coefficient (``offset_and_corr``). A positive offset means the console's sound comes later.
* The **drift** is read from the offsets of 1 s windows across the clip: each window looks for its own lag near the whole-clip
  offset, and a line fit of lag against time gives its slope in ppm (``fit_drift``). A positive drift means the console's
  sound is stretched (its lag grows through the clip). With 10 ms envelopes the drift shows only over about 2 min, so below
  ``MIN_DRIFT_SECONDS`` it is "not measured".
* The **level difference** is the per-window loudness of the console minus the emulator's, in dB, at the aligned lag.

What the drift is: it mixes the console's DAC clock, the clock of the Mac's audio input and the emulator's audio clock. It is
never the console's own drift, and the emulator's timing is not judged (R9). A coefficient under ``MIN_CORR`` is "audio
differs", with the weakest windows named.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from operator import mul

ENVELOPE_MS = 10.0
WINDOW_STEPS = 100  # one drift window: 1 s of 10 ms envelope steps
MAX_OFFSET_MS = 5000.0  # the whole-clip offset is searched this far each way
WINDOW_REACH_STEPS = 40  # a window looks this many steps (400 ms) each way of the whole-clip offset
MIN_DRIFT_SECONDS = 120.0  # below this the drift is "not measured" (6 ms over 30 s is under one envelope step)
MIN_DRIFT_WINDOWS = 20  # a line is fitted only from this many windows with a usable lag
MIN_CORR = 0.5  # a peak coefficient under this is "audio differs"
WINDOW_MIN_CORR = 0.5  # a window with a weaker peak is not used for the drift
QUIET_DB = -80.0  # a window quieter than this (either side) gives no level difference
FULL_SCALE = 32768.0
MAX_LISTED = 10
CLOCKS_NOTE = ("the drift mixes the console's DAC clock, the Mac's audio input clock and the emulator's audio clock; "
               "timing, not judged on the emulator")


class AudioCompareError(ValueError):
    """A clip could not be compared (no samples, a rate that is not positive)."""


@dataclass(frozen=True)
class WindowRead:
    """One 1 s window: its start (s), its own lag (ms), its peak coefficient and the level difference (dB, or None)."""

    start_s: float
    lag_ms: float | None
    corr: float
    level_diff_db: float | None


@dataclass(frozen=True)
class AudioCompare:
    """What the two clips measured. ``offset_ms`` and ``corr`` are None when a clip's envelope is flat (silence or one
    steady tone): nothing can be correlated."""

    seconds: float  # the shorter clip
    offset_ms: float | None
    corr: float
    drift_ppm: float | None
    drift_note: str
    level_diff_db: float | None
    differs: bool
    weak_windows_s: tuple[float, ...] = field(default_factory=tuple)
    windows: tuple[WindowRead, ...] = field(default_factory=tuple)


def to_mono(samples: Sequence[int], channels: int = 1) -> list[float]:
    """``samples`` (interleaved when ``channels`` > 1) averaged to one channel."""
    if channels < 1:
        raise AudioCompareError("channels must be 1 or more")
    if channels == 1:
        return [float(v) for v in samples]
    frames = len(samples) // channels
    lanes = [samples[c : frames * channels : channels] for c in range(channels)]
    return [sum(frame) / channels for frame in zip(*lanes)]


def envelope(samples: Sequence[float], rate: float, step_ms: float = ENVELOPE_MS) -> list[float]:
    """The RMS of each ``step_ms`` block of ``samples`` at ``rate`` Hz. Block edges are rounded from the exact time, so a rate
    such as 32728 Hz keeps its clock (a fixed whole-sample block would be off by hundreds of ppm)."""
    if rate <= 0 or not len(samples):
        raise AudioCompareError("the clip holds no samples or has no rate")
    per_block = rate * step_ms / 1000.0
    blocks = int(len(samples) / per_block)
    out: list[float] = []
    edge = 0
    for k in range(blocks):
        nxt = round((k + 1) * per_block)
        chunk = samples[edge:nxt]
        out.append(math.sqrt(sum(map(mul, chunk, chunk)) / max(1, len(chunk))))
        edge = nxt
    return out


def _centred(values: Sequence[float]) -> list[float]:
    mean = sum(values) / len(values)
    return [v - mean for v in values]


def _pearson(x: Sequence[float], y: Sequence[float]) -> float:
    """The Pearson coefficient of two equal-length lists; 0 when either is flat."""
    n = len(x)
    if n < 2:
        return 0.0
    mx, my = sum(x) / n, sum(y) / n
    xc = [v - mx for v in x]
    yc = [v - my for v in y]
    sxx, syy = sum(map(mul, xc, xc)), sum(map(mul, yc, yc))
    if sxx <= 1e-12 or syy <= 1e-12:
        return 0.0
    return sum(map(mul, xc, yc)) / math.sqrt(sxx * syy)


def _parabola(left: float, mid: float, right: float) -> float:
    """The offset (steps, -0.5 to 0.5) of the peak of the parabola through three equally spaced points."""
    denominator = left - 2.0 * mid + right
    return 0.0 if denominator == 0.0 else max(-0.5, min(0.5, 0.5 * (left - right) / denominator))


def offset_and_corr(reference: Sequence[float], other: Sequence[float], max_steps: int,
                    step_ms: float = ENVELOPE_MS) -> tuple[float | None, float]:
    """``(offset_ms, coefficient)``: the lag of ``other`` against ``reference`` (positive when ``other`` comes later) at the
    peak of their normalised cross-correlation, refined below one step by a parabola; ``(None, 0.0)`` when either envelope is
    flat. The coefficient is the Pearson coefficient of the overlap at the best whole-step lag."""
    a, b = _centred(reference), _centred(other)
    if not any(abs(v) > 1e-9 for v in a) or not any(abs(v) > 1e-9 for v in b):
        return None, 0.0
    pre_a = [0.0]
    pre_b = [0.0]
    for v in a:
        pre_a.append(pre_a[-1] + v * v)
    for v in b:
        pre_b.append(pre_b[-1] + v * v)

    def score(lag: int) -> float:
        lo, hi = max(0, -lag), min(len(a), len(b) - lag)  # a[i] pairs with b[i + lag] for i in [lo, hi)
        if hi - lo < max(10, WINDOW_STEPS // 5):
            return -1.0
        energy = (pre_a[hi] - pre_a[lo]) * (pre_b[hi + lag] - pre_b[lo + lag])
        if energy <= 1e-12:
            return 0.0
        return sum(map(mul, a[lo:hi], b[lo + lag : hi + lag])) / math.sqrt(energy)

    scores = {lag: score(lag) for lag in range(-max_steps, max_steps + 1)}
    best = max(scores, key=lambda lag: scores[lag])
    fine = best + (_parabola(scores[best - 1], scores[best], scores[best + 1]) if best - 1 in scores and best + 1 in scores else 0.0)
    lo, hi = max(0, -best), min(len(reference), len(other) - best)
    coefficient = _pearson(reference[lo:hi], other[lo + best : hi + best]) if hi > lo else 0.0
    return fine * step_ms, coefficient


def _window_lag(reference: Sequence[float], other: Sequence[float], start: int, centre: int, reach: int,
                step_ms: float) -> tuple[float | None, float]:
    """The lag (ms) and coefficient of one window of ``reference`` against ``other`` near ``centre`` steps; the lag is None when
    the best is at the edge of the reach or the window is flat."""
    piece = reference[start : start + WINDOW_STEPS]
    if len(piece) < WINDOW_STEPS:
        return None, 0.0
    scores: dict[int, float] = {}
    for lag in range(centre - reach, centre + reach + 1):
        lo = start + lag
        if lo < 0 or lo + WINDOW_STEPS > len(other):
            continue
        scores[lag] = _pearson(piece, other[lo : lo + WINDOW_STEPS])
    if not scores:
        return None, 0.0
    best = max(scores, key=lambda lag: scores[lag])
    if best in (centre - reach, centre + reach) or best - 1 not in scores or best + 1 not in scores:
        return None, scores[best]
    return (best + _parabola(scores[best - 1], scores[best], scores[best + 1])) * step_ms, scores[best]


def fit_drift(points: Sequence[tuple[float, float]]) -> tuple[float, float] | None:
    """``(ppm, start_lag_ms)``: the slope of lag (ms) against time (s) in ppm and the line's lag at time 0, by least squares
    with one pass that drops points more than three median absolute residuals (and at least one 10 ms step) off the line;
    None with fewer than ``MIN_DRIFT_WINDOWS`` points."""
    if len(points) < MIN_DRIFT_WINDOWS:
        return None

    def line(chosen: Sequence[tuple[float, float]]) -> tuple[float, float] | None:
        n = len(chosen)
        mt = sum(t for t, _ in chosen) / n
        ml = sum(v for _, v in chosen) / n
        stt = sum((t - mt) ** 2 for t, _ in chosen)
        if stt <= 0:
            return None
        slope = sum((t - mt) * (v - ml) for t, v in chosen) / stt
        return slope, ml - slope * mt

    first = line(points)
    if first is None:
        return None
    residuals = sorted(abs(v - (first[0] * t + first[1])) for t, v in points)
    cut = max(3.0 * residuals[len(residuals) // 2], ENVELOPE_MS)
    kept = [(t, v) for t, v in points if abs(v - (first[0] * t + first[1])) <= cut]
    second = line(kept) if len(kept) >= MIN_DRIFT_WINDOWS else None
    return None if second is None else (second[0] * 1000.0, second[1])  # ms per s is 1000 ppm


def _level_db(env: Sequence[float]) -> float:
    rms = math.sqrt(sum(v * v for v in env) / len(env)) / FULL_SCALE if env else 0.0
    return 20.0 * math.log10(rms) if rms > 1e-9 else -200.0


def compare_audio(console: Sequence[float], console_rate: float, emulator: Sequence[float], emulator_rate: float,
                  *, max_offset_ms: float = MAX_OFFSET_MS) -> AudioCompare:
    """Compare a console clip with an emulator clip (both mono: see ``to_mono``; rates may differ). The offset is the console's
    against the emulator's (positive: the console is later; with a drift fitted, its lag at the start of the clip); the drift is the slope of the windows' lags (positive: the console's
    sound is stretched); the level difference is the console's loudness minus the emulator's, in dB, averaged over the windows
    that are loud on both sides. Raises ``AudioCompareError`` for an empty clip."""
    env_emu = envelope(emulator, emulator_rate)
    env_con = envelope(console, console_rate)
    seconds = min(len(env_emu), len(env_con)) * ENVELOPE_MS / 1000.0
    offset, corr = offset_and_corr(env_emu, env_con, int(max_offset_ms / ENVELOPE_MS))
    if offset is None:
        return AudioCompare(seconds, None, 0.0, None, "not measured: a clip's envelope is flat (silence or one steady tone)",
                            None, True)
    centre = round(offset / ENVELOPE_MS)
    reads: list[WindowRead] = []
    points: list[tuple[float, float]] = []
    for start in range(0, len(env_emu) - WINDOW_STEPS + 1, WINDOW_STEPS):
        lag_ms, window_corr = _window_lag(env_emu, env_con, start, centre, WINDOW_REACH_STEPS, ENVELOPE_MS)
        lo = start + centre
        diff: float | None = None
        if 0 <= lo and lo + WINDOW_STEPS <= len(env_con):
            loud_emu, loud_con = _level_db(env_emu[start : start + WINDOW_STEPS]), _level_db(env_con[lo : lo + WINDOW_STEPS])
            if loud_emu > QUIET_DB and loud_con > QUIET_DB:
                diff = loud_con - loud_emu
        reads.append(WindowRead(start * ENVELOPE_MS / 1000.0, lag_ms, window_corr, diff))
        if lag_ms is not None and window_corr >= WINDOW_MIN_CORR:
            points.append((start * ENVELOPE_MS / 1000.0 + WINDOW_STEPS * ENVELOPE_MS / 2000.0, lag_ms))
    diffs = [r.level_diff_db for r in reads if r.level_diff_db is not None]
    level = sum(diffs) / len(diffs) if diffs else None
    if seconds < MIN_DRIFT_SECONDS:
        drift, note = None, f"not measured: the clips are {seconds:.0f} s, the drift needs {MIN_DRIFT_SECONDS:.0f} s or more"
    else:
        fitted = fit_drift(points)
        if fitted is not None:
            drift, offset = fitted[0], fitted[1]  # the offset is then the lag at the start of the clip, not its average
        else:
            drift = None
        note = CLOCKS_NOTE if drift is not None else f"not measured: only {len(points)} windows had a usable lag"
    differs = corr < MIN_CORR
    weak = tuple(r.start_s for r in reads if r.corr < MIN_CORR)[:MAX_LISTED] if differs else ()
    return AudioCompare(seconds, offset, corr, drift, note, level, differs, weak, tuple(reads))


def as_data(result: AudioCompare) -> dict[str, object]:
    """The reply keys of ``n3ds_emu_vs_hw`` with ``audio=True``: numbers and short notes only."""
    data: dict[str, object] = {
        "audio_offset_ms": None if result.offset_ms is None else round(result.offset_ms, 1),
        "audio_corr": round(result.corr, 3),
        "audio_drift_ppm": None if result.drift_ppm is None else round(result.drift_ppm, 0),
        "audio_drift_note": result.drift_note,
        "audio_level_diff_db": None if result.level_diff_db is None else round(result.level_diff_db, 1),
        "audio_differs": result.differs,
    }
    if result.differs:
        data["audio_weak_windows_s"] = ";".join(f"{s:g}" for s in result.weak_windows_s)
    return data


def describe(result: AudioCompare) -> str:
    """One line for the reply text."""
    if result.differs:
        where = f" (weakest windows at s {';'.join(f'{s:g}' for s in result.weak_windows_s)})" if result.weak_windows_s else ""
        return f"audio differs: envelope coefficient {result.corr:.2f} is under {MIN_CORR:g}{where}"
    drift = f"{result.drift_ppm:.0f} ppm ({result.drift_note})" if result.drift_ppm is not None else f"drift {result.drift_note}"
    level = f", level {result.level_diff_db:+.1f} dB" if result.level_diff_db is not None else ""
    return f"audio offset {result.offset_ms:+.1f} ms (console later when positive), coefficient {result.corr:.2f}, {drift}{level}"


__all__ = ["AudioCompare", "AudioCompareError", "WindowRead", "as_data", "compare_audio", "describe", "envelope", "fit_drift",
           "offset_and_corr", "to_mono"]
