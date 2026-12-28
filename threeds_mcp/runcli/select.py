"""Picking the recipes of a ``3ds-mcp run`` batch by ``<app>/<name>`` or a glob (B4 plan section 2.1).

Only ``ok`` entries of the loader's listing match. Every refusal is a ``SelectError`` whose text carries no path from
the loader; it may repeat the pattern the user typed."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fnmatch import fnmatchcase
from typing import Protocol

from threeds_mcp.recipes.loader import LoadedRecipe, LoadEntry
from threeds_mcp.recipes.schema import RecipeError

_GLOB = re.compile(r"[*?\[]")
_PART = re.compile(r"[a-z0-9_*?\[\]!-]{1,32}")


class SelectError(Exception):
    """A pattern that cannot be run (exit 2). The text is safe to print."""


class _Loader(Protocol):
    def listing(self) -> list[LoadEntry]: ...

    def find(self, app: str, name: str) -> LoadedRecipe: ...


@dataclass(frozen=True)
class Selected:
    """One chosen recipe: its listing row, the loaded file, and the label that may reach an output file."""

    entry: LoadEntry
    loaded: LoadedRecipe
    label: str


def public_label(entry: LoadEntry | LoadedRecipe) -> str:
    """``<app>/<name>`` for a repo recipe, else ``local/<sha8>`` (the file's hash when known)."""
    if entry.source == "repo":
        return f"{entry.app}/{entry.name}"
    sha = getattr(entry, "sha256", "") or hashlib.sha256(f"{entry.app}/{entry.name}".encode()).hexdigest()
    return f"local/{sha[:8]}"


def own_inputs(selected: Sequence[Selected], inputs: Mapping[str, str]) -> list[dict[str, str]]:
    """The inputs of each chosen recipe, in order: an input that only another chosen recipe declares is left out (the planner
    refuses an input its recipe does not declare). One that no chosen recipe declares stays, so the planner still refuses it."""
    declared = [set(getattr(getattr(item.loaded, "recipe", None), "inputs", ())) for item in selected]
    known = set().union(*declared)
    return [{k: v for k, v in inputs.items() if k in mine or k not in known} for mine in declared]


def _split(pattern: str) -> tuple[str, str]:
    app, sep, name = pattern.partition("/")
    if not sep or "/" in name or not _PART.fullmatch(app) or not _PART.fullmatch(name):
        raise SelectError("a recipe is named <app>/<name> (or a glob like <app>/*), each part 1 to 32 characters of a-z 0-9 _ -")
    return app, name


def select(loader: _Loader, patterns: list[str] | tuple[str, ...]) -> list[Selected]:
    """The recipes matching ``patterns``, in the order given, each once. ``SelectError``: no pattern, a bad name, an empty
    match, a name that is not ``ok`` or is in two places."""
    if not patterns:
        raise SelectError("no recipe named")
    rows = loader.listing()
    ok = [e for e in rows if e.status == "ok" and e.app and e.name]
    chosen: list[LoadEntry] = []
    for pattern in patterns:
        app, name = _split(pattern)
        hits = [e for e in ok if fnmatchcase(e.app, app) and fnmatchcase(e.name, name)]
        vague = [e for e in rows if e.status == "ambiguous" and fnmatchcase(e.app or "", app) and fnmatchcase(e.name or "", name)]
        if vague:  # m8: a glob never drops an ambiguous recipe in silence
            raise SelectError(f"{pattern} matches a recipe that is ambiguous: it is in more than one place")
        if not hits:
            exact = not _GLOB.search(pattern)
            if exact and any(e.status == "ambiguous" and (e.app, e.name) == (app, name) for e in rows):
                raise SelectError(f"recipe {pattern} is ambiguous: it is in more than one place")
            raise SelectError(f"no recipe matches {pattern}" if exact else f"the glob {pattern} matches no recipe")
        chosen.extend(e for e in hits if e not in chosen)
    out: list[Selected] = []
    for entry in chosen:
        try:
            loaded = loader.find(entry.app, entry.name)
        except RecipeError as exc:
            raise SelectError(f"recipe {exc.code}: the recipe could not be read") from None
        out.append(Selected(entry, loaded, public_label(loaded)))
    return out
