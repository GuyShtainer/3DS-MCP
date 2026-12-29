"""Who may read and write which SD path (PLAN 3.6, rule 7).

Reads: manifest ``logs`` / ``saves`` / ``writable``, ``sdmc:/3ds-mcp/``, this run's own screenshots,
and the user's ``read_paths``. Writes: a STRICT CHILD of a manifest ``writable`` directory or of
``sdmc:/3ds-mcp/`` (the directory itself is never a file name), and never in the fixed never-write
zones (:func:`never_write`), whatever a manifest says.
Manifest and user entries that are not valid canonical paths, or that name the card root, are
ignored (and counted in ``Policy.ignored``); a bad entry never widens access.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass

from threeds_mcp.files.paths import (
    OWN_DIR,
    SCHEME,
    SHOT_DIR,
    PathError,
    basename,
    canonical,
    is_game_path,
    is_image_path,
    is_under,
    key,
    parent,
    strip_put_suffix,
)
from threeds_mcp.server.facade import Manifest

LOG = logging.getLogger(__name__)

# The fixed never-write zones (F9). No manifest, calibration or user file can widen them.
NEVER_WRITE = tuple(key(p) for p in (
    "sdmc:/luma", "sdmc:/Nintendo 3DS", "sdmc:/gm9", "sdmc:/boot9strap", f"{OWN_DIR}/link",
))  # directory trees; the console's own wall (rosalina-mcp policy.c) refuses the same ones  # fmt: skip
NEVER_WRITE_NAMES = ("boot.firm", "boot.3dsx")  # these final names, in any directory
# Also never writable: every file directly at the card root (boot.firm, boot.3dsx and the other root payloads).
# Folders the server knows by name: an open of one fails on Luma (it cannot tell a folder from a file) and a failed open
# leaks an SD archive handle until reboot (tio.c:271-273), so these are refused before any packet is sent.
KIT_INBOX = f"{OWN_DIR}/kit"  # the kit app's inbox (the one kit folder a link command may write); STAT-only for the generic tools (B1, N8)
KIT_STATE = "sdmc:/luma/kit"  # the kit app's own state (journal, undo, copies, results); STAT-only for the generic tools (B1, N8)
KNOWN_FOLDERS = tuple(key(p) for p in (
    "sdmc:/luma", "sdmc:/Nintendo 3DS", OWN_DIR, SHOT_DIR, f"{OWN_DIR}/probe", f"{OWN_DIR}/testapp", f"{OWN_DIR}/fsmatrix",
    KIT_INBOX, KIT_STATE,
))  # fmt: skip
KEY_FOLDER = "sdmc:/luma/mcp"  # Rosalina's pairing key, its temporary, config.ini and grants.txt: no read, size, stat or list, whatever a list says (KF1)
PROBE_ROOT = "sdmc:/3ds-mcp/probe"  # the probe folders: the generic tools may only STAT here (PLAN 3.7); appprobe uses put_new/get_probe_answer
PROTECTED_LOG_NAMES = ("boot.txt", "edges.csv", "frames.csv")  # evidence the app writes, never writable anywhere
LOG_REFUSAL = "refused: this file is a log the app writes (evidence, e.g. boot.txt decides readable addresses); logs are never written or removed"
OSDATA_NAME_CHARS = 8  # the console's process names are at most 8 characters
SHOT_SUFFIXES = ("_top.bmp", "_bot.bmp", "_top_right.bmp")
_STEM = re.compile(r"[0-9A-Za-z_.\-]{1,64}")


# ---- the console's second wall, mirrored (PLAN 6.3, 6.3a) ----
# wall_allows() answers what rosalina-mcp/src/core/policy.c answers, for a console path ("/3ds/x"), so
# tests/files/test_policy_vectors.py can run the shared vector file through both. Written from the rules, not
# from the C code. It shares nothing with Policy above, which works on sdmc:/ spellings and manifests.
WALL_NEVER_TREES = ("/luma", "/nintendo 3ds", "/gm9", "/boot9strap", "/3ds-mcp/link")
WALL_NEVER_FILES = ("/boot.firm", "/boot.3dsx")
WALL_ROOTS = ("/3ds-mcp", "/3ds")
# M6 step 7: the evidence trees; the folder itself is never deleted, renamed or replaced by a file (below it the usual rules).
WALL_EVIDENCE_ROOTS = ("/3ds-mcp/probe", "/3ds-mcp/testapp", "/3ds-mcp/fsmatrix")
WALL_MAX_PATH = 255
WALL_MAX_GRANTS = 16
WALL_BAD_CHARS = frozenset('"*:<>?|')
WALL_PART_SUFFIX = ".mcp-part"


def _wall_form(path: str) -> str:
    """'ok', 'form', 'alias' or 'part' for a console path."""
    if not path or len(path) > WALL_MAX_PATH or path[0] != "/":
        return "form"
    if any(ord(c) < 0x20 or ord(c) > 0x7E or c in WALL_BAD_CHARS for c in path):
        return "form"
    if path == "/":
        return "ok"
    comps = path[1:].split("/")
    if any(c == "" or c == ".." for c in comps):
        return "form"
    for c in comps:
        if "\\" in c or _SHORT_TILDE.search(c) or c[0] == " " or c[-1] in ". ":
            return "alias"
    # PROTOCOL 6.2: the part file of a transfer in flight is no other command's target (reads included)
    return "part" if comps[-1].lower().endswith(WALL_PART_SUFFIX) else "ok"


_SHORT_TILDE = re.compile(r"~[0-9]")


def _wall_under(path: str, root: str) -> bool:
    low = path.lower()
    return low == root or low.startswith(root + "/")


def _wall_is_never(path: str) -> bool:
    low = path.lower()
    if any(_wall_under(low, t) for t in WALL_NEVER_TREES):
        return True
    name = low.rsplit("/", 1)[-1]
    if name in ("boot.firm", "boot.3dsx"):
        return True
    return low.count("/") == 1 and name.endswith(".firm")


def _wall_root_or_parent(path: str) -> bool:
    low = path.lower()
    if low == "/":
        return True
    return any(low != n and _wall_under(n, low) for n in (*WALL_NEVER_TREES, *WALL_NEVER_FILES))


def _wall_grantable(folder: str, is_file: bool = False) -> bool:
    if _wall_form(folder) != "ok":
        return False
    return not (is_file or _wall_root_or_parent(folder) or _wall_is_never(folder))


def _wall_in_root(path: str, grants: Sequence[str], strict: bool) -> bool:
    low = path.lower()
    roots = [*WALL_ROOTS, *(g.lower() for g in list(grants)[:WALL_MAX_GRANTS] if _wall_grantable(g))]
    return any(_wall_under(low, r) and not (strict and low == r) for r in roots)


def _wall_change(path: str, grants: Sequence[str], strict: bool) -> bool:
    if _wall_form(path) != "ok" or _wall_is_never(path) or _wall_root_or_parent(path):
        return False
    return _wall_in_root(path, grants, strict)


def _wall_keep(path: str, grants: Sequence[str]) -> bool:
    """A write, delete or rename end: ``_wall_change`` (strict) and not exactly an evidence tree root."""
    return _wall_change(path, grants, True) and path.lower() not in WALL_EVIDENCE_ROOTS


def wall_allows(op: str, path: str, grants: Sequence[str] = (), path2: str | None = None, is_file: bool = False) -> bool:
    """True when the console's second wall lets ``op`` through. ``op``: read, write, mkdir, delete, rename (path is
    the source, path2 the destination), grant (``is_file``: the folder exists as a file)."""
    if op == "read":
        return _wall_form(path) == "ok" and path.lower() not in ("/luma/mcp/key.bin", "/luma/mcp/key.bin.tmp")
    if op in ("write", "delete"):
        return _wall_keep(path, grants)
    if op == "mkdir":
        return _wall_change(path, grants, False)
    if op == "rename":
        return path2 is not None and _wall_keep(path, grants) and _wall_keep(path2, grants)
    if op == "grant":
        return _wall_grantable(path, is_file)
    raise ValueError(f"unknown op {op!r}")


@dataclass(frozen=True)
class GrantNeed:
    """A folder whose grant could have let a change through: ``folder`` is what a grant would name; ``top_level`` is true when it
    is a new top-level folder (``mkdir`` below ``/``) and not the parent of ``path``."""

    folder: str
    top_level: bool


def grant_need(op: str, path: str, grants: Sequence[str] = ()) -> GrantNeed | None:
    """None, or the folder whose grant would open ``path`` for ``op`` when ``grants`` do not: the one test of "a grant could have
    opened it", shared by ``LinkFiles.wall`` (which then says to ask the user) and the FTP fence (which cannot read the grants)."""
    parent_dir = path.rsplit("/", 1)[0] or "/"
    if op == "mkdir" and parent_dir == "/" and wall_allows("grant", path):
        return GrantNeed(path, True)
    if parent_dir != "/" and wall_allows("mkdir", path, [parent_dir]) and not wall_allows("mkdir", path, grants):
        return GrantNeed(parent_dir, False)
    return None


def in_probe_tree(canon: str) -> bool:
    """True for ``sdmc:/3ds-mcp/probe`` and everything below it (case-insensitive)."""
    return is_under(key(canon), key(PROBE_ROOT))


def in_key_folder(canon: str) -> bool:
    """True for ``sdmc:/luma/mcp`` and everything below it (case-insensitive). The pairing key lives there, so no reader of the
    Mac's Policy (read, size, stat, list) says yes, even when the user's ``read_paths`` names ``sdmc:/luma``."""
    return is_under(key(canon), key(KEY_FOLDER))


def is_card_tag(canon: str) -> bool:
    """True for the card tag file (FULL-FTP-PLAN 4.6): no tool reads, stats or copies it, on any road."""
    return key(canon) == key(f"sdmc:/3ds-mcp/{CARD_TAG_NAME}")


def in_kit_tree(canon: str) -> bool:
    """True for the kit's inbox, its state folder and everything below either (case-insensitive). The generic tools may only STAT
    there: the kit client alone writes ``req-<n>.txt`` and reads ``res-<n>.txt``, the journal and a copy's own files (K10-0 B1, N8)."""
    path_key = key(canon)
    return is_under(path_key, key(KIT_INBOX)) or is_under(path_key, key(KIT_STATE))


LIST_NEVER = tuple(key(p) for p in ("sdmc:/luma", "sdmc:/Nintendo 3DS"))  # trees `ls` never lists; the probe and kit trees too
LUMA_DUMPS = "sdmc:/luma/dumps"
LIST_NEVER_SEGMENTS = ("saves", "extdata")  # a folder of this name at any depth is never listed (when segments=True)


SAVE_ENDINGS = (".sav", ".srm", ".dsv")  # a name that ends so is a save (any letter case)
_SAV_DOT = re.compile(r"\.sav\.[^/]+$", re.IGNORECASE)  # ``.sav.bak``, ``.sav.1``: a copy of a save


def is_save_name(path: str) -> bool:
    """True for a path that is a save by its name alone: it ends in ``.sav``, ``.srm``, ``.dsv`` or ``.sav.<anything>``, or has a
    segment ``saves`` or ``extdata`` (any letter case). Both write roads use this one rule."""
    if path.lower().endswith(SAVE_ENDINGS) or _SAV_DOT.search(path):
        return True
    return any(part.casefold() in LIST_NEVER_SEGMENTS for part in path.split("/"))


def list_never(path_key: str, *, segments: bool) -> bool:
    """True when ``ls`` must never list ``path_key`` (a canonical case-folded key), whatever any scope says: Luma's tree, the
    ``Nintendo 3DS`` tree, the probe tree, the kit trees and, when ``segments``, any ``saves`` / ``extdata`` folder."""
    if any(is_under(path_key, zone) for zone in LIST_NEVER):
        return True
    if in_probe_tree(path_key) or in_kit_tree(path_key):
        return True
    return segments and any(part in LIST_NEVER_SEGMENTS for part in path_key[len(SCHEME):].split("/"))


@dataclass(frozen=True)
class ListSettings:
    """What ``ls`` may list beyond the readable trees: scope ``read`` / ``roots`` / ``all`` and the roots of ``roots``."""

    scope: str
    roots: tuple[str, ...]
    note: str = ""


def never_write(canon: str) -> bool:
    """True for a path no put may ever write: Luma's tree, the ``Nintendo 3DS`` tree, a file at the card root,
    and a ``boot.firm`` / ``boot.3dsx`` anywhere. Case-insensitive."""
    path_key = key(canon)
    if any(is_under(path_key, zone) for zone in NEVER_WRITE):
        return True
    relative = path_key[len(SCHEME):]
    return "/" not in relative or relative.rsplit("/", 1)[-1] in NEVER_WRITE_NAMES


# ---- what the FTP road may copy and change (FULL-FTP-PLAN 4.1) ----
# The user's answers of 2026-12-29, one constant each. Changing one changes nothing else.
FTP_NEW_FILES_ANYWHERE = True  # new files anywhere over FTP, without the yes on the console: "Yes, new files only"
FTP_GAMES_TO_MAC = True  # the user's game files to the Mac: "yes, to where ever best or what the user wants"
FTP_GM9_OUT = True  # /gm9/out listed and copied: "Always allowed"

CARD_TAG_NAME = "card-tag.txt"  # the card tag in /3ds-mcp (4.6): no tool writes, copies or shows it
SAVE_MANAGER_FOLDERS = ("3ds/checkpoint", "3ds/jksm", "3ds/jksv")  # folded; their backups cannot be told from other files
GM9_OUT = ("gm9", "out")
# Closed at any depth (a card backup holds them too): each tuple is a run of folded names.
_FTP_CLOSED_RUNS = (("luma", "mcp"), ("ftpd", "ftpd.cfg"), ("3ds-mcp", CARD_TAG_NAME))
_FTP_NEVER_CHANGE_TREES = (("luma",), ("nintendo 3ds",), ("boot9strap",), ("3ds-mcp", "link"), ("3ds-mcp", "probe"), ("3ds-mcp", "kit"))


def _ftp_parts(path: str) -> list[str]:
    """The folded names of a console path ("/3ds/x"); the extra names of an FTP put are looked through."""
    return [strip_put_suffix(part).casefold() for part in path.split("/") if part]


def _ftp_closed(parts: list[str]) -> str | None:
    """Why ``parts`` is neither listed, copied nor changed over FTP, or None."""
    for run in _FTP_CLOSED_RUNS:
        if any(tuple(parts[i:i + len(run)]) == run for i in range(len(parts))):
            return f"{'/'.join(run)} is a secret of the console or of this server"
    if parts[:2] == ["luma", "kit"]:
        return "luma/kit is the kit app's own state"
    if any(part in (".", "..") for part in parts):
        return "a name of dots is not followed"
    return None


def under_gm9_out(path: str) -> bool:
    """True for ``/gm9/out`` and everything below it: it can hold secrets of one console, so no content of it reaches a reply."""
    return tuple(_ftp_parts(path)[:2]) == GM9_OUT


def ftp_copy_refusal(folder: str, name: str) -> str | None:
    """May ``name`` in ``folder`` be listed or copied over FTP: None, or why not. ``folder`` is a console path ("/3ds") and
    ``name`` the entry as ftpd listed it (any letters; empty asks about ``folder`` itself)."""
    parts = _ftp_parts(f"{folder}/{name}")
    if (closed := _ftp_closed(parts)) is not None:
        return closed
    if not FTP_GM9_OUT and tuple(parts[:2]) == GM9_OUT:
        return "/gm9/out is not opened over FTP"
    if not FTP_GAMES_TO_MAC and is_game_path(f"sdmc:/{'/'.join(parts)}"):
        return "game files are not copied to the Mac"
    return None


def ftp_in_main(path: str) -> bool:
    """True for ``/3ds``, ``/3ds-mcp`` and everything below them: there FTP replaces, renames and deletes as well as adds."""
    return _ftp_parts(path)[:1] in (["3ds"], ["3ds-mcp"])


def ftp_add_opens(canon: str) -> bool:
    """True when a new file or folder over FTP may go where the Mac's never-write list otherwise says no: ``/gm9`` (4.1: "everything
    else, ``/gm9`` included"). Card-root files and the system trees stay closed."""
    return FTP_NEW_FILES_ANYWHERE and is_under(key(canon), key("sdmc:/gm9"))


def ftp_change_refusal(op: str, path: str, exists: bool) -> str | None:
    """May ``op`` (write, mkdir, rename, delete) be done on console path ``path`` over FTP: None, or why not. ``exists``: the card
    already has that name. The manifests' save lists are the caller's to ask; the wall of the link is not repeated here."""
    try:
        canonical(f"{SCHEME}{path.lstrip('/')}")  # a change takes only the strict spelling: no alias, no other letters
    except PathError as exc:
        return str(exc)
    parts = _ftp_parts(path)
    if (closed := _ftp_closed(parts)) is not None:
        return closed
    joined, last = "/".join(parts), parts[-1]
    if any(tuple(parts[:len(tree)]) == tree for tree in _FTP_NEVER_CHANGE_TREES):
        return f"{path} is in a system or evidence folder that FTP never changes"
    if last in NEVER_WRITE_NAMES or (len(parts) == 1 and (last.startswith("boot.") or last.endswith(".firm"))):
        return f"{path} is a boot file"
    if is_save_name(f"/{joined}") or any(is_under(joined, folder) for folder in SAVE_MANAGER_FOLDERS):
        return f"{path} is a save, or in a save manager's folder"
    if ftp_in_main(path):
        return f"{path} is one of the two main folders" if len(parts) == 1 and op in ("rename", "delete") else None
    if not FTP_NEW_FILES_ANYWHERE:
        return f"{path}: outside /3ds and /3ds-mcp only the link changes anything (route=\"link\")"
    if op not in ("write", "mkdir"):
        return f"{path}: outside /3ds and /3ds-mcp FTP only adds; replace, rename and delete need route=\"link\""
    if exists:
        other = "" if parts[0] == "gm9" else " (route=\"link\" replaces)"  # the link never writes /gm9 either
        return f"{path} exists already; outside /3ds and /3ds-mcp FTP only adds{other}"
    return None


def valid_stem(stem: str) -> bool:
    """True for a screenshot stem: short, plain characters, no path separators, no ``..``."""
    return bool(_STEM.fullmatch(stem)) and ".." not in stem


def shot_paths(stem: str) -> list[str]:
    """The canonical paths of the files one shot stem can leave in the screenshot directory."""
    return [f"{SHOT_DIR}/{stem}{suffix}" for suffix in SHOT_SUFFIXES]


class Policy:
    """Path decisions over live inputs (manifests, read list, own shots), read afresh on every call. It knows nothing of the
    console's granted folders: they widen only the link wall mirror (``wall_allows``), never this Policy (M6b re-check 2 S1)."""

    def __init__(
        self,
        manifests: Callable[[], Iterable[Manifest]],
        read_paths: Callable[[], Sequence[str]],
        own_stems: Callable[[], Iterable[str]],
        created: Callable[[str], bool] = lambda canon: False,
        *,
        list_settings: Callable[[], ListSettings] | None = None,
    ) -> None:
        self._manifests, self._read_paths, self._own_stems = manifests, read_paths, own_stems
        self._created = created  # True for a file this server made in this run
        self._list_settings = list_settings or (lambda: ListSettings("read", ()))
        self.ignored: list[str] = []

    def _keys(self, entries: Iterable[str], where: str) -> list[str]:
        keys = []
        for entry in entries:
            try:
                keys.append(key(canonical(entry, allow_trailing_slash=True)))
            except PathError as exc:
                note = f"{where}: {entry!r}: {exc}"
                if note not in self.ignored:
                    self.ignored.append(note)
                    LOG.warning("ignoring %s", note)
        return keys

    def _manifest_keys(self, fields: Sequence[str]) -> list[str]:
        out: list[str] = []
        for manifest in self._manifests():
            for name in fields:
                out += self._keys(getattr(manifest, name), f"manifest {manifest.name} {name}")
        return out

    def save_prefixes(self) -> list[str]:
        """Case-folded keys of every manifest ``saves``, ``optional_saves`` and ``backup`` path (the FTP road never changes them)."""
        return self._manifest_keys(("saves", "optional_saves", "backup"))

    def read_prefixes(self) -> list[str]:
        """Case-folded prefixes ``get`` may read under (own screenshots excluded: they are exact names)."""
        return [
            *self._manifest_keys(("logs", "saves", "writable", "optional_saves", "backup")),
            key(OWN_DIR),
            *self._keys(self._read_paths(), "read_paths"),
        ]

    def write_prefixes(self) -> list[str]:
        """Case-folded prefixes ``put`` may write under."""
        prefixes = [*self._manifest_keys(("writable",)), key(OWN_DIR)]
        return [p for p in prefixes if not any(is_under(p, never) for never in NEVER_WRITE)]

    def open_refusal(self, canon: str) -> str | None:
        """Why an open of ``canon`` must not be sent, or None. Luma cannot tell a folder from a file and a failed open leaks an
        SD archive handle until reboot, so a path that may be a folder is refused here: a known folder, an
        ancestor of any configured path, and any name with no file
        extension unless it is on the allow-list (a manifest saves/optional_saves/backup file, a file this server created
        in this run, this run's own shots)."""
        path_key = key(canon)
        files = set(self._manifest_keys(("saves", "optional_saves", "backup")))
        allowed = path_key in files or self._created(canon) or self.is_own_shot(canon)
        if path_key in KNOWN_FOLDERS:
            return f"{canon} is a folder"
        dirs = [*self._manifest_keys(("logs", "writable", "transient"))]
        everything = [*dirs, *files, *self._keys(self._read_paths(), "read_paths")]
        if any(entry.startswith(path_key + "/") for entry in everything):
            return f"{canon} is a folder (it holds a configured path)"
        if allowed:
            return None
        name = basename(canon)
        if "." not in name[1:]:
            return f"{canon} has no file extension, so it may be a folder (Luma cannot tell, and a failed open leaks a handle)"
        return None

    def is_own_shot(self, canon: str) -> bool:
        """True for ``<SHOT_DIR>/<stem>_top.bmp`` (or _bot, _top_right) of a stem this run created."""
        if key(parent(canon)) != key(SHOT_DIR):
            return False
        name = basename(canon).casefold()
        return any(name == (stem + suffix).casefold() for stem in self._own_stems() for suffix in SHOT_SUFFIXES)

    def can_read(self, canon: str) -> bool:
        """True when ``get`` may read ``canon``. A game image or install file is never readable (read time check)."""
        if is_image_path(canon) or in_probe_tree(canon) or in_kit_tree(canon) or in_key_folder(canon) or is_card_tag(canon):
            return False  # the probe tree is closed to get (a failed open there would leak a Rosalina archive handle)
        path_key = key(canon)
        return any(is_under(path_key, p) for p in self.read_prefixes()) or self.is_own_shot(canon)

    def can_stat(self, canon: str) -> bool:
        """True when ``exists`` may stat ``canon``: readable paths, any name in the screenshot directory (the macro
        looks for names it has not created yet), and a manifest's ``transient`` paths (existence only: see
        ``can_size``). A reply reveals existence only. Never a game image or install file."""
        if is_image_path(canon) or in_key_folder(canon) or is_card_tag(canon):
            return False
        path_key = key(canon)
        if in_probe_tree(canon) or in_kit_tree(canon):
            return True  # stat only: existence, never a byte
        return (self.can_read(canon) or is_under(path_key, key(SHOT_DIR))
                or any(is_under(path_key, p) for p in self._manifest_keys(("transient",))))  # fmt: skip

    def can_size(self, canon: str) -> bool:
        """True when ``file_size`` may report ``canon``'s size: readable paths only (a ``transient`` path is not)."""
        return self.can_read(canon)

    def is_protected_log(self, canon: str) -> bool:
        """True for boot.txt / edges.csv / frames.csv in any directory, and anything under a manifest ``logs`` path."""
        path_key = key(canon)
        if path_key.rsplit("/", 1)[-1] in PROTECTED_LOG_NAMES:
            return True
        return any(is_under(path_key, p) for p in self._manifest_keys(("logs",)))

    def protected_trees(self) -> list[str]:
        """Case-folded keys of the folders that hold evidence: every manifest ``logs`` path, the probe tree and the test app's
        and fsmatrix folders. A rename or delete of one of them, or of a folder that holds one, would move the evidence
        out of the wall (or plant a fake), so :meth:`holds_protected_tree` refuses it."""
        return [*self._manifest_keys(("logs",)), key(PROBE_ROOT), key(f"{OWN_DIR}/testapp"), key(f"{OWN_DIR}/fsmatrix")]

    def holds_protected_tree(self, canon: str) -> bool:
        """True when ``canon`` is a protected tree or a folder above one (renaming or deleting it moves the evidence)."""
        path_key = key(canon)
        return any(is_under(tree, path_key) for tree in self.protected_trees())

    def can_write(self, canon: str) -> bool:
        """True when ``put`` may write ``canon``."""
        if never_write(canon) or in_probe_tree(canon) or in_kit_tree(canon) or is_card_tag(canon) or self.is_protected_log(canon):
            return False
        path_key = key(canon)
        return any(path_key.startswith(p + "/") for p in self.write_prefixes())  # strict child (F10)

    def can_list(self, canon: str) -> bool:
        """True when ``ls`` may list directory ``canon``: a readable tree, or the screenshot directory itself
        (never a path named like a game image or install file)."""
        if is_image_path(canon) or in_probe_tree(canon) or in_kit_tree(canon) or in_key_folder(canon):
            return False
        return self._can_list_own(canon) or self.can_list_roots(canon)

    def _can_list_own(self, canon: str) -> bool:
        """The own-list half of ``can_list``: the screenshot directory or the user's own read list (manifests, ``read_paths``,
        ``/3ds-mcp``, ``/3ds``), never a never-list path."""
        path_key = key(canon)
        if is_under(path_key, key(SHOT_DIR)):
            return True
        own = is_under(path_key, key("sdmc:/3ds")) or is_under(path_key, key(OWN_DIR))
        if is_under(path_key, key(LUMA_DUMPS)):  # crash dumps: the one part of Luma's tree the user's own list still opens (plan C1, 4.1)
            return any(is_under(path_key, p) for p in self.read_prefixes())
        return any(is_under(path_key, p) for p in self.read_prefixes()) and not list_never(path_key, segments=not own)

    def can_list_roots(self, canon: str) -> bool:
        """True when the list scope (``roots`` or ``all``) lets ``ls`` list ``canon``; the never-list set and game images
        always win. A root that is the card root or a never-list path is ignored with a note (only ``all`` lists the root)."""
        settings = self._list_settings()
        if settings.note and settings.note not in self.ignored:
            self.ignored.append(settings.note)
            LOG.warning("ignoring %s", settings.note)
        if is_image_path(canon):
            return False
        path_key = key(canon)
        if list_never(path_key, segments=True):
            return False
        if settings.scope == "all":
            return True
        if settings.scope != "roots":
            return False
        card_root = key(SCHEME)
        roots = [r for r in self._keys(settings.roots, "list_roots") if r.rstrip("/") != card_root.rstrip("/") and not list_never(r, segments=True)]
        for entry in settings.roots:
            try:
                root_key = key(canonical(entry, allow_trailing_slash=True))
            except PathError:
                continue
            if root_key not in roots:
                note = f"list_roots: {entry!r}: the card root or a never-list path is not a list root"
                if note not in self.ignored:
                    self.ignored.append(note)
        return any(is_under(path_key, r) for r in roots)

    def sav_owners(self, canon: str) -> list[Manifest]:
        """Manifests that may own a ``.sav`` path: those covering it; all of them when none does."""
        path_key = key(canon)
        covering = [
            m for m in self._manifests()
            if any(is_under(path_key, p) for p in self._keys((*m.saves, *m.writable, *m.logs), f"manifest {m.name}"))
        ]  # fmt: skip
        return covering or list(self._manifests())

    def host_manifests(self) -> list[Manifest]:
        """The accepted manifests of kind ``hbldr_host``: the titles the loader runs a ``.3dsx`` in."""
        from threeds_mcp.gdb.hostfence import is_host  # noqa: PLC0415 - gdb/ imports files/, so not at module level

        return [m for m in self._manifests() if is_host(m)]

    def save_owners(self, canon: str) -> list[Manifest]:
        """Manifests whose save files ``canon`` may be: every manifest whose ``saves`` covers it (whatever its
        suffix), plus, for a ``.sav``, the ``sav_owners``. Empty = not a save file, no running-app check."""
        path_key = key(canon)
        owners = [
            m for m in self._manifests()
            if any(is_under(path_key, p) for p in self._keys(m.saves, f"manifest {m.name} saves"))
        ]  # fmt: skip
        if path_key.endswith(".sav"):
            owners += [m for m in self.sav_owners(canon) if all(m.name != o.name for o in owners)]
        return owners

    def change_owners(self, canon: str) -> list[Manifest]:
        """Manifests whose saves a change of ``canon`` may touch: every manifest with a ``saves``, ``optional_saves``
        or ``backup`` path that covers ``canon`` OR lies below it (so a folder that holds a save counts), plus, for a
        save by its name (``is_save_name``), the ``sav_owners``. Empty = no running-app check. Not covered: a loose save
        that no manifest names, inside a folder that is deleted or renamed."""
        path_key = key(canon)
        owners = [
            m for m in self._manifests()
            if any(is_under(path_key, p) or is_under(p, path_key)
                   for p in self._keys((*m.saves, *m.optional_saves, *m.backup), f"manifest {m.name} saves"))
        ]  # fmt: skip
        if is_save_name(path_key):
            owners += [m for m in self.sav_owners(canon) if all(m.name != o.name for o in owners)]
        return owners

    @staticmethod
    def allowed_text() -> str:
        """A one-line statement of the rule, for refusals."""
        return (
            "allowed: manifest logs/saves/writable paths, sdmc:/3ds-mcp/, this run's own screenshots, "
            "the read_paths in console.toml, and the folders list_scope opens (set list_scope in console.toml) (writes: below a manifest writable directory or sdmc:/3ds-mcp/ only, "
            "never sdmc:/luma/, sdmc:/Nintendo 3DS/, card-root files or any boot.firm/boot.3dsx)"
        )
