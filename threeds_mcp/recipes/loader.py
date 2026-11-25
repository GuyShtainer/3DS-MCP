"""Finds and reads recipe files (PLAN 4.1).

A recipe is ``<name>.toml`` addressed as ``<app>/<name>``. Three sources, in this order:

1. the repo: ``<repo_dir>/<app>/recipes/<name>.toml`` (``repo_dir`` is the folder that also holds each shipped app's
   ``app.toml``; only the test app's recipes ship there);
2. the state dir: ``<state dir>/recipes/<app>/<name>.toml``;
3. each ``recipe_dirs`` entry of ``console.toml``: ``<dir>/<app>/<name>.toml``; the file's own ``app`` must equal ``<app>``.

The same ``<app>/<name>`` in two sources is refused as ambiguous (both named). File rules are the manifest's
(``manifests.registry._read_regular`` with ``owned=True``): a plain file, opened without following links, at most 64 KiB,
owned by this user and not group- or world-writable. A ``recipe_dirs`` entry (and its ``<app>`` folder) must be an
absolute directory owned by this user and not group- or world-writable, else it is skipped with a reason. Nothing here
raises out of ``listing``.
"""

from __future__ import annotations

import hashlib
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.manifests.registry import MAX_FILES_PER_DIR, _read_regular
from threeds_mcp.manifests.schema import ManifestError
from threeds_mcp.recipes.schema import MAX_RECIPE_BYTES, Recipe, RecipeError, parse_recipe

SLUG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789_-")
SOURCES = ("repo", "state", "dir")


def _slug(text: str) -> bool:
    return 1 <= len(text) <= 32 and text[0] not in "_-" and set(text) <= SLUG_CHARS


@dataclass(frozen=True)
class LoadedRecipe:
    """A recipe read from disk: the parsed copy, the exact bytes (they go into the run folder) and where it came from."""

    app: str
    name: str
    source: str  # "repo" | "state" | "dir"
    path: str
    recipe: Recipe
    data: bytes
    sha256: str


@dataclass(frozen=True)
class LoadEntry:
    """What happened to one recipe file (or one skipped directory, with ``app`` and ``name`` empty).

    ``status`` is ``ok``, ``invalid``, ``hidden``, ``unreadable``, ``ambiguous`` or ``skipped``."""

    app: str
    name: str
    source: str
    path: str
    status: str
    reason: str = ""
    title: str = ""
    revision: int = 0


@dataclass(frozen=True)
class _Candidate:
    app: str
    name: str
    source: str
    path: Path


class RecipeLoader:
    """The three sources behind ``find`` and ``listing``. Directories are re-read on every call (no cache)."""

    def __init__(self, repo_dir: Path | None, state_dir: Path, recipe_dirs: Sequence[Path | str] = (),
                 log_read_running: bool = False) -> None:  # fmt: skip
        self._log_read_running = log_read_running  # the flag of that name: passed to parse_recipe for the held-step order
        self._repo = Path(repo_dir) if repo_dir is not None else None
        self._state = Path(state_dir)
        self._dirs = tuple(recipe_dirs)

    # ------------------------------------------------------------ discovery
    def _folders(self) -> tuple[list[tuple[str, Path, str, str]], list[LoadEntry]]:
        """(source, folder of ``<name>.toml`` files, app, ``""``) for each app folder, and the skipped directories."""
        found: list[tuple[str, Path, str, str]] = []
        skipped: list[LoadEntry] = []
        if self._repo is not None:
            for app in self._subdirs(self._repo):
                found.append(("repo", self._repo / app / "recipes", app, ""))
        for app in self._subdirs(self._state / "recipes"):
            found.append(("state", self._state / "recipes" / app, app, ""))
        for entry in self._dirs:
            shown = str(entry)
            reason = self._bad_directory(entry, absolute=True)
            if reason:
                skipped.append(LoadEntry("", "", "dir", shown, "skipped", reason))
                continue
            root = Path(entry)
            for app in self._subdirs(root):
                inner = self._bad_directory(root / app, absolute=False)
                if inner:
                    skipped.append(LoadEntry(app, "", "dir", str(root / app), "skipped", inner))
                    continue
                found.append(("dir", root / app, app, ""))
        return found, skipped

    @staticmethod
    def _bad_directory(path: Path | str, *, absolute: bool) -> str:
        """Why ``path`` may not be a recipe folder, or ``""``: absolute, a directory, owned by this user, not group- or
        world-writable."""
        if absolute and (not isinstance(path, (str, os.PathLike)) or not os.path.isabs(path)):
            return "not an absolute path"
        try:
            info = os.lstat(path) if not absolute else os.stat(path)
        except OSError:
            return "not found or unreadable"
        if not stat.S_ISDIR(info.st_mode):
            return "not a directory (links are not followed)" if stat.S_ISLNK(info.st_mode) else "not a directory"
        if info.st_uid != os.geteuid() or info.st_mode & 0o022:
            return "not owned by you, or is writable by others"
        return ""

    @staticmethod
    def _subdirs(folder: Path) -> list[str]:
        """Names of the real (non-link) slug-named directories in ``folder``, at most ``MAX_FILES_PER_DIR``."""
        try:
            names = sorted(os.listdir(folder))[:MAX_FILES_PER_DIR]
        except OSError:
            return []
        out = []
        for name in names:
            if not _slug(name):
                continue
            try:
                if stat.S_ISDIR(os.lstat(folder / name).st_mode):
                    out.append(name)
            except OSError:
                continue
        return out

    def _candidates(self) -> tuple[list[_Candidate], list[LoadEntry]]:
        folders, skipped = self._folders()
        out: list[_Candidate] = []
        for source, folder, app, _ in folders:
            try:
                names = sorted(os.listdir(folder))[:MAX_FILES_PER_DIR]
            except OSError:
                continue
            for file in names:
                stem, dot, suffix = file.rpartition(".")
                if dot and suffix == "toml" and _slug(stem):
                    out.append(_Candidate(app, stem, source, folder / file))
        return out, skipped

    # ------------------------------------------------------------ reading
    def _read(self, candidate: _Candidate) -> LoadedRecipe:
        """Read and parse one candidate; ``RecipeError("unreadable" | "invalid")``."""
        what = f"recipe {candidate.app}/{candidate.name}"
        try:
            data = _read_regular(candidate.path, MAX_RECIPE_BYTES, what, owned=True)
        except FileNotFoundError:
            raise RecipeError("unreadable", f"{what} disappeared") from None
        except ManifestError as exc:
            raise RecipeError("unreadable", str(exc)) from None
        except OSError:
            raise RecipeError("unreadable", f"{what} is unreadable") from None
        recipe = parse_recipe(candidate.name, data, log_read_running=self._log_read_running)
        if recipe.app != candidate.app:
            raise RecipeError("invalid", f"{what}: the file's app is {recipe.app!r}, not the folder's {candidate.app!r}")
        return LoadedRecipe(candidate.app, candidate.name, candidate.source, str(candidate.path), recipe, data,
                            hashlib.sha256(data).hexdigest())  # fmt: skip

    def find(self, app: str, name: str) -> LoadedRecipe:
        """The recipe ``<app>/<name>``. ``RecipeError``: ``invalid`` (a bad name or file), ``ambiguous`` (in two sources),
        ``unreadable`` (not found, or the file rules refuse it)."""
        if not _slug(app) or not _slug(name):
            raise RecipeError("invalid", "a recipe is addressed as <app>/<name>, each 1 to 32 characters of a-z 0-9 _ -")
        candidates, _ = self._candidates()
        hits = [c for c in candidates if c.app == app and c.name == name]
        if not hits:
            raise RecipeError("unreadable", f"no recipe {app}/{name} found")
        if len(hits) > 1:
            where = " and ".join(f"{c.source} ({c.path})" for c in hits)
            raise RecipeError("ambiguous", f"recipe {app}/{name} is in more than one place: {where}")
        return self._read(hits[0])

    def listing(self) -> list[LoadEntry]:
        """Every recipe seen, with its load status; skipped directories with a reason. Never raises."""
        try:
            candidates, skipped = self._candidates()
        except Exception as exc:  # noqa: BLE001 - a listing must not take the tool down
            return [LoadEntry("", "", "", "", "unreadable", f"listing failed ({type(exc).__name__})")]
        counts: dict[tuple[str, str], list[_Candidate]] = {}
        for c in candidates:
            counts.setdefault((c.app, c.name), []).append(c)
        entries: list[LoadEntry] = list(skipped)
        for (app, name), group in sorted(counts.items()):
            for c in group:
                if len(group) > 1:
                    others = ", ".join(f"{o.source} ({o.path})" for o in group if o is not c)
                    entries.append(LoadEntry(app, name, c.source, str(c.path), "ambiguous", f"also in {others}"))
                    continue
                try:
                    loaded = self._read(c)
                    entries.append(LoadEntry(app, name, c.source, str(c.path), "ok", "", loaded.recipe.title,
                                             loaded.recipe.revision))  # fmt: skip
                except RecipeError as exc:
                    entries.append(LoadEntry(app, name, c.source, str(c.path), exc.code, exc.text))
                except Exception as exc:  # noqa: BLE001
                    entries.append(LoadEntry(app, name, c.source, str(c.path), "unreadable", type(exc).__name__))
        return entries
