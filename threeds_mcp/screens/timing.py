"""Timing constants of the screenshot macro and the name arithmetic (copied from ``probe/shot.py``).

Every timing in the macro is a named constant here; the calibrated ones (``shot_t_ms``,
``shot_window_ms``, ``shot_a_to_name_ms``, ``clock_max_age_min``) come from the calibration file.
"""

from __future__ import annotations

from datetime import datetime, timedelta

COMBO_HOLD_MS = 120  # the combo spans two 50 ms Rosalina polls
COMBO_A_GAP_MS = 100
A_HOLD_MS = 100
NEUTRAL_AFTER_B1_MS = 300
B2_HOLD_MS = 100
RECOVERY_B_MS = 100  # test app only

NARROW_PAD_MS = 20  # shot.py: the narrow window is 3 sigma + this floor
NARROW_SIGMA_K = 3
MIN_SAMPLES_NARROW = 3  # fewer samples than this keep the wide window

TOP_WAIT_MS = 6000
BOT_WAIT_MS = 3000
POLL_MS = 50
RESCAN_LAG_MS = 600
CLOCK_SLACK_MS = 5
STAT_PIPELINE = 5  # names stat-ed per pipelined batch

CONFIRM_TTL_S = 120.0  # a context set by a human confirm is trusted this long from the answer (V1)
MENU_SETTLE_MS = 1000  # after a failed/partial open play: wait this long after the last packet before trusting g_frame (V2)
PROOF_WINDOW_MS = 500  # ... then g_frame must advance across a window of at least this (the menu freezes the app)
SHIELD_MARGIN_S = 1.0  # the shielded section may outlive the tool's deadline by at most this (V3)
SD_CALL_TIMEOUT_S = 4.0  # every SD (vFile) call inside the shield
GDB_CALL_TIMEOUT_S = 4.0  # every GDB read inside the shield
PLAY_MARGIN_S = 3.0  # a play may take its script length plus this
CLEANUP_LIMIT_S = 3.0  # the shielded delete of this run's shot after a cancel or a failed pull (V6)
CONFIRM_MARGIN_S = 5.0  # a guard confirm may take the confirm bound plus this

G_FRAME_GAP_MS = 100  # two g_frame reads this far apart (PLAN 3.7)
LAST_SHOT_POLL_MS = 100
LAST_SHOT_WAIT_MS = 2500  # the test app lists the folder once a second; it is frozen while the menu is open
G_SHOT_BYTES = 44  # u32 seq + char name[40]

SHOT_DIR = "sdmc:/luma/screenshots"
EPOCH_1900_TO_1970_S = 2_208_988_800
_EPOCH_1900 = datetime(1900, 1, 1)


def host_1900_ms(wall_s: float) -> float:
    """Host wall time (epoch seconds) as milliseconds since 1900-01-01 (the 3DS ``osGetTime`` epoch)."""
    return (wall_s + EPOCH_1900_TO_1970_S) * 1000.0


def shot_name_stem(console_ms: int) -> str:
    """The ``YYYY-MM-DD_HH-MM-SS.mmm`` stem Rosalina builds from ``osGetTime``."""
    moment = _EPOCH_1900 + timedelta(milliseconds=int(console_ms))
    return moment.strftime("%Y-%m-%d_%H-%M-%S") + f".{moment.microsecond // 1000:03d}"


def stem_ms(stem: str) -> int:
    """Inverse of :func:`shot_name_stem`: milliseconds since 1900 encoded in ``stem``."""
    moment = datetime.strptime(stem[:19], "%Y-%m-%d_%H-%M-%S") + timedelta(milliseconds=int(stem[20:23]))
    return round((moment - _EPOCH_1900).total_seconds() * 1000)
