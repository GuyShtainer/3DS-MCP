"""The fences of the FTP road: the read half (FTP-PLAN 4.1 steps 1 to 4), the change half (``change_fence``, FTP-F3) and the text
helper (FTP-F2a).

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

from threeds_mcp.files.paths import is_under, key, strip_put_suffix
from threeds_mcp.files.policy import grant_need, in_kit_tree, wall_allows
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


SAVE_FIX = "over FTP this cannot be made safe; use route=\"stock\" with the app closed"
GRANT_FIX = "this folder's permission can only be checked over the Rosalina link"


def _is_save(files: LinkFiles, path: str) -> bool:
    """True for a path in or under a manifest's saves, optional_saves or backup, a folder that holds one, or a name ending in ``.sav``
    (any letter case, also behind an FTP put's temporary or old suffix, which is looked through)."""
    plain = strip_put_suffix(path)
    if plain.lower().endswith(".sav"):
        return True
    keys = {key(f"sdmc:{path}"), key(f"sdmc:{plain}")}
    return any(is_under(one, prefix) or is_under(prefix, one) for prefix in files.policy.save_prefixes() for one in keys)


def change_fence(files: LinkFiles, op: str, path: str, path2: str | None = None) -> ToolResult | None:
    """The change half of 4.1: None, or REFUSED ``path_policy`` with nothing sent. ``op`` is ``write``, ``mkdir``, ``rename`` (``path``
    is the source, ``path2`` the target) or ``delete``; the paths are already normalised (``files.path``). In this order:

    1. ``LinkFiles.mac_refusal``: never-write zones, the probe tree, evidence logs and the folders that hold them, the image-rename
       rule (its message only; ``render`` would write ``route="link"``);
    2. the kit's folders, on every path, whatever the op (the link refuses them too; this check does not rely on it);
    3. ``wall_allows`` with NO grants: FTP cannot read the console's grant list, so a folder only a grant could open says that it can
       only be checked over the Rosalina link, and names no tool;
    4. saves: no change over FTP (FTP-PLAN 4.6): ``wall_allows`` lets them through, so this is the only guard.
    """
    shown = lambda text: shown_text(files, text, path, path2 or "")  # noqa: E731
    if (mac := files.mac_refusal(op, path, path2)) is not None:
        return refused(Reason.PATH_POLICY, shown(mac.message or f"the policy never allows {op} on {path}"))
    for one in (path, path2):
        if one is not None and in_kit_tree(f"sdmc:{one}"):
            return refused(Reason.PATH_POLICY, shown(f"the policy never allows {op} on {one}: it is a folder of the kit app, which generic tools may only stat"))
    if not wall_allows(op, path, (), path2):
        for one in (path, path2):
            if one is not None and grant_need(op, one) is not None:
                return refused(Reason.PATH_POLICY, shown(f"{one}: {GRANT_FIX}"))
        return refused(Reason.PATH_POLICY, shown(f"the policy never allows {op} on {path}" + (f" -> {path2}" if path2 else "")))
    for one in (path, path2):
        if one is not None and _is_save(files, one):
            return refused(Reason.PATH_POLICY, shown(f"{one}: {SAVE_FIX}"))
    return None
