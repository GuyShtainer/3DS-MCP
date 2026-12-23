"""AT6: ``n3ds_sheet``, a local tool. It reads an app's sheet file and the stored runs and says per row passed, failed or open,
and which row comes next. It sends nothing to the console, starts no run and writes no file."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any, NamedTuple

import anyio

from threeds_mcp.recipes.schema import RecipeError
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
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_APP_LOG = re.compile(r"[0-9a-f]{12}-.+")  # ``files/tools.py`` saves an app's log as ``files/<12 hex>-<name>``
_READ_STEPS = frozenset({"expect_memory", "expect_probe", "var", "hold"})  # the steps whose check holds a value read from the app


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
    return _stamp(now - DAY_S)


def _stamp(unix_s: float) -> str:
    return dt.datetime.fromtimestamp(unix_s, dt.UTC).strftime("%Y%m%dT%H%M%SZ")


class RunsUnreadable(Exception):
    """The runs folder exists but cannot be listed; the text has no path."""


def _order(name: str) -> tuple[str, int, str]:
    """Run folders in time order: the stamp, then the collision number at the end (a first folder has none; ``-11`` is after ``-2``)."""
    tail = re.search(r"-(\d{1,4})$", name)
    return (name[:16], int(tail.group(1)) if tail else 1, name)


class Skipped(NamedTuple):
    """Run folders ``read_runs`` left out. They change no verdict; the reply names each count that is not 0."""

    older: int = 0  # beyond the newest ``RUNS_MAX``
    unreadable: int = 0  # ``report_runs_with_sha`` refused it (an emulator run, an unsafe folder)
    other_recipe: int = 0  # its recipe sha256 is none the loader holds now
    future: int = 0  # stamped more than a day after the host's clock: it would stay the newest for good

    def lines(self) -> list[str]:
        texts = (
            (self.older, f"older run folders not read (limit {RUNS_MAX})"),
            (self.unreadable, "run folders could not be read as console runs"),
            (self.other_recipe, "runs of recipes that are not on this computer in that version are not counted"),
            (self.future, "run folders are stamped more than a day in the future and are not counted"),
        )
        return [f"{count} {text}" for count, text in texts if count]


def _shas_held(loader: Any) -> set[str]:
    out: set[str] = set()
    for entry in loader.listing():
        if entry.status == "ok" and entry.app and entry.name:
            try:
                out.add(loader.find(entry.app, entry.name).sha256)
            except RecipeError:
                continue
    return out


def read_runs(root: Path, loader: Any, keys: set[str], since: str, now: float) -> tuple[list[Outcome], list[Outcome], Skipped]:
    """``(inside, before, skipped)``: the outcomes of the run folders at or after ``since`` (by the stamp in the name) and of the earlier ones that
    are among the newest ``RUNS_MAX``, each oldest first, only for recipes in ``keys``. A missing folder is no runs;
    ``RunsUnreadable`` for any other failure."""
    try:
        names = sorted((n for n in os.listdir(root) if STAMP.fullmatch(n[:16])), key=_order)
    except FileNotFoundError:
        return [], [], Skipped()
    except OSError as exc:
        raise RunsUnreadable("the runs folder cannot be read (" + type(exc).__name__ + ")") from None
    latest = _stamp(now + DAY_S)
    found_names = len(names)
    names = [n for n in names if n[:16] <= latest]
    snap = _Snapshot(loader)
    inside: list[Outcome] = []
    before: list[Outcome] = []
    held = _shas_held(snap)
    unreadable = other = 0
    for name in names[-RUNS_MAX:]:
        try:
            found, shas = report_runs_with_sha([name], root, snap)
        except ReportRefused:
            unreadable += 1
            continue
        other += sum(1 for o in found if o.key in shas and shas[o.key] not in held)
        (inside if name[:16] >= since else before).extend(o for o in found if o.key in keys)
    return inside, before, Skipped(max(0, len(names) - RUNS_MAX), unreadable, other, found_names - len(names))


def _candidates(folder: Path, kind: str) -> list[Path]:
    """The files of a run folder that may hold ``kind``: a log is under ``files/`` and named like the file tool names it,
    a value is read from ``recipe/steps.jsonl``, a picture is a top-level ``shot-*.png`` (never a contact sheet)."""
    try:
        if kind == "log":
            return sorted(p for p in (folder / "files").iterdir() if _APP_LOG.fullmatch(p.name))[:FILES_MAX]
        if kind == "shots":
            # a picture taken after the input was let go proves nothing about the hold
            return sorted(p for p in folder.glob("shot-*.png") if not p.name.startswith("shot-hold-late"))[:FILES_MAX]
    except OSError:
        return []
    return [folder / ("recipe/steps.jsonl" if kind == "values" else "recipe/recipe.sha256")]


def _holds_a_value(data: bytes) -> bool:
    """True when one line of ``steps.jsonl`` is an OK step that read the app (not a log check) and its check has an observed value."""
    for line in data.splitlines():
        try:
            record = json.loads(line)
            # wait_value answers the value itself and carries no check block
            if record.get("class") == "OK" and record.get("do") == "wait_value" and record["data"].get("value") is not None:
                return True
            check = record["data"]["check"]
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        if record.get("class") == "OK" and record.get("do") in _READ_STEPS and isinstance(check, dict) and check.get("observed") is not None:
            return True
    return False


def _counts(kind: str, data: bytes) -> bool:
    """Does a file with these bytes count as evidence of ``kind``? Never an empty one."""
    if not data:
        return False
    if kind == "shots":
        return data.startswith(PNG_MAGIC)
    if kind == "values":
        return _holds_a_value(data)
    return True


def _read(path: Path) -> bytes | None:
    try:
        return read_regular(path, HASH_CAP)
    except OSError:
        return None


def collect_evidence(root: Path, row: Row, run: str) -> tuple[list[dict[str, str]], list[str]]:
    """Evidence of ``run`` for the kinds ``row`` names: ``[{kind, file, sha256}]`` and the kinds with no usable file."""
    found: list[dict[str, str]] = []
    lacking: list[str] = []
    folder = root / run
    for kind in row.evidence:
        have = 0
        for path in _candidates(folder, kind) if run else []:
            data = _read(path)
            if data is not None and _counts(kind, data):
                found.append({"kind": kind, "file": path.relative_to(folder).as_posix(), "sha256": hashlib.sha256(data).hexdigest()})
                have += 1
        if not have:
            lacking.append(kind)
    return found, lacking


def _unusable(sheet: Sheet, loader: Any) -> dict[str, str]:
    """A row id to "recipe missing" or "recipe invalid" for each row whose recipe the loader cannot give."""
    out: dict[str, str] = {}
    for row in sheet.rows:
        if not row.recipe:
            continue
        try:
            loader.find(sheet.app, row.recipe)
        except RecipeError as exc:
            out[row.id] = "recipe missing" if exc.code == "unreadable" else "recipe invalid"
    return out


def sheet_answer(sheet: Sheet, runs: list[Outcome], root: Path, build: str, latched: str | None, before: list[Outcome] | None = None,
                 unusable: dict[str, str] | None = None) -> tuple[SheetResult, dict[str, list[dict[str, str]]]]:  # fmt: skip
    """Judge twice: once to find each row's deciding run, then again with the evidence that run lacks."""
    before = before or []
    first = judge(sheet, runs, build, latched, hidden=before, unusable=unusable)
    evidence: dict[str, list[dict[str, str]]] = {}
    missing: dict[str, list[str]] = {}
    rows = {r.id: r for r in sheet.rows}
    for res in first.rows:
        row = rows[res.id]
        if row.evidence and res.run:
            evidence[res.id], lacking = collect_evidence(root, row, res.run)
            if lacking:
                missing[res.id] = lacking
    return (judge(sheet, runs, build, latched, missing, before, unusable) if missing else first), evidence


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
        try:
            runs, before, skipped = read_runs(root, loader, keys, wanted, now)
        except RunsUnreadable as exc:
            return failed(Reason.INTERNAL, str(exc))
        if build:
            seen = sorted({r.build for r in [*before, *runs] if r.build})
            if seen and build not in seen:
                return refused(Reason.BAD_ARGUMENT, f"no run has build {build}; the builds seen: {', '.join(seen[-3:])}")
        result, evidence = sheet_answer(sheet, runs, root, build or sheet_build(sheet, [*before, *runs]), latched, before,
                                        _unusable(sheet, loader))  # fmt: skip
        lines = [f"{r.id}  {r.verdict}  {r.why}" for r in result.rows]
        lines.append(f"next: {result.next}" if result.next else f"next: none ({result.next_why})")
        lines += skipped.lines()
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
            now = console.clock.wall()  # the host's clock: the run folder names carry it, the console's is never asked
            root = getattr(console.run, "runs_root", None)
            if root is None:
                return failed(Reason.INTERNAL, "the runs folder is not known")
            latched = svc.gate.latch_reason()
            return await anyio.to_thread.run_sync(work, app, since, build, latched, Path(root), now, svc.loader())
        except Exception as exc:  # noqa: BLE001 - a local reader never ends the server
            return failed(Reason.INTERNAL, f"sheet failed: {type(exc).__name__}")

    return [ToolSpec("n3ds_sheet", n3ds_sheet, Kind.LOCAL, n3ds_sheet.__doc__ or "", read_only=True)]
