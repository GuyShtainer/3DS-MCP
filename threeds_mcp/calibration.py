"""The calibration file: measured parameters and the flags RESULTS.md has cleared (PLAN 2.1, 2.2).

``<state dir>/calibration.toml`` (``THREEDS_MCP_STATE_DIR`` as ``config.py``) looks like::

    [params]
    press_hold_ms = 120

    [sources]
    vfile_throughput_bps = "P0.5n nagle"

    [flags.camera]
    on = true
    cleared = "RESULTS.md 2026-10-25"

``[sources]`` (optional, written by ``calibrate``) keeps the probe note of a parameter: only ``vfile_throughput_bps``'s
is read, to refuse a number measured with ``TCP_NODELAY`` while the ``vfile_nodelay`` flag is off.

**No file = inert** for ``n1``. Any other console id with no file runs on the defaults with every flag off
(``load_console_calibration``). A value outside its safety range, an unknown key or a wrongly typed
value refuses the WHOLE file: the server stays inert and ``reason`` says why. A flag is on
only with the literal boolean ``true`` AND a ``cleared = "RESULTS.md <yyyy-mm-dd>"`` field;
anything else leaves it off (with a note) without refusing the file.

First acceptance of a file, and any change of its ``digest``, needs a guard ``confirm`` that
shows the widening fields. That confirmation is lane W1's: see ``server.app.accept_calibration``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import math
import re
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from threeds_mcp.config import ONE_CONSOLE_ID, console_state_dir

CALIBRATION_FILE = "calibration.toml"
_LUMA_RE = re.compile(r"v\d+\.\d+(?:\.\d+)?", re.ASCII)
_CONTEXT_RE = re.compile(r"[a-z0-9_]{1,40}(?::[A-Za-z0-9_.\-]{1,40})?", re.ASCII)
_LIST_KEY = {"tested_luma": "versions", "shot_contexts": "contexts", "menu_inert_keys": "keys"}
_CLEARED_RE = re.compile(r"RESULTS\.md (\d{4}-\d{2}-\d{2})", re.ASCII)
_SOURCE_RE = re.compile(r"[\x20-\x7e]{1,80}", re.ASCII)  # calibrate's own limit: printable ASCII, at most 80 characters

# P0.5n (docs/phase2/AMENDMENT-1.md 7): the two arms the probe measures. The source of `vfile_throughput_bps` names the
# arm it was measured with, and the arm must be the one the `vfile_nodelay` flag picks.
NAGLE_ARM = "P0.5n nagle"
NODELAY_ARM = "P0.5n nodelay"
_P05N = re.compile(r"P0\.5n", re.IGNORECASE)
THROUGHPUT_PARAM = "vfile_throughput_bps"


def throughput_source_refusal(nodelay_flag: bool, source: str) -> str | None:
    """The reason a ``vfile_throughput_bps`` value must be refused, or None. Fails closed.

    With the flag off, a source that mentions ``P0.5n`` is accepted only when it is exactly the Nagle arm
    (``NAGLE_ARM``, any case): a ``nodelay`` number is too generous for a client that still runs with Nagle (transfers
    would hit their deadline as UNKNOWN), and a near miss of the arm's name (``P0.5n no-delay``) cannot be told from it.
    With the flag on, every source is allowed (a Nagle number is only cautious). A source that does not mention P0.5n
    (an older P0.5 number) is always allowed."""
    if not nodelay_flag and _P05N.search(source) and source.strip().casefold() != NAGLE_ARM.casefold():
        return (
            f"{THROUGHPUT_PARAM} names P0.5n but not exactly {NAGLE_ARM!r}, and the vfile_nodelay flag is off: a "
            f"nodelay number would make the transfer cap too generous; use the {NAGLE_ARM!r} number or clear the flag"
        )
    return None


@dataclass(frozen=True)
class ParamSpec:
    """One calibratable parameter: default, safety range (inclusive; ``None`` = open) and type."""

    name: str
    default: float
    low: float | None
    high: float | None
    integer: bool = False
    measured_by: str = ""


def _p(name: str, default: float, low: float | None, high: float | None, measured: str, integer: bool = False) -> ParamSpec:
    return ParamSpec(name, default, low, high, integer, measured)


# PLAN 2.1. The combo is not here: it comes from console.toml and the combo validator.
PARAM_SPECS: dict[str, ParamSpec] = {
    spec.name: spec
    for spec in (
        _p("press_hold_ms", 120, 50, 183, "P0.1 count", integer=True),  # 11 ticks at 60 Hz; 190 would play as 200 ms
        _p("press_gap_ms", 150, 100, None, "P0.1 count", integer=True),
        _p("fbi_unchecked_moves", 0, 0, 8, "P0.1 loss rate", integer=True),
        _p("shot_t_ms", 2000, 17, 2000, "P0.2a/b", integer=True),  # a script step is 17-2000 ms
        _p("shot_window_ms", 1000, 20, 1000, "P0.2b, P0.7 (wide window cap, as shot.py)", integer=True),
        _p("shot_a_to_name_ms", 300, 0, 2000, "P0.2b, P0.7", integer=True),
        _p("clock_max_age_min", 30, 1, 60, "P0.7 residual"),
        _p("vfile_opens", 30, 1, 30, "P0.5", integer=True),
        # Upper bound 256 KB/s (32x the default): vFile moves 512 bytes per request, so that rate needs a 2 ms round trip,
        # far below a real Wi-Fi hop to a 3DS (5-20 ms, so about 25-100 KB/s). A mistyped 1e9 would make the cap 30 GB.
        _p("vfile_throughput_bps", 8192, 1, 262144, "P0.5 (sets the transfer cap)", integer=True),
        _p("vfile_timeout_s", 2, 0.1, 10, "P0.5"),
        _p("rsp_timeout_s", 5, 0.1, 10, "P0.3 RTT"),
        _p("rsp_rtt_p99_s", 5, 0.001, 5, "P0.3"),
        _p("halt_budget_s", 2, 0.1, 2, "P0.3 halt cost"),
        _p("confirm_bound_s", 60, 10, 120, "none (fixed bound)"),
        # Phase 3 (PLAN 8.1). probe_answer_ms is also checked against 2 x the app's poll_ms at run time (the service).
        _p("probe_answer_ms", 3000, 1000, 20000, "PM2", integer=True),  # 12 polls at 250 ms
        _p("probe_frame_answer_ms", 5000, 1000, 20000, "PM4, PM7", integer=True),  # next frame end + a chunked SD write
        _p("probe_check_ms", 250, 100, 1000, "PM2", integer=True),  # at most 4 stats a second
        _p("probe_put_s", 5, 2, 30, "P0.5, PM2"),  # the cap of each small put; also P in E = t_go + P + W and F
        _p("probe_chunk_ms", 1000, 100, 5000, "PM7 (chunk_us_max)", integer=True),
        _p("probe_op_ms", 1000, 100, 5000, "PM2 (op_us_max)", integer=True),
        _p("probe_clock_margin_ms", 500, 100, 5000, "PM9", integer=True),
        _p("probe_clock_ppm", 200, 50, 1000, "none (a bound)", integer=True),
        # Default 60 s: a bottom RGB565 frame needs a 118 s deadline at the other defaults (H2 notes), so EVERY frame is
        # refused PROBE_FRAME_TOO_SLOW until PM5 calibrates the throughput or Guy raises this (the range allows up to 120).
        # That is the plan's intended cautious default (PLAN 5), not a bug.
        _p("probe_frame_max_s", 60, 10, 120, "PM5"),
        _p("probe_hush_max_s", 600, 1, 600, "none (a bound)", integer=True),  # a forgotten hush ends by itself in 10 min
        _p("stimuli_display", 0, 0, 8, "none (the Mac display for n3ds_show_picture: 1 to 8, 0 = none configured)", integer=True),  # K15
    )
}

TESTED_LUMA = "v13.4"  # rule 13: the version the plan was checked against

FLAG_NAMES: tuple[str, ...] = (
    "shot_contexts",
    "gdb_attach",
    "gdb_read_running",
    "gdb_kill",
    "gdb_launch_vrun",  # retired by LAUNCH-FIX LF-5: kept for old ledgers, no tool requires it
    "link_launch_app",  # LF-5: APP_LAUNCH runs the app in the foreground, catch stops it before main (a close is refused: close from HOME); set only from a passed R2-R5 ledger
    "home_navigation",
    "camera",
    "camera_closed_check",
    "attach_foreign",
    "tested_luma",
    "menu_inert_keys",  # Phase 2: the buttons that do nothing while the Rosalina menu may be open (`keys`)
    "vrun_under_menu_pauses",  # Phase 2: a new process's frame counter is trusted under a deferred menu
    "probe_files",  # Phase 3: the debug probe's tools over the SD files (status, counters, log, hush)
    "probe_frame",  # Phase 3: n3ds_probe_frame (needs probe_files)
    "probe_memory",  # Phase 3: n3ds_probe_mem (needs gdb_attach)
    "vfile_nodelay",  # Amendment 1: TCP_NODELAY on the vFile socket (P0.5n); the throughput's source must agree
    "gdb_break",  # K6 (R3): the break and watch tools (n3ds_break, n3ds_watchpoint, n3ds_continue, n3ds_step_over_break); off by default
    "gdb_break_any",  # K18 (R3.2): the break tools also in a title with no clean build record, by address and the process map; needs gdb_break
    "log_read_running",  # K7-3 (K7-1 ruling): recipes may read a log while the app runs (the held-log order is reported, not enforced)
)


@dataclass(frozen=True)
class FlagState:
    """A flag's effective state; ``note`` says why it is off when the file tried to turn it on."""

    on: bool = False
    cleared: str = ""
    note: str = ""
    versions: tuple[str, ...] = ()  # tested_luma only: the Luma versions RESULTS.md cleared
    keys: tuple[str, ...] = ()  # menu_inert_keys only: the button names RESULTS.md cleared as inert under the menu
    contexts: tuple[str, ...] = ()  # shot_contexts only: the contexts (besides test_app and home) a shot is cleared in


@dataclass(frozen=True)
class ParamValue:
    """A parameter's effective value and where it came from (``default`` or ``file``)."""

    value: float
    source: str


class Calibration:
    """The loaded calibration: ``param``, ``flag``, ``inert``, ``reason``, ``digest``.

    Implements ``server.facade.CalibrationFacade``. Build with ``load_calibration``.
    """

    def __init__(
        self,
        *,
        path: Path,
        inert: bool,
        reason: str,
        digest: str,
        params: Mapping[str, ParamValue],
        flags: Mapping[str, FlagState],
        sources: Mapping[str, str] | None = None,
    ) -> None:
        self.path = path
        self.inert = inert
        self.reason = reason
        self.digest = digest
        self._params = dict(params)
        self._flags = dict(flags)
        self._sources = dict(sources or {})

    def source_note(self, name: str) -> str | None:
        """The probe note ``calibrate`` kept for parameter ``name`` (the file's ``[sources]``), or None."""
        return self._sources.get(name)

    def as_inert(self, reason: str) -> Calibration:
        """Return an inert copy (defaults, every flag off) that says why: used when the file is not confirmed."""
        return _inert(self.path, reason, self.digest)

    def param(self, name: str) -> float:
        """Return the effective value of parameter ``name`` (KeyError for an unknown one)."""
        return self._params[name].value

    def flag(self, name: str) -> bool:
        """Return True only when flag ``name`` is cleared on (KeyError for an unknown one)."""
        return self._flags[name].on

    def flag_list(self, name: str) -> tuple[str, ...]:
        """The list a cleared flag carries: ``contexts`` of ``shot_contexts``, ``keys`` of ``menu_inert_keys``,
        ``versions`` of ``tested_luma``; empty when the flag is off or carries none (KeyError for an unknown flag)."""
        state = self._flags[name]
        if not state.on:
            return ()
        return {"shot_contexts": state.contexts, "menu_inert_keys": state.keys, "tested_luma": state.versions}.get(name, ())

    def accepted_luma(self) -> tuple[str, ...]:
        """Return the Luma versions the gate accepts: v13.4, plus the ``tested_luma`` flag's ``versions`` when cleared."""
        state = self._flags["tested_luma"]
        return (TESTED_LUMA, *state.versions) if state.on else (TESTED_LUMA,)

    def describe(self) -> dict[str, Any]:
        """Return params (value + source) and flags (on, cleared, note) as JSON-ready dicts."""
        return {
            "path": str(self.path),
            "inert": self.inert,
            "reason": self.reason,
            "digest": self.digest,
            "params": {n: {"value": v.value, "source": v.source} for n, v in self._params.items()},
            "flags": {n: {"on": f.on, "cleared": f.cleared, "note": f.note, "versions": list(f.versions),
                          "keys": list(f.keys), "contexts": list(f.contexts)}
                      for n, f in self._flags.items()},
        }


def default_params() -> dict[str, ParamValue]:
    """Return every parameter at its default."""
    return {name: ParamValue(spec.default, "default") for name, spec in PARAM_SPECS.items()}


def default_flags() -> dict[str, FlagState]:
    """Return every flag off."""
    return {name: FlagState() for name in FLAG_NAMES}


def _inert(path: Path, reason: str, digest: str = "") -> Calibration:
    return Calibration(path=path, inert=True, reason=reason, digest=digest,
                       params=default_params(), flags=default_flags())  # fmt: skip


def calibration_path(console_id: str = ONE_CONSOLE_ID) -> Path:
    """Return the calibration file's path: inside the console's state folder (``n1``: the state dir itself)."""
    return console_state_dir(console_id) / CALIBRATION_FILE


def load_console_calibration(console_id: str) -> Calibration:
    """Load the calibration of console ``console_id``; never raises.

    An id other than ``n1`` with no file gets every parameter at its default and every flag off, not inert: a new
    console works without a file, and no clearance of another console reaches it. Everything else is
    ``load_calibration``: ``n1`` without a file, and any file that is there but unreadable or refused, stay inert.
    """
    path = calibration_path(console_id)
    if console_id != ONE_CONSOLE_ID:
        try:
            path.lstat()  # not ``exists()``: a dangling link or a folder we cannot look into is not "no file"
        except FileNotFoundError:
            return Calibration(path=path, inert=False, reason="", digest="", params=default_params(), flags=default_flags())
        except OSError:
            pass  # ``load_calibration`` says why
    return load_calibration(path)


class CalibrationError(ValueError):
    """The file is refused as a whole; the text is the reason shown in status."""


def _check_param(spec: ParamSpec, raw: object) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise CalibrationError(f"{spec.name} must be a number")
    if isinstance(raw, float) and not math.isfinite(raw):
        raise CalibrationError(f"{spec.name} is not finite")
    if spec.integer and isinstance(raw, float) and not raw.is_integer():
        raise CalibrationError(f"{spec.name} must be a whole number")
    value = int(raw) if spec.integer else float(raw)
    if spec.low is not None and value < spec.low:
        raise CalibrationError(f"{spec.name}={value} below its safety range (>= {spec.low})")
    if spec.high is not None and value > spec.high:
        raise CalibrationError(f"{spec.name}={value} above its safety range (<= {spec.high})")
    return value


def validate_param(name: str, raw: object) -> float:
    """Return parameter ``name``'s value checked against its type and safety range (the loader's own check).

    Raises ``CalibrationError`` for an unknown name, a wrong type, a non-finite number or a value out of range.
    ``calibrate`` uses this so the ranges live in one place.
    """
    spec = PARAM_SPECS.get(name)
    if spec is None:
        raise CalibrationError(f"unknown parameter {name!r}")
    return _check_param(spec, raw)


def _read_params(table: object) -> dict[str, ParamValue]:
    if not isinstance(table, dict):
        raise CalibrationError("[params] must be a table")
    params = default_params()
    for name, raw in table.items():
        params[name] = ParamValue(validate_param(name, raw), "file")
    return params


def _read_sources(table: object) -> dict[str, str]:
    if not isinstance(table, dict):
        raise CalibrationError("[sources] must be a table")
    out: dict[str, str] = {}
    for name, raw in table.items():
        if name not in PARAM_SPECS:
            raise CalibrationError(f"[sources] names the unknown parameter {name!r}")
        if not isinstance(raw, str) or _SOURCE_RE.fullmatch(raw) is None:
            raise CalibrationError(f"[sources] {name} must be a text of 1 to 80 printable characters")
        out[name] = raw
    return out


def _valid_stamp(text: str) -> bool:
    """True for ``RESULTS.md <yyyy-mm-dd>`` with a real calendar date."""
    match = _CLEARED_RE.fullmatch(text)
    if match is None:
        return False
    try:
        dt.date.fromisoformat(match.group(1))
    except ValueError:
        return False
    return True


def _read_names(flag: str, field_name: str, raw: dict, pattern: re.Pattern[str] | None, *, required: bool) -> tuple[str, ...]:
    """A flag's list of names: ``contexts`` match ``pattern``; ``keys`` (pattern None) are button names."""
    from threeds_mcp.buttons import BUTTONS  # late: keeps the calibration module import-light

    values = raw.get(field_name, [] if not required else None)
    if not isinstance(values, list) or (required and not values) or len(values) > 64:
        raise CalibrationError(f"flag {flag} needs {field_name} = [...] (a list of at most 64 names{', not empty' if required else ''})")
    for value in values:
        ok = isinstance(value, str) and (value in BUTTONS if pattern is None else pattern.fullmatch(value) is not None)
        if not ok:
            raise CalibrationError(f"flag {flag}: {field_name} entry {value!r} is not a valid name")
    return tuple(dict.fromkeys(values))


def _read_flag(name: str, raw: object) -> FlagState:
    if not isinstance(raw, dict):
        raise CalibrationError(f"flag {name!r} must be a table with `on` and `cleared`")
    allowed = {"on", "cleared"} | ({_LIST_KEY[name]} if name in _LIST_KEY else set())
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise CalibrationError(f"flag {name!r} has unknown keys {unknown}")
    cleared = raw.get("cleared", "")
    on = raw.get("on", False)
    if on is not True:
        note = "" if on is False else "`on` is not the literal true: off"
        return FlagState(False, str(cleared) if isinstance(cleared, str) else "", note)
    if not isinstance(cleared, str) or not _valid_stamp(cleared):
        return FlagState(False, "", 'on = true without cleared = "RESULTS.md <yyyy-mm-dd>": off')
    if name == "shot_contexts":
        return FlagState(True, cleared, "", contexts=_read_names(name, "contexts", raw, _CONTEXT_RE, required=False))
    if name == "menu_inert_keys":
        return FlagState(True, cleared, "", keys=_read_names(name, "keys", raw, None, required=True))
    if name != "tested_luma":
        return FlagState(True, cleared, "")
    versions = raw.get("versions")
    if not isinstance(versions, list) or not versions or not all(
        isinstance(v, str) and _LUMA_RE.fullmatch(v) for v in versions
    ):
        raise CalibrationError('flag tested_luma needs versions = ["v13.x", ...], each like "v13.4" or "v13.4.1"')
    return FlagState(True, cleared, "", tuple(versions))


def _read_flags(table: object) -> dict[str, FlagState]:
    if not isinstance(table, dict):
        raise CalibrationError("[flags] must be a table")
    flags = default_flags()
    for name, raw in table.items():
        if name not in flags:
            raise CalibrationError(f"unknown flag {name!r}")
        flags[name] = _read_flag(name, raw)
    return flags


def load_calibration(path: Path | None = None, *, check_throughput_source: bool = True) -> Calibration:
    """Load the calibration file; never raises. No file, or any refusal, gives an inert result.

    A file whose ``[sources]`` names a ``P0.5n`` arm for ``vfile_throughput_bps`` that the ``vfile_nodelay`` flag does not
    match is refused (``throughput_source_refusal``), so the acceptance question never sees it. ``calibrate`` alone passes
    ``check_throughput_source=False``: it cannot know the flag, which is set by hand afterwards."""
    target = path or calibration_path()
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        return _inert(target, "no calibration file: the server is inert until RESULTS.md writes one")
    except OSError as exc:
        return _inert(target, f"calibration file unreadable: {exc}")
    digest = hashlib.sha256(raw).hexdigest()
    try:
        data = tomllib.loads(raw.decode("utf-8"))
        extra = sorted(set(data) - {"params", "flags", "sources"})
        if extra:
            raise CalibrationError(f"unknown top-level keys {extra}")
        params = _read_params(data.get("params", {}))
        flags = _read_flags(data.get("flags", {}))
        sources = _read_sources(data.get("sources", {}))
        if check_throughput_source and THROUGHPUT_PARAM in sources and THROUGHPUT_PARAM in data.get("params", {}):
            refusal = throughput_source_refusal(flags["vfile_nodelay"].on, sources[THROUGHPUT_PARAM])
            if refusal is not None:
                raise CalibrationError(refusal)
    except RecursionError:
        return _inert(target, "calibration file is nested too deeply", digest)
    except (tomllib.TOMLDecodeError, UnicodeDecodeError) as exc:
        return _inert(target, f"calibration file is not valid TOML: {exc}", digest)
    except CalibrationError as exc:
        return _inert(target, f"calibration file refused: {exc}", digest)
    return Calibration(path=target, inert=False, reason="", digest=digest, params=params, flags=flags, sources=sources)
