"""AT6: ``n3ds_sheet``, a local tool. It reads an app's sheet file and the stored runs and says per row passed, failed or open,
and which row comes next. It sends nothing to the console, starts no run and writes no file."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio

from threeds_mcp.recipes.session import RecipeServices
from threeds_mcp.recipes.sheet import PASSED, Row, Sheet, SheetError, SheetResult, find_sheet, judge, read_sheet, sheet_build
from threeds_mcp.run.results import read_regular
from threeds_mcp.runcli.codes import Outcome
from threeds_mcp.runcli.reportmode import ReportRefused, report_runs_with_sha
from threeds_mcp.server.results import Reason, ToolResult, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

STAMP = re.compile(r"\d{8}T\d{6}Z")
_APP = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
RUNS_MAX = 400  # the newest run folders read per call
FILES_MAX = 8  # evidence files listed per kind
HASH_CAP = 64 << 20
DAY_S = 24 * 3600
# What each evidence kind is, in a run folder (paths relative to it; ``*.png`` is the folder's own screenshots).
KIND_FILES = {"log": ("transcript.jsonl",), "shots": ("*.png",), "values": ("results.json",), "hash": ("recipe/recipe.sha256",)}


class _Snapshot:
    """The loader read once: ``report_runs_with_sha`` lists and reads every recipe on each call, and one call per run folder would
    repeat that (and could answer differently if a file changed between two of them)."""

    def __init__(self, loader: Any) -> None:
        self._listing = loader.listing()
        self._loader = loader
        self._found: dict[tuple[str, str], Any] = {}

    def listing(self) -> list[Any]:
        return list(self._listing)

    def find(self, app: str, name: str) -> Any:
        if (app, name) not in self._found:
            self._found[(app, name)] = self._loader.find(app, name)
        return self._found[(app, name)]


def _since(value: str, now: float) -> str:
    if value:
        if STAMP.fullmatch(value) is None:
            raise SheetError("since must be exactly YYYYMMDDTHHMMSSZ (UTC), or empty for the last 24 hours", code="bad_argument")
        return value
    return dt.datetime.fromtimestamp(now - DAY_S, dt.UTC).strftime("%Y%m%dT%H%M%SZ")


def read_runs(root: Path, loader: Any, keys: set[str], since: str) -> list[Outcome]:
    """The outcomes of the run folders at or after ``since`` (by the stamp in the name), oldest first, only for recipes in ``keys``."""
    try:
        names = sorted(n for n in os.listdir(root) if STAMP.fullmatch(n[:16]) and n[:16] >= since)
    except OSError:
        return []
    snap = _Snapshot(loader)
    out: list[Outcome] = []
    for name in names[-RUNS_MAX:]:
        try:
            found, _shas = report_runs_with_sha([name], root, snap)
        except ReportRefused:
            continue
        out.extend(o for o in found if o.key in keys)
    return out


def _files(folder: Path, kind: str) -> list[Path]:
    out: list[Path] = []
    for pattern in KIND_FILES[kind]:
        out.extend(sorted(folder.glob(pattern)) if "*" in pattern else [folder / pattern])
    return out[:FILES_MAX]


def _sha(path: Path) -> str | None:
    try:
        return hashlib.sha256(read_regular(path, HASH_CAP)).hexdigest()
    except OSError:
        return None


def collect_evidence(root: Path, row: Row, run: str) -> tuple[list[dict[str, str]], list[str]]:
    """Evidence of ``run`` for the kinds ``row`` names: ``[{kind, file, sha256}]`` and the kinds with no readable file."""
    found: list[dict[str, str]] = []
    lacking: list[str] = []
    folder = root / run
    for kind in row.evidence:
        have = 0
        for path in _files(folder, kind) if run else []:
            digest = _sha(path)
            if digest is not None:
                found.append({"kind": kind, "file": path.relative_to(folder).as_posix(), "sha256": digest})
                have += 1
        if not have:
            lacking.append(kind)
    return found, lacking


def sheet_answer(sheet: Sheet, runs: list[Outcome], root: Path, build: str, latched: str | None) -> tuple[SheetResult, dict[str, list[dict[str, str]]]]:
    """Judge twice: once to find each row's deciding run, then again with the evidence that run lacks."""
    first = judge(sheet, runs, build, latched)
    evidence: dict[str, list[dict[str, str]]] = {}
    missing: dict[str, list[str]] = {}
    rows = {r.id: r for r in sheet.rows}
    for res in first.rows:
        row = rows[res.id]
        if row.evidence and res.run:
            evidence[res.id], lacking = collect_evidence(root, row, res.run)
            if lacking:
                missing[res.id] = lacking
    return (judge(sheet, runs, build, latched, missing) if missing else first), evidence


def build_sheet_tool(services: Callable[[], RecipeServices], console: Any) -> list[ToolSpec]:
    """The ``n3ds_sheet`` tool. ``services`` is called per use; ``console`` gives the runs folder and the clock."""

    def work(app: str, since: str, build: str, latched: str | None, root: Path, now: float, loader: Any) -> ToolResult:
        try:
            if _APP.fullmatch(app) is None:
                raise SheetError("app must be 1 to 32 characters of a-z 0-9 _ -", code="bad_argument")
            wanted = _since(since, now)
            sheet = read_sheet(find_sheet(loader, app), app)
        except SheetError as exc:
            return refused(Reason.BAD_ARGUMENT if exc.code in {"bad_argument", "none", "ambiguous"} else Reason.RECIPE_INVALID, exc.text)
        keys = {f"{sheet.app}/{r.recipe}" for r in sheet.rows if r.recipe}
        runs = read_runs(root, loader, keys, wanted)
        result, evidence = sheet_answer(sheet, runs, root, build or sheet_build(sheet, runs), latched)
        lines = [f"{r.id}  {r.verdict}  {r.why}" for r in result.rows]
        lines.append(f"next: {result.next}" if result.next else f"next: none ({result.next_why})")
        rows = [{"id": r.id, "recipe": r.recipe, "verdict": r.verdict, "why": r.why, "runs": r.runs, "older_build_runs": r.older,
                 "run": r.run, "evidence": evidence.get(r.id, [])} for r in result.rows]  # fmt: skip
        done = sum(1 for r in result.rows if r.verdict == PASSED)
        head = f"{sheet.app}: {done} of {len(result.rows)} rows passed (build {result.build or 'not identified'}, since {wanted})"
        return ok(head + "\n" + "\n".join(lines), rows=rows, next=result.next, next_why=result.next_why, build=result.build, since=wanted)

    async def n3ds_sheet(app: str, since: str = "", build: str = "") -> ToolResult:
        """Read an app's test sheet (<app>.sheet.toml beside its recipe folder) and the stored runs, and say per row passed,
        failed or open, and which row comes next. The newest run of a row on this build decides. A row with a person's part is
        never passed here. `since` is YYYYMMDDTHHMMSSZ (UTC; empty is the last 24 hours); `build` empty takes the newest build
        seen. Sends nothing to the console and writes nothing. After a one-off failure start the row's recipe by its name; the
        new run then decides."""
        try:
            svc = services()
            clock = console.clock
            stamp = clock.console_time()
            now = stamp.utc if stamp is not None else clock.wall()
            root = getattr(console.run, "runs_root", None)
            if root is None:
                return failed(Reason.INTERNAL, "the runs folder is not known")
            latched = svc.gate.latch_reason()
            return await anyio.to_thread.run_sync(work, app, since, build, latched, Path(root), now, svc.loader())
        except Exception as exc:  # noqa: BLE001 - a local reader never ends the server
            return failed(Reason.INTERNAL, f"sheet failed: {type(exc).__name__}")

    return [ToolSpec("n3ds_sheet", n3ds_sheet, Kind.LOCAL, n3ds_sheet.__doc__ or "", read_only=True)]
