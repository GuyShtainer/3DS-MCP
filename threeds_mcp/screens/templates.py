"""Templates: small saved crops of a screen, matched in place (PLAN 3.7).

A template is the pixels of ``region`` of ``screen`` as it looked when saved; ``n3ds_wait_for`` waits
until the same region looks like it again. Files live in ``<state dir>/templates/`` (user data,
never committed): ``<name>.png`` plus ``<name>.json`` with the screen and region.

``match_score`` / ``matches`` are the functions Phase 2 recipes call: a position-fixed comparison
(mean absolute per-channel difference), no scanning.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp.screens.image import ImageError, Pixels, Region, decode_png, encode_png, mean_abs_diff

NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,39}")
DEFAULT_TOLERANCE = 12.0  # mean abs difference per channel (0..255) still counted as the same picture


class TemplateError(ValueError):
    """A template name, file or comparison is invalid."""


@dataclass(frozen=True)
class Template:
    """A saved crop: which screen, where, and what it looked like."""

    name: str
    screen: str
    region: Region
    pixels: Pixels


def match_score(candidate: Pixels, template: Pixels) -> float:
    """Mean absolute per-channel difference of two same-size images (0 = identical)."""
    try:
        return mean_abs_diff(candidate, template)
    except ImageError as exc:
        raise TemplateError(str(exc)) from exc


def matches(candidate: Pixels, template: Pixels, tolerance: float = DEFAULT_TOLERANCE) -> bool:
    """True when ``candidate`` looks like ``template`` within ``tolerance``."""
    return match_score(candidate, template) <= tolerance


def check_template_name(name: str) -> str:
    """Return ``name`` if it is a valid template name; raise ``TemplateError`` otherwise."""
    if not NAME_RE.fullmatch(name):
        raise TemplateError("a template name is 1-40 characters of a-z, 0-9, _ and -")
    return name


class TemplateStore:
    """Templates under ``directory``."""

    def __init__(self, directory: Path) -> None:
        self.directory = directory

    def _paths(self, name: str) -> tuple[Path, Path]:
        check_template_name(name)
        return self.directory / f"{name}.png", self.directory / f"{name}.json"

    def save(self, name: str, screen: str, region: Region, pixels: Pixels) -> Path:
        """Write the template and return the PNG path."""
        png_path, meta_path = self._paths(name)
        self.directory.mkdir(parents=True, exist_ok=True)
        png_path.write_bytes(encode_png(pixels))
        meta_path.write_text(json.dumps({"screen": screen, "region": region.as_list()}) + "\n", encoding="utf-8")
        return png_path

    def load(self, name: str) -> Template:
        """Read a saved template; raise ``TemplateError`` when it is missing or damaged."""
        png_path, meta_path = self._paths(name)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            screen = meta["screen"]
            region = Region.parse(meta["region"], screen)
            pixels = decode_png(png_path.read_bytes())
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise TemplateError(f"template {name!r} is missing or damaged") from exc
        return Template(name, screen, region, pixels)

    def names(self) -> list[str]:
        """The saved template names."""
        if not self.directory.is_dir():
            return []
        return sorted(p.stem for p in self.directory.glob("*.json") if NAME_RE.fullmatch(p.stem))

    def strays(self) -> list[str]:
        """The ``.json`` and ``.png`` files that are no whole template: a name ``names`` skips, or one half of the pair alone.
        Hidden files (a leading dot) are left out."""
        if not self.directory.is_dir():
            return []
        other = {".json": ".png", ".png": ".json"}
        return sorted(p.name for p in self.directory.iterdir() if p.suffix in other and not p.name.startswith(".")
                      and not (NAME_RE.fullmatch(p.stem) and p.with_suffix(other[p.suffix]).is_file()))
