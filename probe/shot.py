"""The screenshot macro of docs/phase0/PLAN.md section 1.3: the ONLY code that takes a screenshot.

Sequence (every timing is a named constant below):
  1. combo held 120 ms, a gap, A held 100 ms, as one guard script;
  2. find ``_top.bmp`` by pipelined stats over a window of names around the predicted one (wide for
     the first shots, then 3 sigma of the measured A-to-name delay plus 20 ms); a name already seen in
     this run is never accepted; no file in the window means the combo missed and nothing more is sent;
  3. stat the exact ``_bot.bmp``;
  4. hold B #1 from "_bot exists" for T = 1.5 x (largest convert + write total) + 200 ms (capped at
     2000 ms, one step), neutral >= 300 ms, B #2 for 100 ms (row 6's fixed mode: a 3 s wait after A,
     B 500 ms, 300 ms, B);
  5. closed check: g_frame advances, or an injected classifier / human confirmation;
  6. recovery: still open in a ``combo_inert`` app -> one B and check again, still open -> stop;
     anywhere else -> stop and tell the user;
  7. record the 3D slider (a ``_top_right.bmp`` appears when it is up), pull the shot to the run
     folder with a PNG copy, then delete only this run's own files from the SD.
"""
from __future__ import annotations

import json
import math
import re
import statistics
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from probe import _b_api, bmp
from probe.clock import Clock
from probe.rsp import STAT_PIPELINE, VFile

# ---- timing constants (milliseconds unless named otherwise) ------------------------------
COMBO_HOLD_MS = 120
COMBO_A_GAP_MS = 100
A_HOLD_MS = 100
PRE_KEY_HOLD_MS = 100
B_STEP_MAX_MS = 2000
B1_FACTOR = 1.5
B1_PAD_MS = 200
B1_CAP_MS = B_STEP_MAX_MS
NEUTRAL_AFTER_B1_MS = 300
B2_HOLD_MS = 100
FIXED_WAIT_MS = 3000
FIXED_B1_MS = 500
FIXED_GAP_MS = 300
RECOVERY_B_MS = 100
WIDE_WINDOW_MS = 1000
NARROW_PAD_MS = 20
NARROW_SIGMA_K = 3
MIN_SAMPLES_NARROW = 3
DEFAULT_DELAY_MS = 300
DEFAULT_CONVERT_WRITE_MS = 1500
CW_GROWTH_AFTER_MISS = 1.5
TOP_WAIT_MS = 6000
BOT_WAIT_MS = 3000
POLL_MS = 50
RESCAN_LAG_MS = 600
CLOCK_SLACK_MS = 5
CLOSED_TIMEOUT_MS = 1000
CLOSED_POLL_MS = 100
BOOTSTRAP_SAMPLES = 5
PULL_CHUNK = 4096
SHOT_DIR = "sdmc:/luma/screenshots"
EPOCH_1900_TO_1970_S = 2_208_988_800
_WORD = 1 << 32
MAX_MODEL_AGE_S = 3600.0          # an older clock model drifts by more than the narrow window (crystal ~20 ppm)
SEED_MIN_MS, SEED_MAX_MS = 1, 10_000
LAST_SHOT_POLL_MS = 100
LAST_SHOT_WAIT_MS = 2500          # the test app lists the folder once a second; it is frozen while the menu is open
_KEEP = object()


class MacroError(RuntimeError):
    """The macro cannot continue safely."""


class Guard(Protocol):
    def play(self, script: list[dict]): ...

    def abort(self): ...


# ---- the console clock model ---------------------------------------------------------------
def host_1900_ms(wall_s: float) -> float:
    """Host wall time as milliseconds since 1900-01-01 (the 3DS osGetTime epoch)."""
    return (wall_s + EPOCH_1900_TO_1970_S) * 1000.0


def shot_name_stem(console_ms: int) -> str:
    """The ``YYYY-MM-DD_HH-MM-SS.mmm`` stem Rosalina builds from osGetTime."""
    moment = datetime(1900, 1, 1) + timedelta(milliseconds=int(console_ms))
    return moment.strftime("%Y-%m-%d_%H-%M-%S") + f".{moment.microsecond // 1000:03d}"


@dataclass
class ClockModel:
    """console_ms = host_1900_ms + offset_ms (the offset includes the console's time zone)."""

    offset_ms: float
    rtt_ms: float = 0.0
    spread_ms: float = 0.0
    taken_utc: float | None = None      # host wall time (s since 1970) of the bootstrap; None = unknown age

    def age_s(self, now_wall: float) -> float | None:
        return None if self.taken_utc is None else now_wall - self.taken_utc

    def console_ms(self, wall_s: float) -> float:
        return host_1900_ms(wall_s) + self.offset_ms


def bootstrap_clock(read_g_ms: Callable[[], int], clock: Clock,
                    samples: int = BOOTSTRAP_SAMPLES) -> ClockModel:
    """Sitting-1 row 2: read ``g_ms`` (low word of osGetTime) over ``m``, correct by RTT/2, complete
    the high word from the host date, keep the sample with the smallest RTT."""
    best: tuple[float, float] | None = None
    offsets = []
    for _ in range(samples):
        wall0, mono0 = clock.wall(), clock.mono()
        low = read_g_ms() & (_WORD - 1)
        rtt = clock.mono() - mono0
        host_ms = host_1900_ms(wall0 + rtt / 2)
        full = low + round((host_ms - low) / _WORD) * _WORD
        offset = full - host_ms
        offsets.append(offset)
        if best is None or rtt < best[0]:
            best = (rtt, offset)
        clock.sleep(0.02)
    assert best is not None
    spread = statistics.pstdev(offsets) if len(offsets) > 1 else 0.0
    return ClockModel(best[1], best[0] * 1000.0, spread, taken_utc=clock.wall())


# ---- configuration ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ShotConfig:
    """How one macro instance behaves."""

    combo: tuple[str, ...]
    combo_inert: bool = False          # true only for the test app (it acts on none of the keys)
    fixed_wait: bool = False           # row 6: fixed 3 s wait, B 500 ms
    gap_ms: int = COMBO_A_GAP_MS       # swept in row 8 only
    initial_delay_ms: int = DEFAULT_DELAY_MS
    pull: bool = True
    delete_own: bool = True


@dataclass
class ShotResult:
    """Everything one shot produced; ``ok`` means pulled and the menu is closed."""

    status: str
    label: str = ""
    top_name: str | None = None
    delay_ms: float | None = None
    window_ms: float | None = None
    hold_ms: int | None = None
    closed: bool | None = None
    recovered: bool = False
    slider_up: bool | None = None
    files: list[str] = field(default_factory=list)
    left_on_sd: list[str] = field(default_factory=list)
    last_shot_match: bool | None = None
    a_sent_wall: float | None = None     # host wall time (s) of the A packet
    top_console_ms: int | None = None    # console time (ms since 1900) encoded in the _top name
    note: str = ""
    inert: bool = False                  # the macro that made this ran in the combo-inert test app

    @property
    def ok(self) -> bool:
        return self.status == "ok"

    @property
    def must_stop(self) -> bool:
        """True when the caller has to stop the probe (menu left open, unknown state)."""
        if self.status == "missed":
            return not self.inert        # a missed combo anywhere but the test app: stop, tell the user
        return self.status in {"stuck_open", "open_stop", "no_bot", "ambiguous", "play_failed", "not_foreground"}


def step(buttons: list[str] | tuple[str, ...], ms: int, **extra) -> dict:
    """One script step in the section 3.1 format."""
    return {"buttons": list(buttons), "ms": int(ms), **extra}


def b_hold_ms(max_convert_write_ms: float, floor_ms: int = 0) -> int:
    """T = 1.5 x (largest convert + write total seen) + 200 ms, capped at 2000 ms (one step)."""
    return int(min(B1_CAP_MS, max(floor_ms, math.ceil(B1_FACTOR * max_convert_write_ms) + B1_PAD_MS)))


class ShotMacro:
    """One run's screenshot macro; keeps the seen-names list and the delay statistics."""

    def __init__(self, *, guard: Guard, vfile: VFile, clock: Clock, config: ShotConfig,
                 model: ClockModel, run_dir: Path, read_g_frame: Callable[[], int] | None = None,
                 closed_check: Callable[[], bool] | None = None,
                 read_last_shot: Callable[[], tuple[int, str] | None] | None = None):
        if read_g_frame is None and closed_check is None:
            raise MacroError("need g_frame or a closed check (classifier or human confirmation)")
        self.guard, self.vfile, self.clock = guard, vfile, clock
        self.cfg, self.model, self.run_dir = config, model, Path(run_dir)
        self._read_g_frame = read_g_frame
        self._closed_check = closed_check
        self._read_last_shot = read_last_shot
        self.seen_names: set[str] = set()
        self.delays_ms: list[float] = []
        self.created: set[str] = set()                 # SD paths this run's shots made (the only ones it deletes)
        self.shots: list[ShotResult] = []
        # shared with every macro made by with_config: T, whether the user seeded it, a stop, the file index
        self._shared: dict = {"cw": float(DEFAULT_CONVERT_WRITE_MS), "seeded": False, "halted": "", "index": 0}
        self.run_dir.mkdir(parents=True, exist_ok=True)

    @property
    def max_convert_write_ms(self) -> float:
        return self._shared["cw"]

    @max_convert_write_ms.setter
    def max_convert_write_ms(self, value: float) -> None:
        self._shared["cw"] = float(value)

    # ---- calibration ---------------------------------------------------------------------
    def seed_result_lines(self, converting_ms: float, writing_ms: float) -> None:
        """Row 6: the two result-screen lines the user reads seed T (``writing`` is the sum over files)."""
        total = float(converting_ms) + float(writing_ms)
        if not (SEED_MIN_MS <= converting_ms <= SEED_MAX_MS and SEED_MIN_MS <= writing_ms <= SEED_MAX_MS):
            raise MacroError(f"readings outside {SEED_MIN_MS}-{SEED_MAX_MS} ms: {converting_ms}, {writing_ms}")
        # the first reading replaces the built-in default; later ones can only raise T
        self.max_convert_write_ms = max(self.max_convert_write_ms, total) if self._shared["seeded"] else total
        self._shared["seeded"] = True

    def _delay_stats(self) -> tuple[float, float, bool]:
        if len(self.delays_ms) < MIN_SAMPLES_NARROW:
            center = self.delays_ms[-1] if self.delays_ms else float(self.cfg.initial_delay_ms)
            return center, float(WIDE_WINDOW_MS), True
        sigma = statistics.pstdev(self.delays_ms)
        return statistics.fmean(self.delays_ms), NARROW_SIGMA_K * sigma + NARROW_PAD_MS, False

    def with_config(self, config: ShotConfig, closed_check: Callable[[], bool] | None = None, *,
                    read_g_frame=_KEEP, read_last_shot=_KEEP) -> ShotMacro:
        """A macro for another context that shares this one's calibration (delays, seen names, T).
        Pass ``read_g_frame=None, read_last_shot=None`` for a context where the test app is not running."""
        other = ShotMacro(guard=self.guard, vfile=self.vfile, clock=self.clock, config=config,
                          model=self.model, run_dir=self.run_dir,
                          read_g_frame=self._read_g_frame if read_g_frame is _KEEP else read_g_frame,
                          closed_check=closed_check or self._closed_check,
                          read_last_shot=self._read_last_shot if read_last_shot is _KEEP else read_last_shot)
        other.seen_names, other.delays_ms, other.shots = self.seen_names, self.delays_ms, self.shots
        other.created, other._shared = self.created, self._shared
        return other

    def save_calibration(self, path: Path) -> None:
        """Keep the measured delays, T seed and seen names for the next script of the sitting."""
        path.write_text(json.dumps({"delays_ms": self.delays_ms,
                                    "max_convert_write_ms": self.max_convert_write_ms,
                                    "seen_names": sorted(self.seen_names)}, indent=2) + "\n")

    def load_calibration(self, path: Path) -> bool:
        """Load what :meth:`save_calibration` wrote; returns False if there is none."""
        if not path.is_file():
            return False
        data = json.loads(path.read_text())
        self.delays_ms.extend(data.get("delays_ms", []))
        if "max_convert_write_ms" in data:
            self.max_convert_write_ms = float(data["max_convert_write_ms"])
            self._shared["seeded"] = True
        self.seen_names.update(data.get("seen_names", []))
        return True

    # ---- the macro -------------------------------------------------------------------------
    def take(self, label: str, before_close: Callable[[ShotResult], None] | None = None, *,
             pre_keys: tuple[str, ...] = (), menu_open: bool = False) -> ShotResult:
        """Run the whole macro once.  ``before_close`` runs once the result screen is up (after the wait and
        the bottom-screen check) and before any B; it may raise to stop with the menu left open.

        Phase 2 errata (sitting 2 only; the defaults leave the script exactly as before): ``pre_keys`` are pressed
        once between the combo and the A (E19: do L, R, Y change anything in the open main menu), and
        ``menu_open`` skips the combo because the user opened the menu by hand (E13: an A in the open menu)."""
        if self._shared["halted"]:
            raise MacroError(f"the macro stopped earlier ({self._shared['halted']}); no further shots")
        if not self.cfg.combo_inert:
            self._refuse_unsafe_outside()
        result = ShotResult("ok", label, inert=self.cfg.combo_inert)
        center_delay, half_window, wide = self._delay_stats()
        if wide and not self.cfg.combo_inert:
            raise MacroError("an uncalibrated wide window is allowed in the test app only")
        if self.cfg.combo_inert and self._read_g_frame is not None and not self._app_in_front():
            result.status = "not_foreground"
            result.note = "g_frame is not advancing: the test app is not in front; nothing was sent"
            return self._finish(result)
        seq_before = self._shot_state()
        head = [] if menu_open else [step(self.cfg.combo, COMBO_HOLD_MS), step([], self.cfg.gap_ms)]
        if pre_keys:
            head += [step(pre_keys, PRE_KEY_HOLD_MS), step([], self.cfg.gap_ms)]
        script = head + [step(["A"], A_HOLD_MS)]
        play = self.guard.play(script)
        if not play.ok or len(play.sent_ms) < len(script):
            result.status, result.note = "play_failed", str(play.error)
            return self._finish(result)
        a_wall = play.anchor_wall + play.sent_ms[len(script) - 1] / 1000.0 - play.anchor_mono   # sent_ms: absolute monotonic ms
        a_console = self.model.console_ms(a_wall)
        result.a_sent_wall = a_wall
        if self.cfg.fixed_wait:
            self.clock.sleep(FIXED_WAIT_MS / 1000.0)
        result.window_ms = half_window
        stem = self._find_top(a_console + center_delay, half_window, result)
        if stem is None:
            if result.status == "ok":
                result.status = "missed"
                result.note = "no _top file in the window; the combo missed, nothing more sent"
            return self._finish(result)
        self.seen_names.add(stem)
        top_ms = self._name_ms(stem)
        result.top_name = stem
        result.top_console_ms = top_ms
        result.delay_ms = top_ms - a_console
        if not self._wait_exists(f"{SHOT_DIR}/{stem}_bot.bmp", BOT_WAIT_MS):
            self.delays_ms.append(result.delay_ms)
            result.status, result.note = "no_bot", "_bot file never appeared"
            result.left_on_sd = self._sd_names(stem)
            return self._finish(result)
        if before_close is not None:
            before_close(result)
        hold = FIXED_B1_MS if self.cfg.fixed_wait else b_hold_ms(self.max_convert_write_ms)
        gap = FIXED_GAP_MS if self.cfg.fixed_wait else NEUTRAL_AFTER_B1_MS
        result.hold_ms = hold
        closing = self.guard.play([step(["B"], hold), step([], gap), step(["B"], B2_HOLD_MS)])
        if not closing.ok:
            result.status, result.note = "play_failed", str(closing.error)
            return self._finish(result)
        result.closed = self._is_closed()
        if not result.closed:
            self.max_convert_write_ms = max(self.max_convert_write_ms, DEFAULT_CONVERT_WRITE_MS) * CW_GROWTH_AFTER_MISS
            self._recover(result)
        if result.closed:
            self._compare_last_shot(stem, result, seq_before)
            if result.last_shot_match is not False:
                self.delays_ms.append(result.delay_ms)     # a file the app did not report is no timing sample
            try:
                self._record_slider_and_pull(stem, result, attributable=(result.last_shot_match is True or
                                                                          (result.last_shot_match is None and not wide)))
            except (ValueError, OSError, RuntimeError) as exc:
                result.status, result.note = "pull_failed", f"{type(exc).__name__}: {exc}"
                result.left_on_sd = self._sd_names(stem)
        else:
            self.delays_ms.append(result.delay_ms)
            result.slider_up = self.vfile.exists(f"{SHOT_DIR}/{stem}_top_right.bmp")
            result.left_on_sd = self._sd_names(stem)
        return self._finish(result)

    def _refuse_unsafe_outside(self) -> None:
        """Outside the inert test app the combo must be one shoulder + Y, and the clock model fresh."""
        error = _b_api.validate_combo_for_outside(self.cfg.combo)
        if error:
            raise MacroError(f"combo {'+'.join(self.cfg.combo)} is unsafe outside the test app: {error}")
        age = self.model.age_s(self.clock.wall())
        if age is None or age > MAX_MODEL_AGE_S or age < -60:
            raise MacroError("the clock model is older than an hour (or has no age): re-run P0.3 and three "
                             "test-app shots before shooting outside the test app")

    def _app_in_front(self) -> bool:
        """Two g_frame reads 100 ms apart; equal means the test app is not running in front."""
        first = self._read_g_frame()
        self.clock.sleep(CLOSED_POLL_MS / 1000.0)
        return self._read_g_frame() != first

    @staticmethod
    def _sd_names(stem: str) -> list[str]:
        return [f"{SHOT_DIR}/{stem}_{part}.bmp" for part in ("top", "bot")]

    # ---- window search -------------------------------------------------------------------------
    @staticmethod
    def _name_ms(stem: str) -> int:
        moment = datetime.strptime(stem[:19], "%Y-%m-%d_%H-%M-%S") + timedelta(milliseconds=int(stem[20:23]))
        return round((moment - datetime(1900, 1, 1)).total_seconds() * 1000)

    def _find_top(self, center_ms: float, half_ms: float, result: ShotResult) -> str | None:
        lo, hi = int(center_ms - half_ms), int(center_ms + half_ms)
        deadline = self.clock.mono() + TOP_WAIT_MS / 1000.0
        scanned_to: int | None = None
        while True:
            now_ms = int(self.model.console_ms(self.clock.wall())) + CLOCK_SLACK_MS
            upper = min(hi, now_ms)
            start = lo if scanned_to is None else max(lo, scanned_to - RESCAN_LAG_MS)
            candidates = sorted((ms for ms in range(start, upper + 1)
                                 if shot_name_stem(ms) not in self.seen_names),
                                key=lambda ms: abs(ms - center_ms))
            for first in range(0, len(candidates), STAT_PIPELINE):
                chunk = candidates[first:first + STAT_PIPELINE]
                paths = [f"{SHOT_DIR}/{shot_name_stem(ms)}_top.bmp" for ms in chunk]
                hits = [ms for ms, there in zip(chunk, self.vfile.exists_many(paths)) if there]
                if len(hits) > 1:
                    result.status, result.note = "ambiguous", "two unseen _top files in one chunk"
                    return None
                if hits:
                    return shot_name_stem(hits[0])
            scanned_to = upper
            if now_ms > hi + RESCAN_LAG_MS or self.clock.mono() >= deadline:
                return None
            self.clock.sleep(POLL_MS / 1000.0)

    def _wait_exists(self, path: str, timeout_ms: int) -> bool:
        deadline = self.clock.mono() + timeout_ms / 1000.0
        while True:
            if self.vfile.exists(path):
                return True
            if self.clock.mono() >= deadline:
                return False
            self.clock.sleep(POLL_MS / 1000.0)

    # ---- closed check and recovery ---------------------------------------------------------------
    def _is_closed(self) -> bool:
        if self._closed_check is not None:
            return bool(self._closed_check())
        first = self._read_g_frame()
        deadline = self.clock.mono() + CLOSED_TIMEOUT_MS / 1000.0
        while self.clock.mono() < deadline:
            self.clock.sleep(CLOSED_POLL_MS / 1000.0)
            if self._read_g_frame() != first:
                return True
        return False

    def _recover(self, result: ShotResult) -> None:
        """Section 1.3.6: one B in a combo_inert app, then check again; elsewhere stop."""
        if not self.cfg.combo_inert:
            result.status = "open_stop"
            result.note = "menu not closed outside the test app: stop, the user closes it"
            return
        played = self.guard.play([step(["B"], RECOVERY_B_MS)])
        result.recovered = True
        if not played.ok:
            result.status, result.note = "play_failed", f"recovery B refused: {played.error}"
            return
        result.closed = self._is_closed()
        if not result.closed:
            result.status, result.note = "stuck_open", "still open after one recovery B: stop"

    # ---- slider, pull, delete ----------------------------------------------------------------------
    def _next_index(self) -> int:
        """The next ``shot-NN`` number: continues after files an earlier script left in this run folder."""
        used = [int(m.group(1)) for f in self.run_dir.glob("shot-*_top.bmp")
                if (m := re.match(r"shot-(\d+)_", f.name))]
        self._shared["index"] = max(self._shared["index"], *used, 0) + 1
        return self._shared["index"]

    def _record_slider_and_pull(self, stem: str, result: ShotResult, attributable: bool = True) -> None:
        names = {"top": f"{SHOT_DIR}/{stem}_top.bmp", "bot": f"{SHOT_DIR}/{stem}_bot.bmp"}
        right = f"{SHOT_DIR}/{stem}_top_right.bmp"
        result.slider_up = self.vfile.exists(right)
        index = self._next_index()
        if self.cfg.pull:
            for screen, path in names.items():
                data = self.vfile.read_file(path, chunk=PULL_CHUNK)
                target = self.run_dir / f"shot-{index:02d}_{screen}.bmp"
                target.write_bytes(data)
                (self.run_dir / f"shot-{index:02d}_{screen}.png").write_bytes(bmp.bmp_bytes_to_png(data))
                result.files += [target.name, target.with_suffix(".png").name]
        own = list(names.values()) + ([right] if result.slider_up else [])
        if self.cfg.delete_own and self.cfg.pull and attributable:
            self.created.update(own)
            for path in own:
                self.vfile.unlink(path, owned=self.created)
        else:
            result.left_on_sd = own
            if self.cfg.delete_own and not attributable:
                result.note = (result.note + " not attributable to this run: left on the SD").strip()

    def _shot_state(self) -> tuple[int, str] | None:
        """(seq, name) of the app's last shot, or None when there is no reader or it cannot read
        (the app is not running: a closed app is not an error here)."""
        if self._read_last_shot is None:
            return None
        try:
            return self._read_last_shot()
        except (RuntimeError, OSError, ValueError):
            return None

    def _compare_last_shot(self, stem: str, result: ShotResult, before: tuple[int, str] | None) -> None:
        """Ground truth: wait (up to the app's scan period) for the app's shot counter to move past the
        value read before the combo, then compare the name.  No change means no proof, never a mismatch."""
        if before is None:
            return
        deadline = self.clock.mono() + LAST_SHOT_WAIT_MS / 1000.0
        while True:
            now = self._shot_state()
            if now is None:
                return
            if now[0] != before[0]:
                if now[1]:
                    result.last_shot_match = stem in now[1]
                return
            if self.clock.mono() >= deadline:
                return
            self.clock.sleep(LAST_SHOT_POLL_MS / 1000.0)

    def _finish(self, result: ShotResult) -> ShotResult:
        self.shots.append(result)
        if result.must_stop:
            self._shared["halted"] = result.status
        path = self.run_dir / "shots.json"
        try:
            earlier = json.loads(path.read_text()) if path.is_file() else []
        except ValueError:
            earlier = []
        earlier.append(vars(result))      # the manifest of the whole run folder, across scripts
        path.write_text(json.dumps(earlier, indent=2, default=str) + "\n")
        return result


def human_closed_check(ask: Callable[[str], str]) -> Callable[[], bool]:
    """Closed check by human confirmation (until the camera classifier is proven in row 10)."""
    def check() -> bool:
        return ask("Is the Rosalina menu CLOSED and the app running again? [y/n] ").strip().lower().startswith("y")
    return check
