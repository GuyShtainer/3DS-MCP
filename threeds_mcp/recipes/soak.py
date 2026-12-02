"""K23 (A6): the soak run's data. ``soak_pass_entry`` is one line of ``recipe/soak-passes.jsonl`` (built by the runner after each
``[[repeat]]`` pass from the pass's own step records); ``n3ds_soak_summary`` (LOCAL, sends nothing) reads that file and writes
``recipe/soak-summary.json``: frame p50 and p99 per pass, the heap high-water mark and its slope per 10 minutes, the battery level
and drop, the hang verdicts and the late passes. No console is touched."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.recipes import evidence
from threeds_mcp.run import evidence as run_evidence
from threeds_mcp.run.diff import DiffError, run_folder
from threeds_mcp.run.results import percentile_by_bin
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

HIST_ORDER = ("<15", "<17.5", "<20", "<25", "<33.5", "<50", ">=50")  # the probe's bins in order (appprobe.service.HIST_LABELS)
PASSES_MAX = 120  # the most passes a recipe has (schema.REPEAT_TIMES); a longer file is not ours
SLOPE_WINDOW_S = 600.0  # the heap slope is bytes per 10 minutes


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _find(data: Mapping[str, Any], key: str) -> Any:
    """``key`` at the top of a probe result or inside its ``counters`` table."""
    if key in data:
        return data[key]
    inner = data.get("counters")
    return inner.get(key) if isinstance(inner, Mapping) else None


def _hist(raw: Any) -> list[int] | None:
    """The seven bin counts in ``HIST_ORDER``, from the probe's ``hist_ms`` table (or a list of seven)."""
    if isinstance(raw, Mapping):
        counts = [_int(raw.get(label, 0)) for label in HIST_ORDER]
    elif isinstance(raw, Sequence) and not isinstance(raw, str) and len(raw) == len(HIST_ORDER):
        counts = [_int(v) for v in raw]
    else:
        return None
    return None if any(c is None or c < 0 for c in counts) else [int(c) for c in counts if c is not None]


def _ints(raw: Any, most: int = 3) -> list[int] | None:
    """Up to ``most`` non-negative ints from a list or tuple (``mem_free`` is application, system, base); None when it is anything else."""
    if not isinstance(raw, (list, tuple)) or not 0 < len(raw) <= most:
        return None
    nums = [_int(v) for v in raw]
    return None if any(n is None or n < 0 for n in nums) else [int(n) for n in nums if n is not None]


def _shots(data: Mapping[str, Any], folder: Path | None) -> list[dict[str, str]]:
    """The reply's ``paths`` is ``{screen: path}`` (a list of paths is read the same way). A file is read only when its path is
    absolute and inside the run ``folder``; anything else keeps its name and an empty hash, and is never opened."""
    raw = data.get("paths")
    items = raw.values() if isinstance(raw, Mapping) else (raw if isinstance(raw, (list, tuple)) else ())
    root = folder.resolve() if folder is not None else None
    out: list[dict[str, str]] = []
    for item in items:
        path = Path(str(item))
        digest = ""
        if root is not None and path.is_absolute():
            try:
                real = path.resolve()
                if real.is_relative_to(root) and real.is_file():
                    digest = hashlib.sha256(real.read_bytes()).hexdigest()
            except OSError:
                digest = ""
        out.append({"name": path.name, "sha256": digest})
    return out


def soak_pass_entry(k: int, late: bool, t_s: float, records: Sequence[Any], times: int = 0, folder: Path | None = None) -> dict[str, Any]:
    """One pass's line: its number, whether it started late, seconds since pass 0 began, each step's class, and the numbers its
    observe steps returned (probe counters, hang verdict, battery, screenshot names with their SHA-256)."""
    entry: dict[str, Any] = {"pass": k, "of": times, "late": late, "t_s": round(float(t_s), 1),
                             "steps": [{"id": r.id, "do": r.do, "class": r.cls.name} for r in records]}  # fmt: skip
    for r in records:
        data: Mapping[str, Any] = r.data if isinstance(r.data, Mapping) else {}
        if r.do == "expect_probe":
            hist = _hist(data.get("hist_ms"))
            probe = {"frames": _int(data.get("frames")), "frame_us_max": _int(data.get("frame_us_max")), "hist": hist,
                     "heap_high_water": _int(_find(data, "heap_high_water")), "mem_free": _ints(_find(data, "mem_free")),
                     "ndsp_dry": _int(_find(data, "ndsp_dry"))}  # fmt: skip
            if any(v is not None for v in probe.values()):
                entry["probe"] = probe
        elif r.do == "hang":
            entry["hang"] = {"hung": data.get("hung") if isinstance(data.get("hung"), bool) else None, "source": str(data.get("source", ""))[:40],
                             "class": r.cls.name}
        elif r.do == "wait_global":  # A6: a wait read by interrupt halts the app, so that pass's frame p99 is disturbed
            # Over-mark, never under-mark: only OK and FAILED wait_timeout carry read_mode, but a catch_stopped, catch_lost or
            # gdb_unavailable failure came after polls that may have halted the app. Only a REFUSED step (no poll) and a "running" read are clean.
            if r.cls.name != "REFUSED" and data.get("read_mode") != "running":
                entry["interrupt_wait"] = True
        elif r.do == "preflight":
            entry["battery"] = {"pct": _int(data.get("battery_pct")), "charging": data.get("charging") if isinstance(data.get("charging"), bool) else None}
        elif r.do == "screenshot":
            entry["shots"] = _shots(data, folder)
    return entry


def _slope_per_10min(points: Sequence[tuple[float, int]]) -> float | None:
    """Least-squares slope of (seconds, bytes), per 10 minutes; None with fewer than two distinct times."""
    n = len(points)
    if n < 2:
        return None
    mean_t = sum(t for t, _ in points) / n
    mean_v = sum(v for _, v in points) / n
    var = sum((t - mean_t) ** 2 for t, _ in points)
    if var <= 0:
        return None
    return round(sum((t - mean_t) * (v - mean_v) for t, v in points) / var * SLOPE_WINDOW_S, 1)


def summarise(entries: Sequence[Mapping[str, Any]], run: str) -> dict[str, Any]:
    """The soak summary of ``entries`` (the parsed ``soak-passes.jsonl`` lines, in order)."""
    frames: list[dict[str, Any]] = []
    prev: list[int] | None = None
    heap: list[tuple[float, int]] = []
    battery: list[int] = []
    hang_checks = 0
    hangs: list[int] = []
    unchecked: list[dict[str, Any]] = []
    for e in entries:
        k = e.get("pass")
        probe = e.get("probe") or {}
        hist = probe.get("hist")
        if hist is not None:
            delta = hist if prev is None or any(c < p for c, p in zip(hist, prev, strict=True)) else [c - p for c, p in zip(hist, prev, strict=True)]
            frames.append({"pass": k, "frames": sum(delta), "p50_us": percentile_by_bin(delta, 50), "p99_us": percentile_by_bin(delta, 99)})
            prev = hist
        if probe.get("heap_high_water") is not None:
            heap.append((float(e.get("t_s") or 0.0), int(probe["heap_high_water"])))
        pct = (e.get("battery") or {}).get("pct")
        if isinstance(pct, int):
            battery.append(pct)
        hang = e.get("hang")
        if hang is not None:
            cls = str(hang.get("class", "OK"))
            if cls == "OK" and isinstance(hang.get("hung"), bool):
                hang_checks += 1
                if hang["hung"]:
                    hangs.append(k)
            else:  # a REFUSED or UNKNOWN hang check (or one with no verdict) is not a clean check: the summary names it
                unchecked.append({"pass": k, "class": cls})
    p99s = [f["p99_us"] for f in frames if f["p99_us"] is not None]
    times = max((int(e.get("of") or 0) for e in entries), default=0)
    late = [e.get("pass") for e in entries if e.get("late")]
    return {
        "run": run, "passes": len(entries), "of": times, "missed": max(times - len(entries), 0), "late": late,
        "frames": {"per_pass": frames, "worst_p99_us": max(p99s) if p99s else None, "bins": "p50 and p99 are bin upper edges (7 bins; the last is open)"},
        "heap": {"first": heap[0][1] if heap else None, "last": heap[-1][1] if heap else None, "slope_per_10min": _slope_per_10min(heap)},
        "battery": {"first_pct": battery[0] if battery else None, "last_pct": battery[-1] if battery else None,
                    "drop_pct": battery[0] - battery[-1] if battery else None},  # fmt: skip
        "hang": {"checks": hang_checks, "hung_passes": hangs, "not_checked": unchecked},
        "interrupt_waits": [e.get("pass") for e in entries if e.get("interrupt_wait") is True],  # the passes a wait_global by interrupt disturbed
    }  # fmt: skip


def read_passes(path: Path) -> list[dict[str, Any]]:
    """The lines of a ``soak-passes.jsonl``; ``ValueError`` for a line that is not an object or more than ``PASSES_MAX`` lines."""
    entries: list[dict[str, Any]] = []
    for line in path.read_text("utf-8").splitlines():
        if not line.strip():
            continue
        item = json.loads(line)
        if not isinstance(item, dict):
            raise ValueError("a line is not an object")
        entries.append(item)
        if len(entries) > PASSES_MAX:
            raise ValueError("too many passes")
    return entries


def soak_summary(root: Path, run: str) -> ToolResult:
    try:
        folder = run_folder(root, run)
    except DiffError as exc:
        return refused(Reason.BAD_ARGUMENT, str(exc))
    source = folder / evidence.FOLDER / evidence.SOAK_PASSES
    if not source.is_file() or source.is_symlink():
        return refused(Reason.BAD_ARGUMENT, f"run {run!r} has no {evidence.SOAK_PASSES}: it is not a soak run, or no pass ran")
    try:
        entries = read_passes(source)
    except (OSError, ValueError) as exc:
        return failed(Reason.INTERNAL, f"{evidence.SOAK_PASSES} is unreadable ({type(exc).__name__})")
    doc = summarise(entries, run)
    data = evidence.json_bytes(doc)
    try:
        run_evidence.write_evidence(run_evidence.evidence_path(folder, evidence.FOLDER, evidence.SOAK_SUMMARY), data)
    except (OSError, run_evidence.EvidenceRefused) as exc:
        return failed(Reason.INTERNAL, f"{evidence.SOAK_SUMMARY} could not be written ({type(exc).__name__})")
    frames, heap, battery = doc["frames"], doc["heap"], doc["battery"]
    text = (f"soak summary: {doc['passes']} passes, {len(doc['late'])} late, {doc['missed']} missed; worst frame p99 {frames['worst_p99_us']} us; "
            f"heap slope {heap['slope_per_10min']} bytes per 10 min; battery drop {battery['drop_pct']}; hung passes {doc['hang']['hung_passes']}; "
            f"hang not checked {doc['hang']['not_checked']}")
    return ok(text, file=evidence.SOAK_SUMMARY, sha256=evidence.sha256_hex(data), passes=doc["passes"], late=len(doc["late"]),
              missed=doc["missed"], worst_p99_us=frames["worst_p99_us"], heap_slope_per_10min=heap["slope_per_10min"],
              battery_drop_pct=battery["drop_pct"], hung_passes=doc["hang"]["hung_passes"], hang_not_checked=doc["hang"]["not_checked"])  # fmt: skip


def build_soak_tools(runs_root: Callable[[], Path]) -> list[ToolSpec]:
    """The ``n3ds_soak_summary`` tool. ``runs_root`` is the folder holding the run folders."""

    async def n3ds_soak_summary(run: str) -> ToolResult:
        """Summarise a finished soak run (its folder name) from recipe/soak-passes.jsonl and write recipe/soak-summary.json: frame
        p50 and p99 per pass (from the change in the probe's seven histogram bins, so they are bin edges), the heap high-water mark
        and its slope per 10 minutes, the battery level and drop, the hang verdicts and the late and missed passes. Sends nothing
        to the console. A soak recipe runs it as its last finally step."""
        try:
            root = runs_root()
        except Exception as exc:  # noqa: BLE001
            return failed(Reason.INTERNAL, f"soak summary failed: {type(exc).__name__}")
        return await anyio.to_thread.run_sync(soak_summary, root, run)

    return [ToolSpec("n3ds_soak_summary", n3ds_soak_summary, Kind.LOCAL, n3ds_soak_summary.__doc__ or "", read_only=False)]
