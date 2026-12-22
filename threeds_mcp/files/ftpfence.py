"""The fences of the FTP road, read half (FTP-PLAN 4.1 steps 1 to 4) and the text helper (FTP-F2a).

ftpd has no fences of its own, so every check runs on the Mac, on the normalised path, before any FTP command that names a path.
No policy rule is copied here: the checks that exist are called, in this order: ``image_refusal``, ``LinkFiles.path``, the new
``/luma/mcp`` rule (it holds the pairing key, the settings and the grant list), then ``LinkFiles.read_refusal`` (the policy's read
list, the key folder, the ``..`` and short-name forms). Only the message of its ``Settled`` is used, never ``render``: that would
write ``route="link"`` into an FTP answer.

The text helper puts every path and name that reaches the user through the same masks as the link's listings: title ids always
hidden, game file names hidden where ``Policy.hides_images`` is true for their folder. ftpd's own words are never passed on.

This module imports ``files.tools`` (for ``LinkFiles`` and the masks), so ``tools`` imports it only inside a function.
"""

from __future__ import annotations

from dataclasses import dataclass

from threeds_mcp.files.paths import is_under, key
from threeds_mcp.files.tools import GAME_MASK, LinkFiles, hide_game_files, image_refusal, scrub_path
from threeds_mcp.server.results import Reason, ToolResult, refused

MCP_FOLDER = "/luma/mcp"
MCP_FIX = "the folder holds the link key, the settings and the grant list; no tool reads or changes it over FTP"


@dataclass(frozen=True)
class Fenced:
    """The answer of ``read_fence``: ``path`` is the one spelling the commands use; ``refusal`` is set (and ``path`` empty) when the
    read must end as REFUSED with nothing sent."""

    path: str
    refusal: ToolResult | None = None


def shown_path(files: LinkFiles, path: str) -> str:
    """``path`` as the user may see it: title-id segments hidden, and a last segment that is a game file hidden where only the
    list scope opened its folder (``Policy.hides_images``)."""
    scrubbed = scrub_path(path)
    head, _, name = scrubbed.rpartition("/")
    if name and hide_game_files([name])[0] != name and files.policy.hides_images(f"sdmc:{head or '/'}"):
        name = GAME_MASK
    return f"{head}/{name}"


def shown_text(files: LinkFiles, text: str, *paths: str) -> str:
    """``text`` with each of ``paths`` (as written in it) replaced by its ``shown_path`` form, for a message that names a path."""
    for path in sorted(paths, key=len, reverse=True):
        if path:
            text = text.replace(path, shown_path(files, path))
    return text


def in_mcp_folder(path: str) -> bool:
    """True when ``path`` is ``/luma/mcp`` or below it (case-insensitive, as the card is)."""
    return is_under(key(f"sdmc:{path}"), key(f"sdmc:{MCP_FOLDER}"))


def read_fence(files: LinkFiles, kind: str, text: str) -> Fenced:
    """The read half of 4.1: every check, in order, before a command that names a path. ``kind`` is ``stat``, ``read`` or ``list``;
    ``text`` is the path as the caller was given it. A refusal is REFUSED ``path_policy`` and says nothing ftpd said."""
    if (image := image_refusal(text)) is not None:
        return Fenced("", image)
    path = files.path(text)
    if in_mcp_folder(path):
        return Fenced("", refused(Reason.PATH_POLICY, f"{shown_path(files, path)}: {MCP_FIX}"))
    settled = files.read_refusal(kind, path)
    if settled is not None:
        return Fenced("", refused(Reason.PATH_POLICY, shown_text(files, settled.message or "the policy does not allow this read", path)))
    return Fenced(path)
