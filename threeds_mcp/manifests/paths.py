"""A small canonical-path validator for manifest paths.

TODO(wiring): lane F ships ``threeds_mcp/files/paths.py`` (``canonical``); switch to it at wiring and delete
this file. The rules here are the same: ``sdmc:/`` prefix, printable ASCII, no ``.``/``..``/empty segments,
no FAT-illegal characters, no trailing dot or space, no ``NAME~1`` alias, bounded length.
"""

from __future__ import annotations

import re

SCHEME = "sdmc:/"
MAX_PATH_CHARS = 240
MAX_SEGMENT_CHARS = 255
_ILLEGAL = frozenset('\\<>:"|?*')
_SHORT_ALIAS = re.compile(r"~\d")


class PathError(ValueError):
    """The path is not acceptable; the text says why."""


def canonical(path: object, *, allow_trailing_slash: bool = False) -> str:
    """Return the canonical spelling of ``path`` (a trailing ``/`` is kept when allowed) or raise PathError."""
    if not isinstance(path, str):
        raise PathError("path must be text")
    if not path.startswith(SCHEME):
        raise PathError(f"path must start with {SCHEME!r}")
    rest = path[len(SCHEME) :]
    slash = allow_trailing_slash and rest.endswith("/")
    if slash:
        rest = rest[:-1]
    if not rest:
        raise PathError("path names nothing below sdmc:/")
    for char in rest:
        if ord(char) < 0x20 or ord(char) > 0x7E:
            raise PathError("path must be printable ASCII")
        if char in _ILLEGAL:
            raise PathError(f"path holds {char!r}, which is not allowed")
    segments = rest.split("/")
    for segment in segments:
        if segment in ("", ".", ".."):
            raise PathError("path has an empty, '.' or '..' segment")
        if segment.endswith((".", " ")) or segment.startswith(" "):
            raise PathError("a segment starts with a space or ends with a dot or space")
        if len(segment) > MAX_SEGMENT_CHARS:
            raise PathError("a segment is too long")
        if _SHORT_ALIAS.search(segment):
            raise PathError("a segment looks like a FAT short-name alias (NAME~1)")
    if segments[0].casefold() == "3ds-mcp":
        segments[0] = "3ds-mcp"
    result = SCHEME + "/".join(segments) + ("/" if slash else "")
    if len(result) > MAX_PATH_CHARS:
        raise PathError(f"path is longer than {MAX_PATH_CHARS} characters")
    return result


def segments_key(path: str) -> tuple[str, ...]:
    """Case-folded segments of a canonical path (FAT ignores case)."""
    return tuple(part.casefold() for part in path[len(SCHEME) :].rstrip("/").split("/"))
