"""The fences of the FTP road: the read half (FTP-PLAN 4.1 steps 1 to 4), the change half (``change_fence``, FTP-F3) and the text
helper (FTP-F2a).

ftpd has no fences of its own, so every check runs on the Mac, on the normalised path, before any FTP command that names a path.
No policy rule is written here: the checks are called, in this order: ``image_refusal``, ``LinkFiles.path``, the closed places
(``ftp_copy_refusal``: the pairing key, ftpd's settings, the card tag), then, for a call that did not name ``route="ftp"``,
``LinkFiles.read_refusal`` (the policy's read list, the key folder, the ``..`` and short-name forms). Only the message of its ``Settled`` is used, never ``render``: that would
write ``route="link"`` into an FTP answer.

The text helper puts every path and name that reaches the user through the same mask as the link's listings: title ids are always
hidden, game file names are shown. ftpd's own words are never passed on.

This module imports ``files.tools`` (for ``LinkFiles`` and the mask), so ``tools`` imports it only inside a function.
"""

from __future__ import annotations

from dataclasses import dataclass

from threeds_mcp.files.paths import is_under, key, strip_put_suffix
from threeds_mcp.files.policy import (
    SAVE_MANAGER_FOLDERS,
    ftp_change_refusal,
    ftp_copy_refusal,
    ftp_in_main,
    in_kit_tree,
    is_save_name,
    wall_allows,
)
from threeds_mcp.files.tools import LinkFiles, image_refusal, scrub_path
from threeds_mcp.server.results import Reason, ToolResult, refused

CLOSED_FIX = "no tool lists, copies or changes it over FTP"


@dataclass(frozen=True)
class Fenced:
    """The answer of ``read_fence``: ``path`` is the one spelling the commands use; ``refusal`` is set (and ``path`` empty) when the
    read must end as REFUSED with nothing sent."""

    path: str
    refusal: ToolResult | None = None


def shown_path(files: LinkFiles, path: str) -> str:
    """``path`` as the user may see it: title-id segments hidden, as in the link's listings; game file names are shown (mcp-344)."""
    return scrub_path(path)


def shown_text(files: LinkFiles, text: str, *paths: str) -> str:
    """``text`` with each of ``paths`` (as written in it) replaced by its ``shown_path`` form, for a message that names a path."""
    for path in sorted(paths, key=len, reverse=True):
        if path:
            text = text.replace(path, shown_path(files, path))
    return text


def copy_refusal(path: str) -> str | None:
    """``ftp_copy_refusal`` for a whole console path."""
    folder, _, name = path.rpartition("/")
    return ftp_copy_refusal(folder or "/", name)


def read_fence(files: LinkFiles, kind: str, text: str, *, wide: bool) -> Fenced:
    """The read half of 4.1: every check, in order, before a command that names a path. ``kind`` is ``stat``, ``read`` or ``list``;
    ``text`` is the path as the caller was given it. ``wide``: the caller named ``route="ftp"``, so the whole card but the closed
    places is read; without it the policy's read list holds as well. A refusal is REFUSED ``path_policy`` and says nothing ftpd said."""
    if (image := image_refusal(text)) is not None:
        return Fenced("", image)
    path = files.path(text)
    if (why := copy_refusal(path)) is not None:
        return Fenced("", refused(Reason.PATH_POLICY, f"{shown_path(files, path)}: {why}; {CLOSED_FIX}"))
    if wide:
        if not wall_allows("read", path):  # the forms no road takes: a short-name alias, a part file of a transfer
            return Fenced("", refused(Reason.PATH_POLICY, f"{shown_path(files, path)}: this spelling of a path is not read"))
    elif (settled := files.read_refusal(kind, path)) is not None:
        return Fenced("", refused(Reason.PATH_POLICY, shown_text(files, settled.message or "the policy does not allow this read", path)))
    return Fenced(path)


SAVE_FIX = "over FTP this cannot be made safe; use route=\"stock\" with the app closed"
MANAGER_FIX = "this is the folder of a save manager; its backups of saves cannot be told apart from other files over FTP"
SAVE_MANAGER_ROOTS = tuple(key(f"sdmc:/{p}") for p in SAVE_MANAGER_FOLDERS)  # a delete or rename of these is refused


def _is_save(files: LinkFiles, path: str) -> bool:
    """True for a path in or under a manifest's saves, optional_saves or backup, a folder that holds one, or a save by its name
    (``is_save_name``; also behind an FTP put's temporary or old suffix, which is looked through). A folder's insides are only looked at
    in a recursive delete's walk; a rename does not look inside."""
    plain = strip_put_suffix(path)
    if is_save_name(plain):
        return True
    keys = {key(f"sdmc:{path}"), key(f"sdmc:{plain}")}
    return any(is_under(one, prefix) or is_under(prefix, one) for prefix in files.policy.save_prefixes() for one in keys)


def change_fence(files: LinkFiles, op: str, path: str, path2: str | None = None) -> ToolResult | None:
    """The change half of 4.1: None, or REFUSED ``path_policy`` with nothing sent. ``op`` is ``write``, ``mkdir``, ``rename`` (``path``
    is the source, ``path2`` the target), ``delete``, or ``replace`` (a ``write`` onto a file the card already has); the paths are
    already normalised (``files.path``). In this order:

    1. ``LinkFiles.mac_refusal``: never-write zones, the probe tree, evidence logs and the folders that hold them, the image-rename
       rule (its message only; ``render`` would write ``route="link"``). A new file or folder may go into ``/gm9``;
    2. the kit's folders, on every path, whatever the op (the link refuses them too; this check does not rely on it);
    3. the spelling: the forms no road takes (a short-name alias, a part file of a transfer);
    4. inside ``/3ds`` and ``/3ds-mcp``, ``wall_allows`` with no grants;
    5. a save manager's own folder (``SAVE_MANAGER_ROOTS``), deleted or renamed, and saves (``_is_save``): no change over FTP (FTP-PLAN 4.6):
       ``wall_allows`` lets them through, so this is the only guard;
    6. the places of FULL-FTP-PLAN 4.1 (``policy.ftp_change_refusal``): the closed ones, and outside the two folders only adding.

    Nothing here looks at the card: ``write`` and ``mkdir`` outside the two folders pass as if nothing of that name were there, so the
    caller looks first and asks ``replace`` when something is (the safe put does; ``mkdir`` refuses a name that is there by itself)."""
    exists = op == "replace"
    op = "write" if exists else op
    shown = lambda text: shown_text(files, text, path, path2 or "")  # noqa: E731
    adds = op in ("write", "mkdir") and not ftp_in_main(path)
    if (mac := files.mac_refusal(op, path, path2, ftp_add=adds)) is not None:
        reason = Reason.BAD_ARGUMENT if mac.code == "bad_argument" else Reason.PATH_POLICY
        return refused(reason, shown(mac.message or f"the policy never allows {op} on {path}"))
    names = [one for one in (path, path2) if one is not None]
    for one in names:
        if in_kit_tree(f"sdmc:{one}"):
            return refused(Reason.PATH_POLICY, shown(f"the policy never allows {op} on {one}: it is a folder of the kit app, which generic tools may only stat"))
    spelled = all(wall_allows("read", one) for one in names)
    if not spelled or (all(map(ftp_in_main, names)) and not wall_allows(op, path, (), path2)):
        return refused(Reason.PATH_POLICY, shown(f"the policy never allows {op} on {path}" + (f" -> {path2}" if path2 else "")))
    if op in ("delete", "rename") and key(f"sdmc:{path}") in SAVE_MANAGER_ROOTS:
        return refused(Reason.PATH_POLICY, shown(f"{path}: {MANAGER_FIX}"))
    for one in names:
        if _is_save(files, one):
            return refused(Reason.PATH_POLICY, shown(f"{one}: {SAVE_FIX}"))
    for one in names:
        if (why := ftp_change_refusal(op, one, exists)) is not None:
            return refused(Reason.PATH_POLICY, shown(why))
    return None
