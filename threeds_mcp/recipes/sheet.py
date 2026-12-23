"""AT6: an app's test sheet. A sheet file lists rows; each row is one recipe, and ``judge`` says per row passed, failed or open
from the stored runs, and which row comes next. Pure parts and the file reader only: nothing here touches the console, starts
a run or writes a file.

The file is ``<app>.sheet.toml``, beside the app's recipe folder (``find_sheet``). The loader ignores it (it takes folders only).
"""

from __future__ import annotations

import os
import re
import tomllib
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.manifests.registry import ManifestError, _read_regular
from threeds_mcp.recipes.schema import MAX_RECIPE_BYTES
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.reportmode import CAUSE_NO_RESULTS, CAUSE_NO_VERDICT

SCHEMA = 1
ROWS_MAX = 40
TEXT_MAX = 200
EVIDENCE_KINDS = ("log", "shots", "values", "hash")
_ID = re.compile(r"[a-z0-9-]{1,32}")
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")
_TOP_KEYS = frozenset({"schema", "app", "row"})
_ROW_KEYS = frozenset({"id", "title", "recipe", "person", "blocked", "evidence"})
_CUT_CAUSES = frozenset({CAUSE_NO_RESULTS, CAUSE_NO_VERDICT})
UNKNOWN_TEXT = "outcome unknown: a person must look"
PASSED, FAILED, OPEN = "passed", "failed", "open"


class SheetError(ValueError):
    """A sheet that cannot be used. ``text`` is safe to show (it names no path)."""

    def __init__(self, text: str, *, code: str = "invalid") -> None:
        super().__init__(text)
        self.text = text
        self.code = code  # "invalid" | "none" | "ambiguous"


@dataclass(frozen=True)
class Row:
    id: str
    title: str
    recipe: str = ""
    person: str = ""
    blocked: str = ""
    evidence: tuple[str, ...] = ()


@dataclass(frozen=True)
class Sheet:
    app: str
    rows: tuple[Row, ...]


# ---------------------------------------------------------------------------------------------- the file
class _Loader(Protocol):
    def _folders(self) -> tuple[list[tuple[str, Path, str, str]], list[Any]]: ...


_SOURCE_NAMES = {"repo": "repo", "state": "state", "dir": "console.toml"}


def find_sheet(loader: _Loader, app: str) -> Path:
    """The one ``<app>.sheet.toml`` beside the recipe folder of ``app``, in any source the loader uses. None or two is a
    ``SheetError`` (the text names the kinds of place looked at, never a path)."""
    kinds: list[str] = []
    found: list[Path] = []
    folders, _skipped = loader._folders()  # noqa: SLF001 - the loader's one list of recipe folders
    for source, folder, folder_app, _ in folders:
        if folder_app != app:
            continue
        kind = _SOURCE_NAMES.get(source, source)
        if kind not in kinds:
            kinds.append(kind)
        path = folder.parent / f"{app}.sheet.toml"
        if os.path.lexists(path):
            found.append(path)
    if not found:
        looked = ", ".join(kinds) if kinds else "repo, state, console.toml"
        raise SheetError(f"no sheet file for app {app!r}: looked beside its recipe folder in: {looked} (the file is {app}.sheet.toml)",
                         code="none")  # fmt: skip
    if len(found) > 1:
        raise SheetError(f"ambiguous: {len(found)} sheet files for app {app!r}; keep one", code="ambiguous")
    return found[0]


def read_sheet(path: Path, app: str) -> Sheet:
    """Read ``path`` the loader's way (a plain file, no link, yours, at most ``MAX_RECIPE_BYTES``) and parse it."""
    try:
        data = _read_regular(path, MAX_RECIPE_BYTES, f"sheet {app}", owned=True)
    except FileNotFoundError:
        raise SheetError(f"the sheet file of {app!r} disappeared", code="none") from None
    except ManifestError as exc:
        raise SheetError(str(exc)) from None
    except OSError:
        raise SheetError(f"the sheet file of {app!r} is unreadable") from None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise SheetError("the sheet file is not UTF-8") from None
    return parse_sheet(text, app)


def _bad(text: str) -> SheetError:
    return SheetError(text)


def _unknown(table: Mapping[str, Any], allowed: Collection[str], where: str) -> None:
    for key in table:
        if key not in allowed:
            raise _bad(f"{where}: unknown key {key!r}")


def _string(table: Mapping[str, Any], key: str, where: str, *, required: bool = False) -> str:
    if key not in table:
        if required:
            raise _bad(f"{where}: {key!r} is required")
        return ""
    value = table[key]
    if not isinstance(value, str):
        raise _bad(f"{where}: {key!r} must be text")
    if len(value) > TEXT_MAX:
        raise _bad(f"{where}: {key!r} is longer than {TEXT_MAX} characters")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise _bad(f"{where}: {key!r} holds a control character")
    return value


def parse_sheet(text: str, app: str | None = None) -> Sheet:
    """Parse a sheet: ``schema = 1``, ``app`` (equal to ``app``, the file's name, when given), 1 to 40 ``[[row]]``. Raises ``SheetError``."""
    try:
        table = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise _bad(f"the sheet is not valid TOML: {exc}") from None
    _unknown(table, _TOP_KEYS, "sheet")
    schema = table.get("schema")
    if isinstance(schema, bool) or schema != SCHEMA:
        raise _bad(f"sheet: schema must be {SCHEMA}")
    name = _string(table, "app", "sheet", required=True)
    if _NAME.fullmatch(name) is None:
        raise _bad("sheet: app must be 1 to 32 characters of a-z 0-9 _ -")
    if app is not None and name != app:
        raise _bad(f"sheet: app is {name!r}, but the file is for {app!r}")
    raw = table.get("row")
    if not isinstance(raw, list) or not raw or not all(isinstance(r, dict) for r in raw):
        raise _bad("sheet: it needs 1 to 40 [[row]] tables")
    if len(raw) > ROWS_MAX:
        raise _bad(f"sheet: {len(raw)} rows; the most is {ROWS_MAX}")
    rows: list[Row] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        where = f"row {index}"
        _unknown(item, _ROW_KEYS, where)
        row_id = _string(item, "id", where, required=True)
        if _ID.fullmatch(row_id) is None:
            raise _bad(f"{where}: id must be 1 to 32 characters of a-z 0-9 -")
        where = f"row {row_id}"
        if row_id in seen:
            raise _bad(f"{where}: the id is used twice")
        seen.add(row_id)
        title = _string(item, "title", where, required=True)
        recipe, blocked = _string(item, "recipe", where), _string(item, "blocked", where)
        if bool(recipe) == bool(blocked):
            raise _bad(f"{where}: give exactly one of 'recipe' and 'blocked'")
        if recipe and _NAME.fullmatch(recipe) is None:
            raise _bad(f"{where}: recipe must be a recipe name (1 to 32 characters of a-z 0-9 _ -)")
        kinds = item.get("evidence", [])
        if not isinstance(kinds, list) or not all(isinstance(k, str) for k in kinds):
            raise _bad(f"{where}: 'evidence' must be a list of kinds")
        for kind in kinds:
            if kind not in EVIDENCE_KINDS:
                raise _bad(f"{where}: unknown evidence kind {kind!r} (one of {', '.join(EVIDENCE_KINDS)})")
        if len(set(kinds)) != len(kinds):
            raise _bad(f"{where}: an evidence kind is listed twice")
        rows.append(Row(row_id, title, recipe, _string(item, "person", where), blocked, tuple(kinds)))
    return Sheet(name, tuple(rows))


# ---------------------------------------------------------------------------------------------- the verdicts
@dataclass(frozen=True)
class RowResult:
    """One row's verdict. ``runs`` counts the runs that decided it (this build, plus cut ones still counted); ``run`` is the folder
    name of the newest of them (``""`` with none); ``older`` counts the runs of another build, listed and not counted."""

    id: str
    verdict: str
    why: str
    runs: int = 0
    older: int = 0
    run: str = ""
    recipe: str = ""
    waiting: bool = False  # UNPROVEN or no run: the rows ``next`` may name


@dataclass(frozen=True)
class SheetResult:
    rows: tuple[RowResult, ...]
    build: str
    next: str = ""  # the recipe of the first waiting row, or ""
    next_why: str = ""  # why ``next`` is empty (or which row it is)
    notes: tuple[str, ...] = field(default=())


def _cut(run: Outcome) -> bool:
    return run.verdict is Verdict.NOT_RUN and run.cause in _CUT_CAUSES


def _unknown_stands(runs: Sequence[Outcome], build: str) -> Outcome | None:
    """The run a person must still look at (``runs`` oldest first): an UNKNOWN run of this build, or a cut run, with no later
    PASS or FAIL. UNPROVEN and NOT_RUN runs after it settle nothing."""
    finished = False  # a later PASS or FAIL of any build: it ends a cut run, which has no build of its own
    for r in reversed(runs):
        if _cut(r):
            if not finished:
                return r
            continue
        here = not r.build or r.build == build
        if r.verdict in (Verdict.PASS, Verdict.FAIL):
            if here:
                return None
            finished = True
        elif r.verdict is Verdict.UNKNOWN and here:
            return r
    return None


def sheet_build(sheet: Sheet, runs: Sequence[Outcome]) -> str:
    """The build of the newest run (of a recipe of this sheet) that has one; ``""`` when none has."""
    keys = {f"{sheet.app}/{row.recipe}" for row in sheet.rows if row.recipe}
    for run in reversed(runs):
        if run.key in keys and run.build:
            return run.build
    return ""


def judge(sheet: Sheet, runs: Sequence[Outcome], build: str = "", latched: str | None = None,
          evidence_missing: Mapping[str, Sequence[str]] | None = None, hidden: Sequence[Outcome] = (),
          unusable: Mapping[str, str] | None = None) -> SheetResult:  # fmt: skip
    """The verdict per row from ``runs`` (oldest first); pure. The newest run of a row on this build decides (see ``_row``).
    ``build=""`` takes the newest build any run of the sheet has. ``evidence_missing`` maps a row id to the evidence kinds its
    deciding run lacks: a pass with one is ``open``. ``hidden`` are runs before the window (oldest first): a row with no run in
    the window whose newest hidden run failed or is unknown is not offered. ``unusable`` maps a row id to why its recipe cannot
    run ("recipe missing", "recipe invalid"): that row is open and never offered. ``next`` is the first waiting row in file
    order, and empty while ``latched``."""
    chosen = build or sheet_build(sheet, [*hidden, *runs])
    missing = evidence_missing or {}
    results = tuple(_row(sheet, row, runs, chosen, missing.get(row.id, ()), hidden, (unusable or {}).get(row.id, "")) for row in sheet.rows)
    nxt, why = "", ""
    if latched is not None:
        why = f"the latch is set ({latched}); nothing is started until a person clears it"
    else:
        first = next((r for r in results if r.waiting), None)
        if first is not None:
            nxt = first.recipe
        else:
            why = "no row is waiting for a first proof"
    return SheetResult(results, chosen, nxt, why)


def _row(sheet: Sheet, row: Row, runs: Sequence[Outcome], build: str, missing: Sequence[str], hidden: Sequence[Outcome] = (),
         unusable: str = "") -> RowResult:  # fmt: skip
    if row.blocked:
        return RowResult(row.id, OPEN, f"blocked: {row.blocked}")
    if unusable:
        return RowResult(row.id, OPEN, unusable, recipe=row.recipe)
    key = f"{sheet.app}/{row.recipe}"
    mine = [r for r in runs if r.key == key]
    # A run with no end line has no build id: it counts whatever the build, until a later run of the row has an end line.
    last_finished = max((i for i, r in enumerate(mine) if not _cut(r)), default=-1)
    live = [r for i, r in enumerate(mine) if i > last_finished or (not _cut(r))]
    counted = [r for r in live if _cut(r) or not r.build or r.build == build]
    older = sum(1 for r in live if r not in counted)
    base = {"id": row.id, "recipe": row.recipe, "older": older}
    older_note = f" ({older} run(s) of an older build not counted)" if older else ""
    stands = _unknown_stands([*(r for r in hidden if r.key == key), *mine], build)
    if not counted:
        before = [r for r in hidden if r.key == key and (_cut(r) or not r.build or r.build == build)]
        if stands is not None or (before and before[-1].verdict is Verdict.FAIL):
            word = "unknown" if stands is not None else "failed"
            why = f"no run in this window; an older run is {word}: call with since= an earlier time to see it{older_note}"
            return RowResult(verdict=OPEN, why=why, **base)  # type: ignore[arg-type]
        return RowResult(verdict=OPEN, why=f"no run on this build{older_note}", waiting=True, **base)  # type: ignore[arg-type]
    newest = counted[-1]
    # A cut run has no build of its own: one ended only by a run of another build may have been of this one, so it is named.
    last_here = max((i for i, r in enumerate(mine) if not _cut(r) and r in counted), default=len(mine))
    ended_elsewhere = [r for i, r in enumerate(mine) if _cut(r) and last_here < i < last_finished]
    shaky = _shaky([*ended_elsewhere, *counted])
    common = {**base, "runs": len(counted), "run": newest.run_private}
    if stands is not None:
        return RowResult(verdict=OPEN, why=UNKNOWN_TEXT + shaky + older_note, **{**common, "run": stands.run_private})  # type: ignore[arg-type]
    if newest.verdict is Verdict.FAIL:
        return RowResult(verdict=FAILED, why=("failed" + shaky + older_note) if shaky else "failed" + older_note, **common)  # type: ignore[arg-type]
    if newest.verdict is Verdict.PASS:
        if not newest.build or not build:
            return RowResult(verdict=OPEN, why="the run has no build id, so it cannot pass the row" + shaky + older_note, **common)  # type: ignore[arg-type]
        if missing:
            return RowResult(verdict=OPEN, why=f"evidence missing: {', '.join(missing)}" + shaky + older_note, **common)  # type: ignore[arg-type]
        if row.person:
            return RowResult(verdict=OPEN, why=f"machine part passed; a person judges: {row.person}" + shaky + older_note, **common)  # type: ignore[arg-type]
        return RowResult(verdict=PASSED, why=("passed" + shaky + older_note).strip(), **common)  # type: ignore[arg-type]
    detail = newest.reason or newest.cause
    word = "unproven" if newest.verdict is Verdict.UNPROVEN else "not run"
    return RowResult(verdict=OPEN, why=f"{word}{f' ({detail})' if detail else ''}" + shaky + older_note, waiting=True, **common)  # type: ignore[arg-type]


def _shaky(counted: Sequence[Outcome]) -> str:
    """``"; failed 1 of 3 runs"`` naming the earlier failures and unknowns of the row on this build, or ``""``."""
    earlier = counted[:-1]
    failed = sum(1 for r in earlier if r.verdict is Verdict.FAIL)
    unknown = sum(1 for r in earlier if r.verdict is Verdict.UNKNOWN or _cut(r))
    parts = [f"{what} {n} of {len(counted)} runs" for what, n in (("failed", failed), ("unknown", unknown)) if n]
    return ("; " + "; ".join(parts)) if parts else ""
