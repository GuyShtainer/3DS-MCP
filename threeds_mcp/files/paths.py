"""Canonical SD paths (PLAN 3.6).

One spelling per file: ``sdmc:/`` prefix required, printable ASCII only, no ``.``/``..``/empty
segments, no ``\\`` or FAT-illegal characters, no trailing dot or space, no short-name alias
(``NAME~1``), bounded length. ``sdmc:/3ds-mcp/`` is always spelled in lower case; every other
comparison uses :func:`key` (case-folded), because FAT does not care about case.

ASCII only is a deliberate narrowing: Unicode case folding and normalisation could make two
different FAT names compare equal and so slip past a prefix rule.
"""

from __future__ import annotations

import re

SCHEME = "sdmc:/"
MAX_PATH_CHARS = 240  # the whole canonical path, "sdmc:/" included
MAX_SEGMENT_CHARS = 255  # FAT long-file-name limit
OWN_DIR = "sdmc:/3ds-mcp"  # the one spelling of the tool's own directory
SHOT_DIR = "sdmc:/luma/screenshots"

_ILLEGAL = frozenset('\\<>:"|?*')
_SHORT_ALIAS = re.compile(r"~\d")


class PathError(ValueError):
    """The path is not acceptable; the text says why (and states the limit when it is one)."""


def canonical(path: str, *, allow_trailing_slash: bool = False) -> str:
    """Return the canonical form of ``path`` or raise :class:`PathError`.

    ``allow_trailing_slash`` accepts a directory spelling (``sdmc:/a/b/``) and returns it without
    the slash. The root alone is never a valid path.
    """
    if not isinstance(path, str):
        raise PathError("path must be text")
    if not path.startswith(SCHEME):
        raise PathError(f"path must start with {SCHEME!r}")
    rest = path[len(SCHEME):]
    if allow_trailing_slash and rest.endswith("/"):
        rest = rest[:-1]
    if not rest:
        raise PathError("path names no file or directory below sdmc:/")
    for char in rest:
        code = ord(char)
        if code < 0x20 or code == 0x7F:
            raise PathError("path holds a control character or NUL")
        if code > 0x7E:
            raise PathError("path must be printable ASCII")
        if char in _ILLEGAL:
            raise PathError(f"path holds {char!r}, which is not allowed")
    segments = rest.split("/")
    for segment in segments:
        if segment == "":
            raise PathError("path has an empty segment (// or a trailing /)")
        if segment in (".", ".."):
            raise PathError(f"path holds a {segment!r} segment")
        if segment.endswith((".", " ")) or segment.startswith(" "):
            raise PathError("a segment starts with a space or ends with a dot or space")
        if len(segment) > MAX_SEGMENT_CHARS:
            raise PathError(f"a segment is longer than {MAX_SEGMENT_CHARS} characters")
        if _SHORT_ALIAS.search(segment):
            raise PathError("a segment looks like a FAT short-name alias (NAME~1)")
    if segments[0].casefold() == "3ds-mcp":
        segments[0] = "3ds-mcp"
    result = SCHEME + "/".join(segments)
    if len(result) > MAX_PATH_CHARS:
        raise PathError(f"path is longer than {MAX_PATH_CHARS} characters")
    return result


def key(canon: str) -> str:
    """Return the comparison key of a canonical path (case-folded)."""
    return canon.casefold()


def is_under(path_key: str, prefix_key: str) -> bool:
    """True when ``path_key`` equals ``prefix_key`` or lies below it (segment boundaries)."""
    return path_key == prefix_key or path_key.startswith(prefix_key + "/")


def parent(canon: str) -> str:
    """Return the parent directory of a canonical path (``sdmc:/`` for a top-level name)."""
    head = canon.rsplit("/", 1)[0]
    return SCHEME if head == "sdmc:" else head


def basename(canon: str) -> str:
    """Return the last segment."""
    return canon.rsplit("/", 1)[1]


# A game image or install file is never read, checked or listed, whatever manifest list covers its directory.
GAME_EXTENSIONS = (
    ".nds", ".gba", ".gb", ".gbc", ".3ds", ".cci", ".cia", ".app", ".cxi", ".dsi", ".srl",
    ".sfc", ".smc", ".z64", ".n64", ".v64", ".nes", ".sms", ".gg", ".rom", ".nsp", ".xci",
)  # fmt: skip
APP_ARCHIVE_EXTENSIONS = (".3dsx", ".elf", ".zip", ".7z", ".rar")  # apps and archives: not games (FULL-FTP-PLAN 4.1)
IMAGE_EXTENSIONS = GAME_EXTENSIONS + APP_ARCHIVE_EXTENSIONS  # every road but a download treats them alike


# The extra names of a put over FTP (FTP-PLAN 4.3): the temporary ``X.mcp-ftp-<6 hex digits>`` and ``X.mcp-ftp-old``.
_PUT_SUFFIX = re.compile(r"\.mcp-ftp-(?:old|[0-9a-f]{6})$", re.IGNORECASE)


def strip_put_suffix(canon: str) -> str:
    """Remove a trailing ``.mcp-ftp-old`` or ``.mcp-ftp-<6 hex digits>`` (again, until none is left); a trailing ``/`` is ignored.

    A leftover of an FTP put (``r.gba.mcp-ftp-old``) must stay as closed as the image it was made from.
    """
    name = canon.rstrip("/")
    while (stripped := _PUT_SUFFIX.sub("", name)) != name:
        name = stripped
    return name


def is_image_path(canon: str) -> bool:
    """True when the path (a trailing ``/`` ignored) ends in a game-image or package extension, case-insensitively.

    The extra names of an FTP put (see :func:`strip_put_suffix`) are looked through.
    """
    return strip_put_suffix(canon).casefold().endswith(IMAGE_EXTENSIONS)


# What a name from the card may hold: no ANSI sequence and no unprintable character (a zero-width space, a bell, an escape).
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[@-Z\\-_])")
TITLE_NAME = re.compile(r"(?:[0-9A-Fa-f]{16}){1,2}(\.[^/]*)?")  # a title id as a folder or file name, with or without an extension
TITLE_MASK = "[a title id]"


def is_game_path(canon: str) -> bool:
    """True when the path names a game image or package: :func:`is_image_path` without the apps and archives."""
    return strip_put_suffix(canon).casefold().endswith(GAME_EXTENSIONS)


def strip_unprintable(text: str) -> str:
    """``text`` without ANSI escape sequences and without unprintable characters (what a name on the card may not carry to the user)."""
    return "".join(char for char in _ANSI.sub("", text) if char.isprintable())


def title_mask(raw_name: str) -> str | None:
    """The mask text (``[a title id]``) for a raw entry name that is a title id, else None. The one judge of that rule.

    The name is judged after :func:`strip_unprintable` and after :func:`strip_put_suffix`, so a title id with a zero-width space
    at its end, or the leftover of a put (``<id>.cia.mcp-ftp-old``), is masked like the plain name.
    """
    judged = strip_put_suffix(strip_unprintable(raw_name))
    return TITLE_MASK if TITLE_NAME.fullmatch(judged) else None
