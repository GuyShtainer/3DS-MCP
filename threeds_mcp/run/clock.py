"""``ClockStore``: the console clock model, persisted in ``<state dir>/clock.json`` (PLAN 3.9, 3.7, R2-m7).

A sample is "console time minus host time" in ms (offset plus the A-to-name delay). The model is a robust line
fit (W2-20..W2-24):

* per sample ``offset``; drift = median of the pairwise slopes (Theil-Sen, at most ``MAX_SAMPLES`` samples),
  intercept = median residual;
* a sample whose residual is above ``OUTLIER_MAD_K * MAD + NARROW_PAD_MS`` is an outlier and is left out; with
  fewer than ``MIN_INLIERS`` inliers, or more than a third of the samples outliers, there is NO estimate
  (``console_time()`` and ``window_ms()`` return None; the macro then takes its wide / refusal path);
* the half window is ``max(largest inlier |residual|, MIN_HALF_WINDOW_MS)`` plus the largest sample uncertainty
  plus ``DRIFT_BOUND_PPM`` of the time since the newest sample;
* a single sample far from the fit (a misread name) is quarantined and replaces the fit only when the next one agrees;
* every sample stores the host ``wall - mono`` skew; a sample whose skew differs from now's by more than
  ``SKEW_TOLERANCE_MS`` (a wall-clock step, or macOS sleep, which stops ``time.monotonic``) is dropped as stale;
* samples whose host mono is within ``DEDUP_MS`` of an existing one are ignored.

Monotonic times do not survive a reboot, so the file stores a wall anchor for every sample and a boot
identifier; a sample from another boot keeps only its wall anchor (no skew check is possible for it).
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import os
import statistics
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from threeds_mcp.config import state_dir as default_state_dir
from threeds_mcp.server.facade import ClockSample, ConsoleTime

LOG = logging.getLogger(__name__)

CLOCK_FILE = "clock.json"
DEFAULT_MAX_AGE_S = 30 * 60.0  # calibration `clock_max_age_min` default 30 (PLAN 2.1); callers pass the live value
NARROW_PAD_MS = 20.0  # pad of the outlier bound (probe/shot.py's constant)
WIDE_WINDOW_MS = 1000.0
MIN_HALF_WINDOW_MS = 50.0  # the half window never goes below this (also covers near-duplicate samples)
OUTLIER_MAD_K = 3.0
MIN_INLIERS = 3
MIN_SAMPLES_NARROW = MIN_INLIERS  # old name
DRIFT_BOUND_PPM = 200.0  # assumed worst relative drift of the two clocks; grows the window with the newest sample's age
SKEW_TOLERANCE_MS = 50.0
DEDUP_MS = 1.0
AGREE_MS = 100.0  # two quarantined samples this close agree on a new clock
MAX_ABS_OFFSET_MS = 366 * 24 * 3600 * 1000.0  # a console clock a year off is a bad sample, not a clock
JUMP_MS = WIDE_WINDOW_MS  # a sample this far from the fit is quarantined, not appended
MAX_SAMPLES = 16
MAX_LOAD_ITEMS = 4096  # a stored file is looked at no further than this
MAX_LOAD_BYTES = 1024 * 1024
FUTURE_TOLERANCE_S = 60.0  # a stored anchor this far in the host's future means the host clock moved: drop it
SCHEMA = 1


def system_boot_id() -> str:
    """Return an identifier of the current boot: ``kern.boottime`` (macOS), ``boot_id`` (Linux) or ``unknown``."""
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="ascii").strip() or "unknown"
    except OSError:
        pass
    try:
        done = subprocess.run(
            ["sysctl", "-n", "kern.boottime"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, timeout=5, check=False,
        )  # fmt: skip
        text = done.stdout.decode("ascii", "replace").strip()
    except (OSError, subprocess.SubprocessError):
        return "unknown"
    return text or "unknown"


class _Held:
    """A sample plus when it was taken (host wall time; host monotonic and skew only for this boot)."""

    __slots__ = ("at_mono", "at_wall", "offset_ms", "skew", "source", "uncertainty_ms")

    def __init__(
        self, offset_ms: float, source: str, at_wall: float, at_mono: float | None, uncertainty_ms: float,
        skew: float | None,
    ) -> None:
        self.offset_ms = offset_ms
        self.source = source
        self.at_wall = at_wall
        self.at_mono = at_mono
        self.uncertainty_ms = uncertainty_ms
        self.skew = skew  # host wall - host mono when the sample was taken; None for a sample from another boot


class _Fit:
    """The result of a fit: the offset at the newest sample's time, the drift, the half window parts."""

    __slots__ = ("inliers", "intercept_ms", "max_residual_ms", "newest", "slope_ms_s", "t_ref")

    def __init__(self, intercept_ms: float, slope_ms_s: float, t_ref: float, max_residual_ms: float, inliers: int,
                 newest: _Held) -> None:
        self.intercept_ms = intercept_ms
        self.slope_ms_s = slope_ms_s
        self.t_ref = t_ref
        self.max_residual_ms = max_residual_ms
        self.inliers = inliers
        self.newest = newest

    def offset_at(self, wall: float) -> float:
        return self.intercept_ms + self.slope_ms_s * (wall - self.t_ref)


def _check_max_age(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"max_age_s {value!r} must be a finite number > 0")
    return float(value)


def _theil_sen(points: list[tuple[float, float]]) -> tuple[float, float]:
    """Return (slope, intercept) of the Theil-Sen line through ``(x, y)`` points; slope clamped to the drift bound."""
    slopes = [
        (y2 - y1) / (x2 - x1)
        for index, (x1, y1) in enumerate(points)
        for (x2, y2) in points[index + 1 :]
        if x2 - x1 > 1e-6
    ]
    limit = DRIFT_BOUND_PPM / 1000.0  # ppm of a second = ms per s / 1000
    slope = max(-limit, min(limit, statistics.median(slopes))) if slopes else 0.0
    intercept = statistics.median(y - slope * x for x, y in points)
    return slope, intercept


class ClockStore:
    """The real ``ClockFacade``. ``wall`` / ``mono`` / ``boot_id`` are injectable (tests use a drifting fake)."""

    def __init__(
        self,
        state_dir: Path | None = None,
        *,
        max_age_s: float | Callable[[], float] = DEFAULT_MAX_AGE_S,
        wall: Callable[[], float] = time.time,
        mono: Callable[[], float] = time.monotonic,
        boot_id: Callable[[], str] = system_boot_id,
    ) -> None:
        if not callable(max_age_s):
            _check_max_age(max_age_s)  # ValueError at construction; a live callable is checked on every use
        self._path = (Path(state_dir) if state_dir is not None else default_state_dir()) / CLOCK_FILE
        self._max_age = max_age_s
        self._wall = wall
        self._mono = mono
        self._boot = boot_id()
        self._lock = threading.Lock()
        self._samples: list[_Held] = []
        self._pending: _Held | None = None  # one quarantined far-off sample waiting for a second that agrees
        self.load_problem = ""  # why the file was ignored (corrupt, bad shape), else ""
        self.save_error = ""  # the last failed save; the model in memory stays valid
        self._load()

    # ---- ClockFacade --------------------------------------------------------------------
    def wall(self) -> float:
        """Host wall time (epoch seconds)."""
        return self._wall()

    def mono(self) -> float:
        """Host monotonic time (seconds)."""
        return self._mono()

    def max_age_s(self) -> float:
        """The max sample age in seconds (a live calibration value when a callable was given).

        A live value that is not a finite number > 0 counts as 0 (nothing is fresh): fail closed.
        """
        try:
            return _check_max_age(self._max_age() if callable(self._max_age) else self._max_age)
        except (ValueError, TypeError):
            return 0.0

    def add_sample(self, sample: ClockSample, uncertainty_ms: float = 0.0) -> None:
        """Feed a sample. A non-finite or absurd offset is rejected (``ValueError``); the model is unchanged.

        ``at_mono`` is converted to a wall anchor against the current host clocks. ``uncertainty_ms`` (lane G's
        per-frame ``g_ms`` is up to ~17 ms stale) widens ``window_ms`` while the sample is held. A near-duplicate
        of a held sample is ignored; a sample far from the fit is quarantined until the next one agrees with it.
        """
        offset = sample.offset_ms
        if isinstance(offset, bool) or not isinstance(offset, (int, float)) or not math.isfinite(offset):
            raise ValueError(f"clock sample offset {offset!r} is not a finite number")
        if abs(offset) > MAX_ABS_OFFSET_MS:
            raise ValueError(f"clock sample offset {offset} ms is beyond +-{MAX_ABS_OFFSET_MS:.0f} ms")
        if not (isinstance(uncertainty_ms, (int, float)) and math.isfinite(uncertainty_ms) and uncertainty_ms >= 0):
            raise ValueError(f"uncertainty {uncertainty_ms!r} must be a finite number >= 0")
        with self._lock:
            now_wall, now_mono = self._wall(), self._mono()
            age = now_mono - sample.at_mono
            if not math.isfinite(age) or age < 0 or age > self.max_age_s():
                raise ValueError("clock sample time is in the future or older than the max age")
            held = _Held(float(offset), str(sample.source), now_wall - age, sample.at_mono, float(uncertainty_ms),
                         now_wall - now_mono)
            self._prune(now_wall, now_mono)
            if any(self._same_instant(held, other) for other in self._samples):
                return  # a copy of a measurement we already hold
            fit = self._fit(now_wall, now_mono)
            if fit is not None and abs(held.offset_ms - fit.offset_at(held.at_wall)) > JUMP_MS:
                self._quarantine(held)
            else:
                self._pending = None
                self._samples.append(held)
            self._samples.sort(key=lambda item: item.at_wall)
            del self._samples[:-MAX_SAMPLES]
            self._save(now_wall)

    def forget(self) -> None:
        """Drop every sample, in memory and on disk: the console clock was set, so they describe the old one."""
        with self._lock:
            self._samples = []
            self._pending = None
            try:
                self._path.unlink(missing_ok=True)
                self.save_error = ""
            except OSError as exc:
                self.save_error = f"clock.json not removed: {exc}"
                LOG.warning(self.save_error)

    def console_time(self) -> ConsoleTime | None:
        """The console clock estimate, or None when there is no trustworthy fit (see the module text)."""
        with self._lock:
            now_wall, now_mono = self._wall(), self._mono()
            self._prune(now_wall, now_mono)
            fit = self._fit(now_wall, now_mono)
            if fit is None:
                return None
            age = self._age(fit.newest, now_wall, now_mono)
            return ConsoleTime(now_wall + fit.offset_at(now_wall) / 1000.0, age, fit.newest.source)

    # ---- the window ---------------------------------------------------------------------
    def window_ms(self) -> float | None:
        """Half-width of the window around ``console_time()``; None when there is no estimate.

        ``max(largest inlier |residual|, MIN_HALF_WINDOW_MS)`` + the largest sample uncertainty
        + ``DRIFT_BOUND_PPM`` of the time since the newest sample.
        """
        with self._lock:
            now_wall, now_mono = self._wall(), self._mono()
            self._prune(now_wall, now_mono)
            fit = self._fit(now_wall, now_mono)
            if fit is None:
                return None
            extra = max(held.uncertainty_ms for held in self._samples)
            since = max(0.0, self._age(fit.newest, now_wall, now_mono))
            growth = DRIFT_BOUND_PPM * since / 1000.0  # ppm * s = microseconds -> /1000 = ms
            return max(fit.max_residual_ms, MIN_HALF_WINDOW_MS) + extra + growth

    def sample_count(self) -> int:
        """How many samples the model holds right now."""
        with self._lock:
            self._prune(self._wall(), self._mono())
            return len(self._samples)

    # ---- internals ----------------------------------------------------------------------
    @staticmethod
    def _same_instant(left: _Held, right: _Held) -> bool:
        if left.at_mono is not None and right.at_mono is not None:
            return abs(left.at_mono - right.at_mono) * 1000.0 <= DEDUP_MS
        return abs(left.at_wall - right.at_wall) * 1000.0 <= DEDUP_MS

    def _quarantine(self, held: _Held) -> None:
        pending = self._pending
        if pending is not None and abs(pending.offset_ms - held.offset_ms) <= AGREE_MS:
            self._samples = [pending, held]  # two in a row agree: the console clock really moved
            self._pending = None
        else:
            self._pending = held

    def _fit(self, now_wall: float, now_mono: float) -> _Fit | None:
        count = len(self._samples)
        if count < MIN_INLIERS:
            return None
        newest = max(self._samples, key=lambda held: held.at_wall)
        t_ref = newest.at_wall
        points = [(held.at_wall - t_ref, held.offset_ms) for held in self._samples]
        slope, intercept = _theil_sen(points)
        residuals = [y - (intercept + slope * x) for x, y in points]
        mad = statistics.median(abs(r) for r in residuals)
        bound = OUTLIER_MAD_K * mad + NARROW_PAD_MS
        inlier_idx = [i for i, r in enumerate(residuals) if abs(r) <= bound]
        if len(inlier_idx) < MIN_INLIERS or (count - len(inlier_idx)) * 3 > count:
            return None
        return _Fit(intercept, slope, t_ref, max(abs(residuals[i]) for i in inlier_idx), len(inlier_idx), newest)

    def _age(self, held: _Held, now_wall: float, now_mono: float) -> float:
        # a sample from this boot has a monotonic anchor and is aged by it; a loaded one only by its wall anchor
        return now_mono - held.at_mono if held.at_mono is not None else now_wall - held.at_wall

    def _prune(self, now_wall: float, now_mono: float) -> None:
        limit = self.max_age_s()
        skew_now = now_wall - now_mono
        self._samples = [
            held for held in self._samples
            if -FUTURE_TOLERANCE_S <= self._age(held, now_wall, now_mono) <= limit
            and (held.skew is None or abs(skew_now - held.skew) * 1000.0 <= SKEW_TOLERANCE_MS)
        ]  # fmt: skip
        if self._pending is not None and self._pending not in self._samples:
            pend = self._pending
            fresh = (-FUTURE_TOLERANCE_S <= self._age(pend, now_wall, now_mono) <= limit
                     and (pend.skew is None or abs(skew_now - pend.skew) * 1000.0 <= SKEW_TOLERANCE_MS))
            if not fresh:
                self._pending = None

    def _load(self) -> None:
        try:
            with open(self._path, "rb") as handle:
                raw = handle.read(MAX_LOAD_BYTES + 1).decode("utf-8", "replace")
        except FileNotFoundError:
            return
        except OSError as exc:
            self.load_problem = f"clock.json unreadable: {exc}"
            return
        try:
            if len(raw) > MAX_LOAD_BYTES:
                raise ValueError("file too large")
            data = json.loads(raw)
            if data["schema"] != SCHEMA:
                raise ValueError(f"schema {data['schema']!r}")
            same_boot = self._boot != "unknown" and data["boot_id"] == self._boot
            items = data["samples"]
            if not isinstance(items, list):
                raise TypeError("samples is not a list")
        except (ValueError, KeyError, TypeError, AttributeError, RecursionError) as exc:
            self.load_problem = f"clock.json corrupt ({type(exc).__name__}: {exc}); started empty"
            LOG.warning(self.load_problem)
            return
        now_wall, now_mono = self._wall(), self._mono()
        held: list[_Held] = []
        skipped = 0
        for item in items[:MAX_LOAD_ITEMS]:
            try:
                held.append(self._held_from(item, same_boot, now_wall, now_mono))
            except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
                skipped += 1
        if skipped or len(items) > MAX_LOAD_ITEMS:
            self.load_problem = f"clock.json corrupt ({skipped} bad sample(s) skipped, {len(items)} stored)"
            LOG.warning(self.load_problem)
        held.sort(key=lambda sample: sample.at_wall)
        unique: list[_Held] = []
        for sample in held:
            if not any(self._same_instant(sample, other) for other in unique):
                unique.append(sample)
        self._samples = unique[-MAX_SAMPLES:]
        self._prune(now_wall, now_mono)  # drops what is older than the max age, in the host's future, or skewed

    @staticmethod
    def _held_from(item: dict[str, Any], same_boot: bool, now_wall: float, now_mono: float) -> _Held:
        offset = float(item["offset_ms"])
        at_wall = float(item["at_wall"])
        unc = float(item.get("uncertainty_ms", 0.0))
        if not all(math.isfinite(x) for x in (offset, at_wall, unc)) or abs(offset) > MAX_ABS_OFFSET_MS or unc < 0:
            raise ValueError("a stored sample is not a sane number")
        at_mono = None
        skew = None
        if same_boot and item.get("at_mono") is not None:
            at_mono = float(item["at_mono"])
            # a monotonic anchor is trusted only in the boot that wrote it, and never in the future
            if not math.isfinite(at_mono) or at_mono > now_mono:
                at_mono = None
            elif item.get("skew") is not None:
                skew = float(item["skew"])
                if not math.isfinite(skew):
                    skew = None
        return _Held(offset, str(item["source"]), at_wall, at_mono, unc, skew)

    def _save(self, now_wall: float) -> None:
        if not self._samples:
            return
        newest = max(self._samples, key=lambda held: held.at_wall)
        doc = {
            "schema": SCHEMA, "boot_id": self._boot, "taken_epoch": newest.at_wall,
            "taken_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(newest.at_wall)),
            "source": newest.source, "saved_epoch": now_wall,
            "samples": [
                {"offset_ms": h.offset_ms, "source": h.source, "at_wall": h.at_wall, "at_mono": h.at_mono,
                 "uncertainty_ms": h.uncertainty_ms, "skew": h.skew}
                for h in self._samples
            ],
        }  # fmt: skip
        tmp = self._path.with_name(CLOCK_FILE + ".tmp")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            try:
                os.write(fd, json.dumps(doc, allow_nan=False).encode("utf-8"))
                os.fsync(fd)
            finally:
                os.close(fd)
            os.replace(tmp, self._path)
            self.save_error = ""
        except (OSError, ValueError) as exc:
            self.save_error = f"clock.json not saved: {exc}"
            LOG.warning(self.save_error)
            with contextlib.suppress(OSError):
                tmp.unlink()
