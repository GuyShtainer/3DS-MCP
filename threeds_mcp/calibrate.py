"""``calibrate``: turn the calibration block of ``docs/phase0/RESULTS.md`` into ``<state>/calibration.toml``.

RESULTS.md carries exactly one fenced block opened by the line ```` ```toml calibration ```` and closed by
```` ``` ````. Inside is a flat TOML table of parameter names (as ``calibration.PARAM_SPECS``), each value an
inline table ``{ value = <n>, source = "P0.1 ..." }``. Everything is checked with the loader's own validator, so the
safety ranges live only in ``calibration.py``. Every refusal is a fixed text (the key name at most) with exit code 2.

Each value's source is also written as data (``[sources]``), so the loader can refuse a number measured with
``TCP_NODELAY`` while the ``vfile_nodelay`` flag is off.

``calibrate`` never accepts the file: the server stays inert until ``accept-calibration`` is run with the guard open.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import stat
import tomllib
from collections.abc import Callable
from pathlib import Path
from typing import TextIO

from threeds_mcp.calibration import (
    CALIBRATION_FILE,
    PARAM_SPECS,
    THROUGHPUT_PARAM,
    CalibrationError,
    ParamSpec,
    load_calibration,
    throughput_source_refusal,
    validate_param,
)
from threeds_mcp.config import state_dir

MAX_RESULTS_BYTES = 1 << 20
MAX_SOURCE_CHARS = 80
OPENER = "```toml calibration"
CLOSER = "```"
EXIT_REFUSED = 2
INERT_NOTICE = (
    "calibrate does not accept the file: the server stays inert until "
    "`python -m threeds_mcp accept-calibration` is run with the guard open."
)

_PROBE_ID = re.compile(r"P0\.\d+[a-z]?")
_DECIMAL = re.compile(r"\d+\.\d+")
_HOSTNAME = re.compile(r"[A-Za-z][A-Za-z0-9-]*(?:\.[A-Za-z0-9-]+)+")
_PRIVACY = (
    re.compile(r"(?<![\w.])\d{1,3}(?:\.\d{1,3}){3}(?![\w.])"),  # IPv4
    re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])"),  # IPv6 and colon MACs
    re.compile(r"(?<![\w-])(?:[0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}(?![\w-])"),  # dash MAC
    _HOSTNAME,  # hostname with a dot (probe ids and decimals removed first)
    re.compile(r"\b[A-Z][A-Za-z_]+/[A-Z][A-Za-z_]+"),  # time zone Area/City
)
_PRINTABLE = re.compile(r"[\x20-\x7e]*", re.ASCII)

_replace: Callable[[str, str], None] = os.replace  # a test injects a failure here


class CalibrateRefused(Exception):
    """The block or file is refused; the text is fixed and safe to print."""


def default_results_path() -> Path:
    """Return ``docs/phase0/RESULTS.md`` of the repo the package lives in."""
    return Path(__file__).resolve().parents[1] / "docs" / "phase0" / "RESULTS.md"


def read_results(path: Path) -> bytes:
    """Return the file's bytes: a regular file (no symlink), at most 1 MiB."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        raise CalibrateRefused("RESULTS.md cannot be opened (missing, unreadable or a symlink)") from None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise CalibrateRefused("RESULTS.md is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            data = handle.read(MAX_RESULTS_BYTES + 1)
    finally:
        os.close(fd)
    if len(data) > MAX_RESULTS_BYTES:
        raise CalibrateRefused("RESULTS.md is larger than 1 MiB")
    return data


def extract_block(text: str) -> str:
    """Return the body of the one ``toml calibration`` block; refuse zero, several or an unterminated one."""
    lines = text.splitlines()
    openers = [i for i, line in enumerate(lines) if line.rstrip() == OPENER]
    if not openers:
        raise CalibrateRefused("RESULTS.md has no calibration block")
    if len(openers) > 1:
        raise CalibrateRefused("RESULTS.md has more than one calibration block")
    body: list[str] = []
    for line in lines[openers[0] + 1 :]:
        if line.rstrip() == CLOSER:
            return "\n".join(body) + "\n"
        body.append(line)
    raise CalibrateRefused("the calibration block is not closed")


def _check_source(name: str, source: object) -> str:
    if not isinstance(source, str) or not source.strip():
        raise CalibrateRefused(f"{name}: source is missing")
    if len(source) > MAX_SOURCE_CHARS or _PRINTABLE.fullmatch(source) is None:
        raise CalibrateRefused(f"{name}: source is longer than {MAX_SOURCE_CHARS} printable characters or has others")
    no_probe_ids = _PROBE_ID.sub(" ", source)
    no_decimals = _DECIMAL.sub(" ", no_probe_ids)  # only the hostname pattern needs plain decimals out of the way
    if any(p.search(no_decimals if p is _HOSTNAME else no_probe_ids) for p in _PRIVACY):
        raise CalibrateRefused(f"{name}: source looks like an address, hostname or time zone")
    return source.strip()


def parse_block(body: str) -> dict[str, tuple[float, str]]:
    """Return ``{name: (checked value, source)}`` or raise ``CalibrateRefused``."""
    try:
        table = tomllib.loads(body)
    except (tomllib.TOMLDecodeError, RecursionError):
        raise CalibrateRefused("the calibration block is not valid TOML") from None
    if not table:
        raise CalibrateRefused("the calibration block is empty")
    out: dict[str, tuple[float, str]] = {}
    for name, raw in table.items():
        if name not in PARAM_SPECS:
            raise CalibrateRefused(f"unknown key {name!r}")
        if isinstance(raw, dict):
            if set(raw) - {"value", "source"}:
                raise CalibrateRefused(f"{name}: only `value` and `source` are allowed")
            if "value" not in raw:
                raise CalibrateRefused(f"{name}: value is missing")
            number, source = raw["value"], _check_source(name, raw.get("source"))
        else:
            raise CalibrateRefused(f"{name}: needs {{ value = <n>, source = \"P0.x note\" }} (every value names its probe)")
        try:
            out[name] = (validate_param(name, number), source)
        except CalibrationError:
            raise CalibrateRefused(f"{name}: wrong type, not finite or outside its safety range") from None
    return out


def render(values: dict[str, tuple[float, str]], results_sha256: str) -> str:
    """Return the text of ``calibration.toml`` for the checked values.

    The source of each value is also written as data (``[sources]``, a TOML string), not only as the ``# comment``: the
    loader reads it back, so a number measured with ``TCP_NODELAY`` cannot be used while ``vfile_nodelay`` is off."""
    lines = [
        "# Written by `python -m threeds_mcp calibrate`; used only after `accept-calibration`.",
        f"# RESULTS.md SHA-256: {results_sha256}",
        "",
        "[params]",
    ]
    for name, (value, source) in values.items():
        lines.append(f"{name} = {value!r}  # {source}")
    lines += ["", "[sources]"]
    for name, (_value, source) in values.items():
        lines.append(f"{name} = {json.dumps(source)}")  # source is printable ASCII, so JSON escapes are TOML escapes
    return "\n".join(lines) + "\n"


def nodelay_notice(values: dict[str, tuple[float, str]]) -> str | None:
    """A line for the operator when the file just written cannot be used until ``vfile_nodelay`` is set by hand."""
    entry = values.get(THROUGHPUT_PARAM)
    if entry is None or throughput_source_refusal(False, entry[1]) is None:
        return None
    return (
        f"note: {THROUGHPUT_PARAM} comes from {entry[1]!r}, so the server stays inert until the vfile_nodelay flag is "
        "cleared in calibration.toml (`[flags.vfile_nodelay]`, on = true, cleared = \"RESULTS.md <date>\")."
    )


def write_atomic(directory: Path, text: str) -> Path:
    """Write ``calibration.toml`` into ``directory``: temp file, 0600, fsync, rename, directory fsync."""
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / CALIBRATION_FILE
    temp = directory / f".{CALIBRATION_FILE}.{os.getpid()}.tmp"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(temp, flags, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        # calibrate cannot know the vfile_nodelay flag (it is set by hand afterwards), so the throughput-source rule is
        # left to the real load; everything else about the file must load now
        if load_calibration(temp, check_throughput_source=False).inert:
            raise CalibrateRefused("the written file does not load; nothing was changed")
        _replace(str(temp), str(target))
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise
    dir_fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return target


def _range(spec: ParamSpec) -> str:
    low = "-" if spec.low is None else f"{spec.low:g}"
    high = "-" if spec.high is None else f"{spec.high:g}"
    return f"{low}..{high}"


def run_calibrate(results: Path | None, dry_run: bool, out: TextIO, err: TextIO) -> int:
    """Run the command; return 0 on success and 2 on a refusal."""
    path = (results or default_results_path()).absolute()
    try:
        data = read_results(path)
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            raise CalibrateRefused("RESULTS.md is not UTF-8") from None
        values = parse_block(extract_block(text))
        digest = hashlib.sha256(data).hexdigest()
        if dry_run:
            print(f"{'key':<24}{'value':>10}{'default':>10}  {'range':<14}source", file=out)
            for name, (value, source) in values.items():
                spec = PARAM_SPECS[name]
                print(f"{name:<24}{value!r:>10}{spec.default:>10g}  {_range(spec):<14}{source}", file=out)
            print("dry run: nothing written", file=out)
            notice = nodelay_notice(values)
            if notice:
                print(notice, file=out)
        else:
            try:
                target = write_atomic(state_dir(), render(values, digest))
            except OSError:
                raise CalibrateRefused("calibration.toml could not be written; the old file is unchanged") from None
            print(f"wrote {target}", file=out)
            notice = nodelay_notice(values)
            if notice:
                print(notice, file=out)
    except CalibrateRefused as exc:
        print(f"3ds-mcp: calibrate refused: {exc}", file=err)
        return EXIT_REFUSED
    print(INERT_NOTICE, file=out)
    return 0
