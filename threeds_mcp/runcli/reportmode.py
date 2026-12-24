"""Report mode of ``3ds-mcp run --report RUN...`` (B4 plan section 2.6, M-4).

It reads finished run folders by name under the runs root and turns each into an ``Outcome``. It needs no guard, no
machine lock, no socket and no TTY, and it writes nothing: every file is opened read-only, never through a link.

Each name passes ``run.diff.run_folder`` first, all of them before any folder is read, so one bad name ends the command
with exit 2 and nothing read. A run folder made on the emulator (route ``emulator``) is refused the same way (m5). A folder with no usable ``results.json`` (still open, or broken) is NOT_RUN ``no results``;
a verdict that is not one of the four known words is NOT_RUN ``no verdict`` (never a pass). The label comes from the
recipe's sha256 in ``recipe/recipe.sha256`` matched against the loader's listing: a ``repo`` recipe gives ``<app>/<name>``,
anything else (or no match, or no record) gives ``local/<sha8>``, and its public run name is ``local-run-<n>``. The folder
name is never used for a label. A recipe that is not from the repo carries only its verdict and a step index.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Sequence
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.recipes.evidence import FOLDER, RECIPE_SHA, STEPS, SUMMARY_JSON
from threeds_mcp.recipes.loader import LoadedRecipe, LoadEntry
from threeds_mcp.recipes.schema import RecipeError
from threeds_mcp.run.diff import DiffError, run_folder
from threeds_mcp.run.results import ResultsError, read_regular, read_results
from threeds_mcp.runcli.codes import Outcome, Verdict
from threeds_mcp.runcli.scrub import REASON_CODES, REPO_SOURCE
from threeds_mcp.runcli.select import public_label
from threeds_mcp.server.results import Reason

MAX_SMALL_BYTES = 1 << 20
CAUSE_NO_RESULTS = "no results"
CAUSE_NO_VERDICT = "no verdict"
_EMULATOR_ROUTE = "emulator"
_SHA = re.compile(r"[0-9a-f]{64}")
_STEP_OK = frozenset({"OK", "SKIPPED"})
_VERDICTS = {verdict.value: verdict for verdict in Verdict if verdict is not Verdict.NOT_RUN}
_LOCAL_SOURCE = "local"
_TRANSCRIPT = "transcript.jsonl"
_TAIL_BYTES = 1 << 18


class ReportRefused(ValueError):
    """A report that cannot start (exit 2): no run named, or a name that is unknown or unsafe. The text is safe to print."""

    exit_code = 2


class _Loader(Protocol):
    def listing(self) -> list[LoadEntry]: ...

    def find(self, app: str, name: str) -> LoadedRecipe: ...


def report_runs(names: Sequence[str], root: Path, loader: _Loader) -> list[Outcome]:
    """One ``Outcome`` per run folder name, in order. ``ReportRefused`` when no name is given or any name is refused by
    ``run_folder`` (unknown, ``_batches``, a hidden or unsafe name); nothing is read in that case."""
    return report_runs_with_sha(names, root, loader)[0]


def report_runs_with_sha(names: Sequence[str], root: Path, loader: _Loader) -> tuple[list[Outcome], dict[str, str]]:
    """``report_runs`` plus the map from each outcome's key to its recipe sha256, for the batch index (K8 pairs by both).
    A run with no recipe record has no entry in the map."""
    if not names:
        raise ReportRefused("no run named")
    folders = [_folder(root, name) for name in names]
    for name, folder in zip(names, folders, strict=True):
        if _is_emulator_run(folder):
            raise ReportRefused(f"run {name} is an emulator run; report mode takes console runs only")
    known = _known_recipes(loader)
    outcomes: list[Outcome] = []
    shas: dict[str, str] = {}
    for number, (name, folder) in enumerate(zip(names, folders, strict=True), start=1):
        sha = _recipe_sha(folder)
        outcome = _outcome(name, folder, number, sha, known.get(sha))
        outcomes.append(outcome)
        if sha:
            shas[outcome.key] = sha
    return outcomes, shas


def _folder(root: Path, name: str) -> Path:
    try:
        return run_folder(root, name)
    except DiffError as exc:
        raise ReportRefused(str(exc)) from None


def _is_emulator_run(folder: Path) -> bool:
    """Whether ``results.json`` names the emulator route (m5): such a run is never reported as a console result."""
    try:
        return read_results(folder).get("route") == _EMULATOR_ROUTE
    except ResultsError:
        return False


def _known_recipes(loader: _Loader) -> dict[str, LoadedRecipe]:
    """The loader's ``ok`` recipes by sha256; a repo recipe wins over a local one with the same bytes. A recipe the loader
    cannot read is left out (its run is then labelled by hash)."""
    out: dict[str, LoadedRecipe] = {}
    for entry in loader.listing():
        if entry.status != "ok" or not entry.app or not entry.name:
            continue
        try:
            loaded = loader.find(entry.app, entry.name)
        except RecipeError:
            continue
        if loaded.sha256 not in out or (loaded.source == REPO_SOURCE and out[loaded.sha256].source != REPO_SOURCE):
            out[loaded.sha256] = loaded
    return out


def _recipe_sha(folder: Path) -> str:
    """The sha256 in ``recipe/recipe.sha256`` (its first word), or ``""`` when absent or not a sha256."""
    try:
        text = read_regular(folder / FOLDER / RECIPE_SHA, MAX_SMALL_BYTES).decode("ascii", "replace")
    except OSError:
        return ""
    word = text.split(maxsplit=1)[0] if text.strip() else ""
    return word if _SHA.fullmatch(word) else ""


def _summary_why(folder: Path) -> str:
    """The ``why`` text of ``recipe/summary.json`` (used for repo recipes only), or ``""``."""
    try:
        doc = json.loads(read_regular(folder / FOLDER / SUMMARY_JSON, MAX_SMALL_BYTES).decode("utf-8"))
    except (OSError, ValueError):
        return ""
    why = doc.get("why") if isinstance(doc, dict) else None
    return why if isinstance(why, str) else ""


def _first_bad_step(doc: dict[str, Any]) -> int:
    for index, step in enumerate(_step_rows(doc)):
        if step.get("verdict") not in _STEP_OK:
            return index
    return -1


def _step_rows(doc: dict[str, Any]) -> list[dict[str, Any]]:
    steps = doc.get("steps")
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


def _unknown_step(doc: dict[str, Any]) -> int:
    """The index of the first step row that ended UNKNOWN, or -1. The runner never writes UNKNOWN as a run verdict: a step
    that ended UNKNOWN stops the run with the verdict UNPROVEN, so the latch shows only in that step's row (B1)."""
    for index, step in enumerate(_step_rows(doc)):
        if step.get("verdict") == Verdict.UNKNOWN.value:
            return index
    return -1


def _latched(folder: Path) -> tuple[bool, str] | None:
    """The transcript end line's state: ``(latched, verdict)``. ``latched`` is true when its summary shows a latch
    (``unknown > 0``, a set ``first_latch`` or ``latch_at_end``, a non-empty ``latch_history``, or ``in_flight_at_end``
    other than 0: a console call was still running when the run closed, B1'', or ``latch_events`` other than 0: the
    console's latch history grew or is not known); every run closes through
    ``RunStore.end``, so this sees a latch no step row shows (B1'). A key an older end line lacks is not judged.
    ``verdict`` is the end line's own verdict word. ``None`` when the end line is missing or unreadable: the run is not
    finished and is never a pass."""
    try:
        fd = os.open(folder / _TRANSCRIPT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
            return None
        os.lseek(fd, max(0, info.st_size - _TAIL_BYTES), os.SEEK_SET)
        data = os.read(fd, _TAIL_BYTES)
    except OSError:
        return None
    finally:
        os.close(fd)
    lines = [ln for ln in data.decode("utf-8", "replace").splitlines() if ln.strip()]
    try:
        end = json.loads(lines[-1]) if lines else None
    except ValueError:
        return None
    if not isinstance(end, dict) or end.get("event") != "end":
        return None
    summary = end.get("summary")
    if not isinstance(summary, dict):
        return None
    count = summary.get("unknown")
    verdict = str(end.get("verdict"))
    flying = summary.get("in_flight_at_end", 0)
    events = summary.get("latch_events", 0)
    # m-k: an end line written before B1'' has neither key; unless it says PASS (which passed the old checks), what was in
    # flight or latched at its end cannot be known, so it reads as latched.
    legacy = ("in_flight_at_end" not in summary or "latch_at_end" not in summary) and verdict != Verdict.PASS.value
    latched = bool(
        (isinstance(count, int) and count > 0) or summary.get("first_latch") or summary.get("latch_history")
        or summary.get("latch_at_end") or isinstance(flying, bool) or not isinstance(flying, int) or flying != 0
        or type(events) is not int or events != 0 or legacy
    )  # fmt: skip
    return latched, verdict


_SEVERITY = {"PASS": 0, "UNPROVEN": 1, "FAIL": 2}


def _worse(results_word: str, end_word: str) -> str | None:
    """The worse of ``results.json``'s verdict and the end line's own (m-h): PASS only when both say PASS; ``None``
    when either is not a verdict word the run store writes. UNKNOWN stays UNKNOWN."""
    if results_word == Verdict.UNKNOWN.value:
        return results_word  # a verdict word of UNKNOWN is never weakened by the end line
    if results_word not in _SEVERITY or end_word not in _SEVERITY:
        return None
    return max(results_word, end_word, key=_SEVERITY.__getitem__)


def _step_reason(folder: Path, verdict: Verdict) -> str:
    """The ``Reason`` code of the step that decided ``verdict``, read from ``recipe/steps.jsonl``; ``""`` when none is
    named or the file is unusable (m10: the outcome's ``reason`` is always a code from the closed set)."""
    try:
        text = read_regular(folder / FOLDER / STEPS, MAX_SMALL_BYTES).decode("utf-8", "replace")
    except OSError:
        return ""
    wanted = "UNKNOWN" if verdict is Verdict.UNKNOWN else None
    for line in text.splitlines():
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if not isinstance(record, dict) or record.get("skipped"):
            continue
        cls = record.get("class")
        if (cls == wanted) if wanted else (cls not in _STEP_OK):
            reason = record.get("reason")
            return reason if isinstance(reason, str) and reason in REASON_CODES else ""
    return ""


def _outcome(name: str, folder: Path, number: int, sha: str, recipe: LoadedRecipe | None) -> Outcome:
    if recipe is not None:
        key, label, source = f"{recipe.app}/{recipe.name}", public_label(recipe), recipe.source
    else:
        label = f"local/{(sha or hashlib.sha256(f'unrecorded-{number}'.encode()).hexdigest())[:8]}"
        key, source = label, _LOCAL_SOURCE
    public = name if source == REPO_SOURCE else f"local-run-{number}"
    base = {"key": key, "label": label, "source": source, "run_public": public, "run_private": name}
    try:
        doc = read_results(folder)
    except ResultsError:
        return Outcome(verdict=Verdict.NOT_RUN, cause=CAUSE_NO_RESULTS, **base)
    build = str(doc.get("build_id", ""))
    state = _latched(folder)
    if state is None:
        return Outcome(verdict=Verdict.NOT_RUN, cause=CAUSE_NO_RESULTS, **base)
    latched, end_word = state
    unknown = _unknown_step(doc)
    verdict = Verdict.UNKNOWN if (unknown >= 0 or latched) else _VERDICTS.get(_worse(str(doc.get("verdict")), end_word) or "")
    if verdict is None:
        return Outcome(verdict=Verdict.NOT_RUN, cause=CAUSE_NO_VERDICT, build=build, **base)
    detail = _summary_why(folder) if source == REPO_SOURCE and verdict is not Verdict.PASS else ""
    reason = "" if verdict is Verdict.PASS else _step_reason(folder, verdict)
    if latched and verdict is Verdict.UNKNOWN and not reason:
        reason = Reason.LATCH_SET.value
    step = -1 if verdict is Verdict.PASS else (unknown if unknown >= 0 else (-1 if latched else _first_bad_step(doc)))
    return Outcome(verdict=verdict, reason=reason, detail=detail, step=step, build=build, **base)
