"""EMU-STATES Part A: saved emulator states, their recipe file, their folder layout, their map and the ``pick`` rule.

A state is one folder ``states/<set>/<name>-<app12>/`` holding libazahar-py's three parts (``state``, ``state.sd/``,
``state.meta``), the two shots taken right after the save and ``row.json``, written last. Its recipe is kept in the tracked
``recipes/testapp/states.toml``. ``pick`` decides, before a job, whether a recipe starts from a state or walks from boot; it
never raises for a state that is merely missing or stale (that is a walk, with the reason in ``why``), only for a caller's bad
argument or a recipe bug (a name that is not in ``states.toml``, or a ``states.toml`` that cannot be read). Nothing here runs an emulator, a subprocess or a PC job, and nothing here deletes anything under ``states/`` except
the replaced folder's own ``.old-<pid>`` copy (part of the swap).

Plan: ``docs/rosalina-mcp/EMU-STATES-PLAN.md`` sections 1, 2 and 5 (Part A).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from threeds_mcp.config import state_dir

FRAME_BOUND = 560  # a state's N + k stays under this: the seeded script (app frame 600) and the plant are still ahead (S5)
MAX_FILES = 64  # N5: most files one state may upload
MAX_BYTES = 8 * 1024 * 1024  # N5: most bytes one state may upload
STATES_ENV = "MCP_EMU_STATES"
HOST_MAC = "mac"
WALK = "walk"
PARTS_LOADED = ("state", "state.meta", "state.sd")  # what a load reads (F3, F4)
_PAD = frozenset({"A", "B", "X", "Y", "L", "R", "ZL", "ZR", "START", "SELECT", "UP", "DOWN", "LEFT", "RIGHT"})
_NAME = re.compile(r"[a-z0-9][a-z0-9-]{0,39}")
_KEYS = frozenset({"name", "set", "shows", "seed_flag", "frames", "inputs"})
_REQUIRED = ("name", "set", "shows", "seed_flag", "frames")
_ROW_KEYS = ("app_sha256", "parts", "folders", "n", "k", "frame_at_save", "core", "fp", "seed_flag", "recipe_sha", "made")
_SHA = re.compile(r"[0-9a-f]{64}")
_TMP_OLD = re.compile(r"\.(tmp|old)-\d+$")


class StatesError(ValueError):
    """A bad ``states.toml``, a bad argument, or a folder that cannot be built."""


# ---------------------------------------------------------------- states.toml
@dataclass(frozen=True)
class StateRow:
    """One ``[[state]]`` table: boot this build, run ``frames`` guest frames with ``inputs`` (the batch timeline's row form), save."""

    name: str
    set: str
    shows: str
    seed_flag: bool
    frames: int
    inputs: tuple[tuple[Any, ...], ...] = ()


def _input_row(raw: object, where: str, frames: int) -> tuple[Any, ...]:
    if not isinstance(raw, list) or len(raw) < 2 or isinstance(raw[0], bool) or not isinstance(raw[0], int) or not isinstance(raw[1], str):
        raise StatesError(f"{where}: an input row is [frame, kind, ...]")
    frame, kind, rest = raw[0], raw[1], raw[2:]
    if not 0 <= frame < frames:
        raise StatesError(f"{where}: input frame {frame} is outside 0..{frames - 1}")
    if kind == "b":
        if len(rest) != 1 or not isinstance(rest[0], list) or not all(isinstance(b, str) for b in rest[0]):
            raise StatesError(f"{where}: a 'b' row is [frame, \"b\", [buttons]]")
        bad = [b for b in rest[0] if b not in _PAD]
        if bad:
            raise StatesError(f"{where}: unknown button {bad[0]!r}")
        return (frame, "b", tuple(rest[0]))
    if kind == "t":
        if len(rest) != 2 or any(isinstance(v, bool) or not isinstance(v, int) for v in rest):
            raise StatesError(f"{where}: a 't' row is [frame, \"t\", x, y]")
        return (frame, "t", rest[0], rest[1])
    if kind == "u" and not rest:
        return (frame, "u")
    raise StatesError(f"{where}: unknown input row kind {kind!r}")


def _check_chords(rows: Sequence[tuple[Any, ...]], where: str) -> None:
    """S6: no row may hold ZL and ZR together (a kit chord: the plant would bake ``g_plant = 1`` into every run), nor START and SELECT
    (the exit). Each ``b`` row replaces the held set, as the batch runner does."""
    for row in sorted((r for r in rows if r[1] == "b"), key=lambda r: r[0]):
        held = set(row[2])
        if {"ZL", "ZR"} <= held:
            raise StatesError(f"{where}: ZL and ZR held together is a kit chord (frame {row[0]})")
        if {"START", "SELECT"} <= held:
            raise StatesError(f"{where}: START and SELECT held together is the app's exit (frame {row[0]})")


def _state_row(table: object, index: int) -> StateRow:
    where = f"state #{index + 1}"
    if not isinstance(table, dict):
        raise StatesError(f"{where}: not a table")
    unknown = sorted(set(table) - _KEYS)
    if unknown:
        raise StatesError(f"{where}: unknown key {unknown[0]!r}")
    missing = [k for k in _REQUIRED if k not in table]
    if missing:
        raise StatesError(f"{where}: missing key {missing[0]!r}")
    name, set_, shows, flag, frames = (table[k] for k in _REQUIRED)
    if not (isinstance(name, str) and _NAME.fullmatch(name) and isinstance(set_, str) and _NAME.fullmatch(set_)):
        raise StatesError(f"{where}: name and set are lowercase letters, digits and '-'")
    where = f"{set_}/{name}"
    if not isinstance(shows, str) or not shows.strip() or "\n" in shows:
        raise StatesError(f"{where}: shows is one line")
    if not isinstance(flag, bool):
        raise StatesError(f"{where}: seed_flag is true or false")
    if isinstance(frames, bool) or not isinstance(frames, int) or frames < 1:
        raise StatesError(f"{where}: frames is a positive integer")
    if frames >= FRAME_BOUND:
        raise StatesError(f"{where}: frames {frames} is {FRAME_BOUND} or more (the seeded script and the plant must stay ahead)")
    raw_inputs = table.get("inputs", [])
    if not isinstance(raw_inputs, list):
        raise StatesError(f"{where}: inputs is a list of rows")
    inputs = tuple(_input_row(r, where, frames) for r in raw_inputs)
    _check_chords(inputs, where)
    return StateRow(name, set_, shows.strip(), flag, frames, inputs)


def parse_states(text: str) -> tuple[StateRow, ...]:
    """The rows of a ``states.toml`` text; ``StatesError`` for anything off (unknown key, duplicate, ``frames`` of 560 or more, a chord)."""
    try:
        doc = tomllib.loads(text)
    except tomllib.TOMLDecodeError as err:
        raise StatesError(f"states.toml: {err}") from err
    extra = sorted(set(doc) - {"state"})
    if extra:
        raise StatesError(f"states.toml: unknown top-level key {extra[0]!r}")
    tables = doc.get("state", [])
    if not isinstance(tables, list):
        raise StatesError("states.toml: [[state]] tables only")
    rows = tuple(_state_row(t, i) for i, t in enumerate(tables))
    seen: set[tuple[str, str]] = set()
    for row in rows:
        if (row.set, row.name) in seen:
            raise StatesError(f"duplicate state {row.set}/{row.name}")
        seen.add((row.set, row.name))
    return rows


def load_states(path: Path) -> tuple[StateRow, ...]:
    """``parse_states`` of a file; ``StatesError`` when it cannot be read."""
    try:
        return parse_states(path.read_text(encoding="utf-8"))
    except OSError as err:
        raise StatesError(f"{path.name}: {err}") from err


def default_states_path() -> Path:
    return Path(__file__).resolve().parents[2] / "recipes" / "testapp" / "states.toml"


def recipe_sha(row: StateRow) -> str:
    """The sha256 of a row's canonical text: what a map line and ``row.json`` call "the recipe"."""
    text = json.dumps([row.set, row.name, row.shows, row.seed_flag, row.frames, [list(r) for r in row.inputs]], separators=(",", ":"))
    return hashlib.sha256(text.encode()).hexdigest()


# ---------------------------------------------------------------- where the folder lives
def common_root(project: Path) -> Path | None:
    """The main checkout's root, read from ``.git`` (a folder: this is it; a file: a worktree's ``gitdir:`` line). No git subprocess."""
    dot = project / ".git"
    if dot.is_dir():
        return project
    try:
        line = next(ln for ln in dot.read_text(encoding="utf-8").splitlines() if ln.startswith("gitdir:"))
    except (OSError, StopIteration):
        return None
    gitdir = Path(line.split(":", 1)[1].strip())
    gitdir = (gitdir if gitdir.is_absolute() else project / gitdir).resolve()
    try:
        common = (gitdir / (gitdir / "commondir").read_text(encoding="utf-8").strip()).resolve()
    except OSError:
        common = gitdir.parent.parent
    return common.parent


def states_root(environ: Mapping[str, str], project: Path) -> Path | None:
    """The states folder: ``$MCP_EMU_STATES`` when set, else ``states/`` of the main checkout that ``project``'s ``.git`` leads to.
    ``None`` when there is none, or when it would be the private ``state_dir()`` or under it (N2, N6)."""
    named = environ.get(STATES_ENV)
    if named:
        folder = Path(named)
    else:
        top = common_root(project)
        folder = top / "states" if top is not None else None
    if folder is None or not folder.is_dir():
        return None
    private, here = state_dir().resolve(), folder.resolve()
    if here == private or private in here.parents:
        return None
    return folder


# ---------------------------------------------------------------- the folder layout
def _sha_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _files_of(folder: Path) -> dict[str, Path]:
    return {p.relative_to(folder).as_posix(): p for p in sorted(folder.rglob("*")) if p.is_file() and p.name != "row.json"}


def _base_of(tmp: Path) -> str:
    return _TMP_OLD.sub("", tmp.name)


def begin_folder(root: Path, set_: str, name: str, app12: str) -> Path:
    """A new empty ``<name>-<app12>.tmp-<pid>`` folder under ``root/<set>/`` for a make to fill (S7)."""
    if not (_NAME.fullmatch(set_) and _NAME.fullmatch(name) and re.fullmatch(r"[0-9a-f]{12}", app12)):
        raise StatesError(f"bad state name {set_}/{name}-{app12}")
    tmp = root / set_ / f"{name}-{app12}.tmp-{os.getpid()}"
    tmp.mkdir(parents=True)
    return tmp


def new_row(tmp: Path, *, app_sha: str, n: int, k: int, core: str, fp: str, seed_flag: bool, recipe_sha: str, made: str,
            folders: Iterable[str]) -> dict[str, Any]:
    """The ``row.json`` content for a filled ``tmp`` folder: the sha256 of every part file, N, k and ``frame_at_save`` (N + k).
    ``StatesError`` while ``state``, ``state.meta`` or ``state.sd/`` is missing. ``made`` comes from ``date``, never a guess."""
    for part, is_dir in (("state", False), ("state.meta", False), ("state.sd", True)):
        path = tmp / part
        if not (path.is_dir() if is_dir else path.is_file()):
            raise StatesError(f"{tmp.name}: part {part!r} is missing")
    return {"app_sha256": app_sha, "parts": {rel: _sha_file(p) for rel, p in _files_of(tmp).items()}, "folders": list(folders),
            "n": n, "k": k, "frame_at_save": n + k, "core": core, "fp": fp, "seed_flag": seed_flag, "recipe_sha": recipe_sha, "made": made}


def finish_folder(tmp: Path, row: Mapping[str, Any]) -> Path:
    """Write ``row.json`` last, then swap ``tmp`` into place as ``<name>-<app12>``. An old folder of that name is renamed to
    ``.old-<pid>`` first and removed after the swap (part of the replace). A kill before the swap leaves the old folder whole."""
    (tmp / "row.json").write_text(json.dumps(row, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    final = tmp.with_name(_base_of(tmp))
    old = final.with_name(f"{final.name}.old-{os.getpid()}")
    if final.exists():
        final.rename(old)
    tmp.rename(final)
    if old.exists():
        shutil.rmtree(old)
    return final


def read_row(folder: Path) -> dict[str, Any] | None:
    """A folder's ``row.json``, or ``None`` when it is missing, unreadable or lacks a key."""
    try:
        row = json.loads((folder / "row.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(row, dict) or any(k not in row for k in _ROW_KEYS) or not isinstance(row["parts"], dict):
        return None
    if not (isinstance(row["app_sha256"], str) and _SHA.fullmatch(row["app_sha256"]) and isinstance(row["frame_at_save"], int)):
        return None
    folders = row["folders"]
    if not isinstance(folders, list) or any(not isinstance(f, str) or f.startswith(("/", "-")) or ":" in f or ".." in Path(f).parts for f in folders):
        return None
    return row


def parts_problem(folder: Path, row: Mapping[str, Any]) -> str | None:
    """Why ``folder`` does not match its ``row.json``, or ``None`` when every part is there with its sha and nothing else is."""
    parts: Mapping[str, str] = row["parts"]
    if "state" not in parts or "state.meta" not in parts or not (folder / "state.sd").is_dir():
        return "a part is missing (state, state.meta or state.sd/)"
    actual = _files_of(folder)
    if set(actual) != set(parts):
        gone = sorted(set(parts) - set(actual)) or sorted(set(actual) - set(parts))
        return f"the folder's files differ from row.json ({gone[0]})"
    for rel, want in parts.items():
        if _sha_file(actual[rel]) != want:
            return f"part {rel} changed since it was saved"
    return None


def partial_folders(root: Path) -> list[Path]:
    """Folders under ``root/<set>/`` that are not finished states: a ``.tmp-``/``.old-`` name, or no ``row.json``."""
    out: list[Path] = []
    for set_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        out += [p for p in sorted(set_dir.iterdir()) if p.is_dir() and (_TMP_OLD.search(p.name) or not (p / "row.json").is_file())]
    return out


# ---------------------------------------------------------------- the map (a dev record, git-ignored)
@dataclass(frozen=True)
class MapRow:
    """One line of ``states/<set>/MAP.md``: what a state shows, what it fits and where it came from."""

    name: str
    shows: str
    kind: str  # "own-build"
    app12: str
    platform: str
    core: str
    fp12: str
    recipe: str
    recipe12: str
    state12: str
    frame: str  # "N + k"
    made: str


_MAP_HEAD = ("name", "shows", "kind", "app sha12", "platform", "core", "fp12", "recipe", "recipe sha12", "state sha12", "frame at save (N + k)", "made")
_CELL_SPLIT = re.compile(r"(?<!\\)\|")


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("\\", "\\\\").replace("|", "\\|")


def _uncell(text: str) -> str:
    return text.strip().replace("\\|", "|").replace("\\\\", "\\")


def write_map(path: Path, rows: Sequence[MapRow]) -> None:
    """Write a set's map atomically (``.tmp`` then rename)."""
    lines = ["# States map (a dev record: git-ignored; the tracked half is recipes/testapp/states.toml)", "",
             "| " + " | ".join(_MAP_HEAD) + " |", "|" + "---|" * len(_MAP_HEAD)]
    lines += ["| " + " | ".join(_cell(v) for v in vars_of(r)) + " |" for r in rows]
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.rename(path)


def vars_of(row: MapRow) -> tuple[str, ...]:
    return (row.name, row.shows, row.kind, row.app12, row.platform, row.core, row.fp12, row.recipe, row.recipe12, row.state12, row.frame, row.made)


def read_map(path: Path) -> list[MapRow]:
    """The rows of a map file; an empty list when it does not exist."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    rows: list[MapRow] = []
    for line in text.splitlines():
        if not line.startswith("| ") or line.startswith("| name |"):
            continue
        cells = [_uncell(c) for c in _CELL_SPLIT.split(line.strip())[1:-1]]
        if len(cells) == len(_MAP_HEAD):
            rows.append(MapRow(*cells))
    return rows


def write_readme(path: Path, sets: Sequence[tuple[str, str, int, str]]) -> None:
    """``states/README.md``: one line per set (set, map path, state count, newest made)."""
    lines = ["# Saved emulator states", "", "One line per set; each set's map lists its states.", ""]
    lines += [f"- **{s}**: map `{m}`, {n} states, newest made {made}" for s, m, n, made in sets]
    tmp = path.with_name(path.name + f".tmp-{os.getpid()}")
    tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
    tmp.rename(path)


# ---------------------------------------------------------------- pick
class HasSha(Protocol):
    sha: str


@dataclass(frozen=True)
class PickedState:
    """A state chosen for a job: its facts for the result, its parts copied under ``folder`` (``None`` when no ``dest`` was given)."""

    set: str
    name: str
    app_sha12: str
    state_sha12: str
    made: str
    frame_at_save: int
    seed_flag: bool
    folders: tuple[str, ...]
    files: tuple[str, ...]
    folder: Path | None


@dataclass(frozen=True)
class Pick:
    """``from_state`` true: start from ``state``. Else walk, and ``why`` says why; ``row`` is the named state's recipe row (when known), the
    lead-in of a walk (plan section 2); it is ``None`` for a run with no ``emu_start`` (no lead-in)."""

    from_state: bool
    why: str
    state: PickedState | None = None
    row: StateRow | None = None


def _walk(why: str, row: StateRow | None = None) -> Pick:
    return Pick(False, why, None, row)


def _copy_parts(folder: Path, dest: Path) -> None:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copy2(folder / "state", dest / "state")
    shutil.copy2(folder / "state.meta", dest / "state.meta")
    shutil.copytree(folder / "state.sd", dest / "state.sd", copy_function=shutil.copy2)


def pick(recipe_start: str | None, arg: str | None, build: HasSha | None, needs_seed_flag: bool, host: str | None, root: Path | None, *,
         dest: Path | None = None, rows: Sequence[StateRow] | None = None, verify: bool = False) -> Pick:
    """Choose the start (plan section 2, rules 1 to 6). ``arg`` is the ``emu_start`` argument (``None``/"" or ``walk``; anything else is a
    ``StatesError``). ``needs_seed_flag`` is true when the recipe has a ``script`` step. With ``dest`` a chosen state's three load parts are
    copied there, so a later remake cannot change what goes up. ``verify`` is ``tools/emu_states.py verify`` loading the state itself, not a recipe
    start: a seeded state then loads (a script recipe never does)."""
    if arg not in (None, "", WALK):
        raise StatesError(f"emu_start is 'walk' or nothing, not {arg!r}")
    if not recipe_start:
        return _walk("no start state named")
    set_, _, name = recipe_start.partition("/")
    if not (_NAME.fullmatch(set_) and _NAME.fullmatch(name)):
        raise StatesError(f"emu_start {recipe_start!r} is <set>/<name>")
    try:
        table = tuple(rows) if rows is not None else load_states(default_states_path())
    except StatesError as err:  # S-2: a recipe asked for a state; an unreadable file is a refusal, not a silent walk
        raise StatesError(f"states.toml unreadable ({err}): the recipe names state {recipe_start}") from err
    row = next((r for r in table if (r.set, r.name) == (set_, name)), None)
    if row is None:
        raise StatesError(f"no state {recipe_start} in states.toml: the recipe's emu_start names a state that does not exist")
    if arg == WALK:
        return _walk("walk asked for", row)
    if host == HOST_MAC:
        return _walk("states are made on the PC (Windows) and do not load on the Mac", row)
    if row.seed_flag != needs_seed_flag:
        return _walk(f"seed_flag of {recipe_start} is {str(row.seed_flag).lower()} but the recipe {'has' if needs_seed_flag else 'has no'} script step", row)
    if needs_seed_flag and not verify:  # Part D ring check 2026-12-10: after a state load the guest opens no new file, so the script never plays
        return _walk("a script recipe walks: after a state load the guest opens no new file, so the script never plays (Part D ring check 2026-12-10)", row)
    sha = build.sha if build is not None else ""
    if not _SHA.fullmatch(sha):
        return _walk("no emulator build sha", row)
    stale = f"no state of {recipe_start} for this build (app {sha[:12]}): run tools/emu_states.py make --stale"
    if root is None:
        return _walk("no states folder found; " + stale, row)
    folder = root / set_ / f"{name}-{sha[:12]}"
    saved = read_row(folder) if folder.is_dir() else None
    if saved is None or saved["app_sha256"] != sha:
        return _walk(stale, row)
    if saved["recipe_sha"] != recipe_sha(row):  # S-1: the row was edited after this state was made
        return _walk(f"stale recipe: state {recipe_start} was made from an older states.toml row; run tools/emu_states.py make --stale", row)
    problem = parts_problem(folder, saved)
    if problem is None and saved["seed_flag"] != row.seed_flag:
        problem = "row.json seed_flag differs from states.toml"
    if problem is None and saved["frame_at_save"] >= FRAME_BOUND:
        problem = f"frame at save {saved['frame_at_save']} is {FRAME_BOUND} or more"
    if problem is not None:
        return _walk(f"state {recipe_start} for app {sha[:12]} is unusable: {problem}; run tools/emu_states.py make --stale", row)
    loaded = [rel for rel in saved["parts"] if rel in PARTS_LOADED[:2] or rel.startswith("state.sd/")]
    size = sum((folder / rel).stat().st_size for rel in loaded)
    if len(loaded) > MAX_FILES:
        return _walk(f"state {recipe_start} has {len(loaded)} files (limit {MAX_FILES})", row)
    if size > MAX_BYTES:
        return _walk(f"state {recipe_start} is {size / 1048576:.1f} MB (limit {MAX_BYTES // 1048576} MB)", row)
    if dest is not None:
        try:
            _copy_parts(folder, dest)
        except OSError as err:
            return _walk(f"state {recipe_start} could not be copied ({err})", row)
    picked = PickedState(set_, name, sha[:12], saved["parts"]["state"][:12], str(saved["made"]), int(saved["frame_at_save"]),
                         bool(saved["seed_flag"]), tuple(saved["folders"]), tuple(loaded), dest)
    return Pick(True, "", picked, row)
