"""Where ``3ds-mcp init`` writes, what it must not clash with, and the all-or-nothing write (B1 plan sections 6 and 7).

Nothing here writes under the developer's project. Targets live in the state folder; an existing target is never
overwritten (there is no ``--force``); a failed write removes only the files this run made.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Literal

from threeds_mcp.initcmd.model import Derived, InitRefused, Note
from threeds_mcp.manifests.boot import process_key
from threeds_mcp.manifests.registry import MAX_FILES_PER_DIR, default_recipes_dir
from threeds_mcp.manifests.schema import ManifestError, ManifestModel, parse_manifest

STATE_LABEL = "<state dir>"
FILE_MODE = 0o600
DIR_MODE = 0o700
_MAX_READ = 64 * 1024 + 1


def targets(state: Path, d: Derived, recipe_name: str | None) -> dict[str, Path]:
    """The files a run writes, by role: ``manifest``; ``recipe`` when ``recipe_name`` is given; ``build_record`` (lines to paste,
    under ``<state>/init/<name>/``) only for a kind with a repo whose Makefile has no ``build-record`` target."""
    out = {"manifest": state / "manifests" / f"{d.name}.toml"}
    if recipe_name is not None:
        out["recipe"] = state / "recipes" / d.name / f"{recipe_name}.toml"
    if d.repo is not None and not d.has_build_record_target:
        out["build_record"] = state / "init" / d.name / "build-record.mk"
    return out


def manifest_count(state: Path) -> int:
    """How many ``*.toml`` files ``<state>/manifests`` holds (0 when the folder is absent)."""
    try:
        return sum(1 for name in os.listdir(state / "manifests") if name.endswith(".toml"))
    except OSError:
        return 0


def crowded_note(state: Path) -> Note | None:
    """A WARN note when the folder holds as many files as the registry reads (``MAX_FILES_PER_DIR`` by name): a later one is
    never loaded. None below that."""
    if manifest_count(state) < MAX_FILES_PER_DIR:
        return None
    return Note("warn", "manifests", f"{STATE_LABEL}/manifests holds {MAX_FILES_PER_DIR} or more files: the server reads only the first "
                f"{MAX_FILES_PER_DIR} by name, so a new one may never load")  # fmt: skip


def _read_manifest(path: Path, name: str, *, may_claim_test_app: bool) -> ManifestModel | None:
    try:
        with open(path, "rb") as handle:
            data = handle.read(_MAX_READ)
        return parse_manifest(name, data, may_claim_test_app=may_claim_test_app)
    except (OSError, ManifestError):
        return None  # a file the server cannot load clashes with nothing


def _others(state: Path, recipes_dir: Path) -> list[tuple[str, str, ManifestModel]]:
    """``(where, name, model)`` for every loadable manifest the server would read: the repo's ``recipes/*/app.toml`` and
    ``<state>/manifests/*.toml``, the first ``MAX_FILES_PER_DIR`` of each by name."""
    found: list[tuple[str, str, ManifestModel]] = []
    try:
        folders = sorted(os.listdir(recipes_dir))[:MAX_FILES_PER_DIR]
    except OSError:
        folders = []
    for folder in folders:
        model = _read_manifest(recipes_dir / folder / "app.toml", folder, may_claim_test_app=True)
        if model is not None:
            found.append(("the repo's recipes", folder, model))
    try:
        files = [n for n in sorted(os.listdir(state / "manifests"))[:MAX_FILES_PER_DIR] if n.endswith(".toml")]
    except OSError:
        files = []
    for file_name in files:
        model = _read_manifest(state / "manifests" / file_name, file_name[:-5], may_claim_test_app=False)
        if model is not None:
            found.append((f"{STATE_LABEL}/manifests", file_name[:-5], model))
    return found


def collisions(state: Path, d: Derived, recipe_dirs: Sequence[Path] = (), *, recipes_dir: Path | None = None,
               recipe_name: str = "smoke") -> list[str]:  # fmt: skip
    """The clashes of ``d`` with what is already loaded, one text per clash (empty: none). A manifest with the same name, title
    id, case-sensitive ``process8`` (the server's rule) or ``process_key`` (stricter on purpose: two names the console lists
    alike are a trap), and a ``<name>/<recipe_name>`` recipe already in a ``recipe_dirs`` folder. A manifest of ``d``'s own name in
    the state folder is not listed here: that is the existing target ``write_new`` refuses."""
    out: list[str] = []
    mine8, mine_key = d.process_name[:8], process_key(d.process_name)
    for where, name, model in _others(state, recipes_dir if recipes_dir is not None else default_recipes_dir()):
        if name == d.name and where.startswith(STATE_LABEL):
            continue
        if name == d.name:
            out.append(f"name {d.name!r} is taken by a manifest in {where}")
        if model.title_id.upper() == d.title_id.upper():
            out.append(f"title id {d.title_id} is already the manifest {name!r} in {where}")
        if model.process8 == mine8:
            out.append(f"process name {mine8!r} is already the manifest {name!r} in {where}")
        elif process_key(model.process_name) == mine_key:
            out.append(f"process name {d.process_name!r} lists like the manifest {name!r} in {where}: the console shows both alike")
    for folder in recipe_dirs:
        if (Path(folder) / d.name / f"{recipe_name}.toml").exists():
            out.append(f"recipe {d.name}/{recipe_name} is already in a recipe_dirs folder of console.toml")
    return out


def server_checkout() -> Path | None:
    """The folder of this server's own git checkout (the first ancestor of this file holding ``.git``), or None when installed."""
    return _git_root(Path(__file__).resolve().parent)


def _git_root(start: Path) -> Path | None:
    for folder in (start, *start.parents):
        if (folder / ".git").exists():
            return folder
    return None


def _inside(path: Path, folder: Path) -> bool:
    return path == folder or folder in path.parents


def repo_guard(state: Path, d: Derived, extra: Sequence[Path | None] = ()) -> Literal["ok", "warn", "refuse"]:
    """Whether writing to ``state`` is safe: ``refuse`` when it lies inside the project's repo or this server's checkout (a file
    there makes the next build dirty or lands in a public tree), ``warn`` when any other git tree is above it (a dotfiles home),
    else ``ok``. ``extra`` lists more folders to refuse inside (a plugin target's own repo). The state folder need not exist yet."""
    resolved = state.resolve()
    for folder in (d.repo, server_checkout(), *extra):
        if folder is not None and _inside(resolved, folder.resolve()):
            return "refuse"
    return "warn" if _git_root(resolved) is not None else "ok"


def _shown(state: Path | None, path: Path) -> str:
    if state is not None:
        try:
            return f"{STATE_LABEL}/{path.relative_to(state).as_posix()}"
        except ValueError:
            pass
    return path.name


def _undo(made_files: list[Path], made_dirs: list[Path]) -> None:
    for path in made_files:
        try:
            path.unlink()
        except OSError:
            pass
    for folder in reversed(made_dirs):
        try:
            folder.rmdir()
        except OSError:
            pass


def _make_dirs(folder: Path, made_dirs: list[Path]) -> None:
    missing = []
    probe = folder
    while not probe.exists():
        missing.append(probe)
        probe = probe.parent
    for item in reversed(missing):
        os.mkdir(item, DIR_MODE)
        os.chmod(item, DIR_MODE)
        made_dirs.append(item)


def write_new(files: Mapping[Path, str], state: Path | None = None) -> list[Path]:
    """Write every file in ``files`` or none, never over an existing one. Each file is created ``O_CREAT | O_EXCL`` with mode
    0600, its new folders 0700. An existing target raises :class:`InitRefused` before anything is written; a later failure
    removes only the files (and folders) this call made, then re-raises the ``OSError``. ``state`` is only used to name a target as
    ``<state dir>/...`` in the refusal. Returns the written paths."""
    for path in files:
        if os.path.lexists(path):
            raise InitRefused("target", f"{_shown(state, path)} already exists; init never overwrites (move or delete it, then run again)")
    made_files: list[Path] = []
    made_dirs: list[Path] = []
    try:
        for path, text in files.items():
            _make_dirs(path.parent, made_dirs)
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), FILE_MODE)
            except FileExistsError:
                raise InitRefused("target", f"{_shown(state, path)} appeared while writing; nothing is left of this run") from None
            made_files.append(path)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
    except (OSError, InitRefused):
        _undo(made_files, made_dirs)
        raise
    return made_files
