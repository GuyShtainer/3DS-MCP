"""The audio compare of ``n3ds_emu_vs_hw`` (KIT-PORT-AMENDMENT A7): one cable clip from the console against one clip from the
emulator's own audio out, for the same recipe. Standard library only.

* Both clips go to mono and then to 10 ms RMS envelopes (``envelope``). The cross-correlation of the two envelopes gives the
  **offset** in ms and its peak coefficient (``offset_and_corr``). A positive offset means the console's sound comes later, so a console clip that starts late
  reads negative.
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

import array
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from operator import mul

ENVELOPE_MS = 10.0
WINDOW_STEPS = 100  # one drift window: 1 s of 10 ms envelope steps
MAX_OFFSET_MS = 5000.0  # a periodic rival of the best offset farther than this is "ambiguous" (the tie rule's reach)
COARSE_EARLY_S = 10.0  # B1: the coarse pass reads a console clip that starts up to this long before the step's start ...
COARSE_LATE_S = 60.0  # ... and up to this long after it (launch and listing cost console wall time, never emulator frames)
COARSE_MS = 100.0  # B1: the first offset pass runs on 100 ms envelopes over every lag that overlaps at least half of the shorter clip
COARSE_MIN_OVERLAP = 0.5
FINE_REACH_STEPS = 30  # B1: the 10 ms pass looks this many steps (300 ms) each way of the coarse lag
TARGET_RATE = 16000  # a clip is decimated to about this rate before the analysis (the envelope needs no more)
WINDOW_REACH_STEPS = 40  # a window looks this many steps (400 ms) each way of the whole-clip offset
MIN_DRIFT_SECONDS = 120.0  # below this the drift is "not measured" (6 ms over 30 s is under one envelope step)
MIN_DRIFT_WINDOWS = 20  # a line is fitted only from this many windows with a usable lag
MIN_CORR = 0.5  # a peak coefficient under this is "audio differs"
WINDOW_MIN_CORR = 0.5  # a window with a weaker peak is not used for the drift
QUIET_DB = -80.0  # a window quieter than this (either side) gives no level difference
FULL_SCALE = 32768.0
MAX_LISTED = 10
PEAK_TIE = 0.05  # a second peak this close to the best (outside the window reach) makes the offset ambiguous
SILENT_DB = -80.0  # a clip whose RMS is under this is silent (a cable not plugged in, a denied input)
CLOCKS_NOTE = ("the drift mixes the console's DAC clock, the Mac's audio input clock and the emulator's audio clock; "
               "timing, not judged on the emulator")
LINK_CLOCKS_NOTE = ("a link clip is sample-exact to the DSP's clock within each segment, so the drift compares the console's DSP clock "
                    "with the emulator's sample count; timing, not judged on the emulator")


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
    unmeasured: str = ""  # S1: why no offset was measured although the clips are not flat (edge peak, periodic audio)


def to_mono(samples: Sequence[int], channels: int = 1) -> Sequence[float]:
    """``samples`` (interleaved when ``channels`` > 1) averaged to one channel, as a compact array of doubles (a 300 s stereo
    clip at 32 kHz would be 600 MB as a list of floats)."""
    if channels < 1:
        raise AudioCompareError("channels must be 1 or more")
    if channels == 1:
        return array.array("d", samples)
    frames = len(samples) // channels
    lanes = [samples[c : frames * channels : channels] for c in range(channels)]
    return array.array("d", (sum(frame) / channels for frame in zip(*lanes)))


def is_silent(samples: Sequence[float]) -> bool:
    """True when the clip's RMS is under ``SILENT_DB`` of full scale (N1: a silent console clip is not a compare)."""
    if not len(samples):
        return True
    rms = math.sqrt(sum(map(mul, samples, samples)) / len(samples)) / FULL_SCALE
    return rms < 10 ** (SILENT_DB / 20.0)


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


def offset_search(reference: Sequence[float], other: Sequence[float], max_steps: int, step_ms: float = ENVELOPE_MS,
                  centre: int = 0) -> tuple[float | None, float, str]:
    """``(offset_ms, coefficient, why)``: the lag of ``other`` against ``reference`` (positive when ``other`` comes later) at the
    peak of their normalised cross-correlation, refined below one step by a parabola. The coefficient is the Pearson coefficient
    of the overlap at the best whole-step lag. ``offset_ms`` is None, with ``why``, when either envelope is flat, when the best lag
    is at the edge of the search (S1: the true lag may lie beyond it) or when a second peak outside ``WINDOW_REACH_STEPS`` is
    within ``PEAK_TIE`` of the best (periodic audio: one loop away looks as good). Lags run ``centre`` +- ``max_steps`` (steps)."""
    a, b = _centred(reference), _centred(other)
    if not any(abs(v) > 1e-9 for v in a) or not any(abs(v) > 1e-9 for v in b):
        return None, 0.0, "a clip's envelope is flat (silence or one steady tone)"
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

    scores = {lag: score(lag) for lag in range(centre - max_steps, centre + max_steps + 1)}
    best = max(scores, key=lambda lag: scores[lag])
    lo, hi = max(0, -best), min(len(reference), len(other) - best)
    coefficient = _pearson(reference[lo:hi], other[lo + best : hi + best]) if hi > lo else 0.0
    at_edge = abs(best - centre) >= max_steps
    if coefficient < MIN_CORR:  # no good match anywhere: that is "audio differs", never a number at the edge of the search (S1)
        return (None if at_edge else _fine(best, scores, step_ms)), coefficient, ""
    if at_edge:
        return None, coefficient, f"the best lag is at the edge of the {max_steps * step_ms / 1000:g} s search: the clips do not cover the same span"
    rivals = [lag for lag, value in scores.items()
              if abs(lag - best) > WINDOW_REACH_STEPS and value >= scores[best] - PEAK_TIE
              and value >= scores.get(lag - 1, -2.0) and value >= scores.get(lag + 1, -2.0)]
    if rivals:
        other_lag = min(rivals, key=lambda lag: abs(lag - best))
        return None, coefficient, f"ambiguous (periodic audio): lags {best * step_ms:g} ms and {other_lag * step_ms:g} ms fit alike"
    return _fine(best, scores, step_ms), coefficient, ""


def coarse_search(reference: Sequence[float], other: Sequence[float], step_ms: float = COARSE_MS, origin_s: float | None = None,
                  ) -> tuple[int | None, float, str]:
    """B1: ``(lag_steps, score, why)`` of ``other`` against ``reference`` over every lag whose overlap is at least half of the shorter
    envelope (so a clip that starts tens of seconds later than the emulator's window is found). ``lag_steps`` is None, with ``why``, when
    an envelope is flat, when the best lag is the last one that overlaps enough (the true lag may lie beyond) or when a second peak
    farther than ``MAX_OFFSET_MS`` is within ``PEAK_TIE`` of the best (periodic audio). With ``origin_s`` (where in ``reference`` the step
    starts) only the lags where the other clip starts between ``COARSE_EARLY_S`` before and ``COARSE_LATE_S`` after the step are searched,
    and the lags in ``why`` are offsets from the step's start; without it every lag with half overlap is searched."""
    a, b = _centred(reference), _centred(other)
    if not any(abs(v) > 1e-9 for v in a) or not any(abs(v) > 1e-9 for v in b):
        return None, 0.0, "a clip's envelope is flat (silence or one steady tone)"
    pre_a, pre_b = [0.0], [0.0]
    for v in a:
        pre_a.append(pre_a[-1] + v * v)
    for v in b:
        pre_b.append(pre_b[-1] + v * v)
    least = max(10, math.ceil(COARSE_MIN_OVERLAP * min(len(a), len(b))))

    def score(lag: int) -> float | None:
        lo, hi = max(0, -lag), min(len(a), len(b) - lag)
        if hi - lo < least:
            return None
        energy = (pre_a[hi] - pre_a[lo]) * (pre_b[hi + lag] - pre_b[lo + lag])
        return 0.0 if energy <= 1e-12 else sum(map(mul, a[lo:hi], b[lo + lag : hi + lag])) / math.sqrt(energy)

    first, last = -(len(a) - least), len(b) - least
    shift = 0.0 if origin_s is None else origin_s * 1000.0 / step_ms  # the raw lag of "the clips start together at the step"
    if origin_s is not None:  # an offset of -d is a console clip starting d late: raw lag = offset - origin
        first = max(first, math.ceil(-COARSE_LATE_S * 1000.0 / step_ms - shift))
        last = min(last, math.floor(COARSE_EARLY_S * 1000.0 / step_ms - shift))
    scores = {lag: v for lag in range(first, last + 1) if (v := score(lag)) is not None}
    if not scores:
        return None, 0.0, "the clips are too short to compare"
    best = max(scores, key=lambda lag: (round(scores[lag], 9), -abs(lag)))  # equal scores (a looped clip): the smallest lag
    if best - 1 not in scores or best + 1 not in scores:
        return None, scores[best], "the best lag is at the edge of the span where the clips overlap by half: the clips do not cover the same span"
    reach = int(MAX_OFFSET_MS / step_ms)
    rivals = [lag for lag, value in scores.items()
              if abs(lag - best) > reach and value >= scores[best] - PEAK_TIE
              and value >= scores.get(lag - 1, -2.0) and value >= scores.get(lag + 1, -2.0)]
    if rivals and scores[best] >= MIN_CORR:
        other_lag = min(rivals, key=lambda lag: abs(lag - best))
        return None, scores[best], f"ambiguous (periodic audio): lags {(best + shift) * step_ms:g} ms and {(other_lag + shift) * step_ms:g} ms fit alike"
    return best, scores[best], ""


def decimate(samples: Sequence[float], rate: float, target: float = TARGET_RATE) -> tuple[Sequence[float], float]:
    """New 2: ``samples`` averaged in blocks of ``rate // target`` (1 = untouched), as a compact array, and the new rate."""
    k = int(rate // target)
    if k < 2:
        return samples, rate
    blocks = len(samples) // k
    lanes = [samples[c : blocks * k : k] for c in range(k)]
    return array.array("d", (sum(vals) / k for vals in zip(*lanes))), rate / k


def _fine(best: int, scores: dict[int, float], step_ms: float) -> float:
    fine = best + (_parabola(scores[best - 1], scores[best], scores[best + 1]) if best - 1 in scores and best + 1 in scores else 0.0)
    return fine * step_ms


def offset_and_corr(reference: Sequence[float], other: Sequence[float], max_steps: int,
                    step_ms: float = ENVELOPE_MS) -> tuple[float | None, float]:
    """``offset_search`` without the reason: ``(offset_ms or None, coefficient)``."""
    offset, coefficient, _why = offset_search(reference, other, max_steps, step_ms)
    return offset, coefficient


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
                  *, origin_s: float = 0.0, link: bool = False) -> AudioCompare:
    """Compare a console clip with an emulator clip (both mono: see ``to_mono``; rates may differ). The offset is the console's
    against the emulator's (positive: the console is later, so a console clip that starts late reads negative; with a drift fitted, its lag at the start of the clip); the drift is the slope of the windows' lags (positive: the console's
    sound is stretched); the level difference is the console's loudness minus the emulator's, in dB, averaged over the windows
    that are loud on both sides. Raises ``AudioCompareError`` for an empty clip.

    B1: the offset is found in two passes: a coarse one (100 ms envelopes, every lag that overlaps at least half of the shorter clip) and
    then the 10 ms pass within ``FINE_REACH_STEPS`` of it. The emulator clip may therefore hold margin audio either side of the step's span;
    ``origin_s`` is where in the emulator clip the step starts, and the offset is reported against that moment. With ``link`` (a clip
    pulled over the link, 16,364 Hz) the drift note names the DSP clock instead of the cable's three clocks (SW-2c)."""
    env_emu = envelope(emulator, emulator_rate)
    env_con = envelope(console, console_rate)
    seconds = min(len(env_emu), len(env_con)) * ENVELOPE_MS / 1000.0
    coarse, coarse_score, why = coarse_search(envelope(emulator, emulator_rate, COARSE_MS), envelope(console, console_rate, COARSE_MS),
                                           origin_s=origin_s)
    if coarse is None and why.startswith("a clip's envelope is flat"):
        return AudioCompare(seconds, None, 0.0, None, f"not measured: {why}", None, True)
    if coarse is None:
        if coarse_score < MIN_CORR:  # no good match anywhere: "audio differs", never an offset
            return AudioCompare(seconds, None, coarse_score, None, "not measured: the audio differs", None, True)
        return AudioCompare(seconds, None, coarse_score, None, f"not measured: {why}", None, False, unmeasured=why)  # S1: never a number
    offset, corr, why = offset_search(env_emu, env_con, FINE_REACH_STEPS, ENVELOPE_MS, round(coarse * COARSE_MS / ENVELOPE_MS))
    if offset is None and not why:  # a weak match at the edge of the fine pass: differs, no number (S1)
        return AudioCompare(seconds, None, corr, None, "not measured: the audio differs", None, True)
    if offset is None:  # S1: never a number, never "differs False" as if it were measured
        return AudioCompare(seconds, None, corr, None, f"not measured: {why}", None, False, unmeasured=why)
    centre = round(offset / ENVELOPE_MS)
    reads: list[WindowRead] = []
    points: list[tuple[float, float]] = []
    for start in range(0, len(env_emu) - WINDOW_STEPS + 1, WINDOW_STEPS):
        lag_ms, window_corr = _window_lag(env_emu, env_con, start, centre, WINDOW_REACH_STEPS, ENVELOPE_MS)
        lo = start + centre
        if lo < 0 or lo + WINDOW_STEPS > len(env_con):  # B1: margin audio the console clip does not reach is not a window of the compare
            continue
        diff: float | None = None
        loud_emu, loud_con = _level_db(env_emu[start : start + WINDOW_STEPS]), _level_db(env_con[lo : lo + WINDOW_STEPS])
        if loud_emu > QUIET_DB and loud_con > QUIET_DB:
            diff = loud_con - loud_emu
        reads.append(WindowRead(start * ENVELOPE_MS / 1000.0 - origin_s, lag_ms, window_corr, diff))
        if lag_ms is not None and window_corr >= WINDOW_MIN_CORR:
            points.append((start * ENVELOPE_MS / 1000.0 + WINDOW_STEPS * ENVELOPE_MS / 2000.0, lag_ms))
    diffs = [r.level_diff_db for r in reads if r.level_diff_db is not None]
    level = sum(diffs) / len(diffs) if diffs else None
    if seconds < MIN_DRIFT_SECONDS:
        drift, note = None, f"not measured: the clips are {seconds:.0f} s, the drift needs {MIN_DRIFT_SECONDS:.0f} s or more"
    else:
        fitted = fit_drift(points)
        if fitted is not None:
            drift, offset = fitted[0], fitted[1] + fitted[0] / 1000.0 * origin_s  # the offset is then the lag at the step's start, not its average
        else:
            drift = None
        note = (LINK_CLOCKS_NOTE if link else CLOCKS_NOTE) if drift is not None else f"not measured: only {len(points)} windows had a usable lag"
    offset += origin_s * 1000.0  # the lag against the emulator's window, moved to the step's own start
    differs = corr < MIN_CORR
    if differs:  # a weak match has no offset and no drift: any number there would be noise
        offset, drift, note = None, None, "not measured: the audio differs"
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
    if result.unmeasured:
        data["audio_unmeasured"] = result.unmeasured
    if result.differs:
        data["audio_weak_windows_s"] = ";".join(f"{s:g}" for s in result.weak_windows_s)
    return data


def describe(result: AudioCompare) -> str:
    """One line for the reply text."""
    if result.unmeasured:
        return f"audio offset not measured: {result.unmeasured}"
    if result.differs:
        where = f" (weakest windows at s {';'.join(f'{s:g}' for s in result.weak_windows_s)})" if result.weak_windows_s else ""
        return f"audio differs: envelope coefficient {result.corr:.2f} is under {MIN_CORR:g}{where}"
    drift = f"{result.drift_ppm:.0f} ppm ({result.drift_note})" if result.drift_ppm is not None else f"drift {result.drift_note}"
    level = f", level {result.level_diff_db:+.1f} dB" if result.level_diff_db is not None else ""
    return f"audio offset {result.offset_ms:+.1f} ms (positive: the console's sound is later; a console clip that starts late reads negative), coefficient {result.corr:.2f}, {drift}{level}"


__all__ = ["AudioCompare", "AudioCompareError", "WindowRead", "as_data", "coarse_search", "compare_audio", "decimate", "describe", "envelope", "fit_drift",
           "is_silent", "offset_and_corr", "offset_search", "to_mono"]
