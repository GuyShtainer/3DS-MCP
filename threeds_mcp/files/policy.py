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

from threeds_mcp.files.paths import (
    OWN_DIR,
    SCHEME,
    SHOT_DIR,
    PathError,
    basename,
    canonical,
    is_image_path,
    is_under,
    key,
    parent,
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
KNOWN_FOLDERS = tuple(key(p) for p in (
    "sdmc:/luma", "sdmc:/Nintendo 3DS", OWN_DIR, SHOT_DIR, f"{OWN_DIR}/probe", f"{OWN_DIR}/testapp", f"{OWN_DIR}/fsmatrix",
))  # fmt: skip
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


def wall_allows(op: str, path: str, grants: Sequence[str] = (), path2: str | None = None, is_file: bool = False) -> bool:
    """True when the console's second wall lets ``op`` through. ``op``: read, write, mkdir, delete, rename (path is
    the source, path2 the destination), grant (``is_file``: the folder exists as a file)."""
    if op == "read":
        return _wall_form(path) == "ok" and path.lower() not in ("/luma/mcp/key.bin", "/luma/mcp/key.bin.tmp")
    if op in ("write", "delete"):
        return _wall_change(path, grants, True)
    if op == "mkdir":
        return _wall_change(path, grants, False)
    if op == "rename":
        return path2 is not None and _wall_change(path, grants, True) and _wall_change(path2, grants, True)
    if op == "grant":
        return _wall_grantable(path, is_file)
    raise ValueError(f"unknown op {op!r}")


def in_probe_tree(canon: str) -> bool:
    """True for ``sdmc:/3ds-mcp/probe`` and everything below it (case-insensitive)."""
    return is_under(key(canon), key(PROBE_ROOT))


def never_write(canon: str) -> bool:
    """True for a path no put may ever write: Luma's tree, the ``Nintendo 3DS`` tree, a file at the card root,
    and a ``boot.firm`` / ``boot.3dsx`` anywhere. Case-insensitive."""
    path_key = key(canon)
    if any(is_under(path_key, zone) for zone in NEVER_WRITE):
        return True
    relative = path_key[len(SCHEME):]
    return "/" not in relative or relative.rsplit("/", 1)[-1] in NEVER_WRITE_NAMES


def valid_stem(stem: str) -> bool:
    """True for a screenshot stem: short, plain characters, no path separators, no ``..``."""
    return bool(_STEM.fullmatch(stem)) and ".." not in stem


def shot_paths(stem: str) -> list[str]:
    """The canonical paths of the files one shot stem can leave in the screenshot directory."""
    return [f"{SHOT_DIR}/{stem}{suffix}" for suffix in SHOT_SUFFIXES]


class Policy:
    """Path decisions over live inputs (manifests, read list, own shots), read afresh on every call."""

    def __init__(
        self,
        manifests: Callable[[], Iterable[Manifest]],
        read_paths: Callable[[], Sequence[str]],
        own_stems: Callable[[], Iterable[str]],
        created: Callable[[str], bool] = lambda canon: False,
        grants: Callable[[], Sequence[str]] = lambda: (),
    ) -> None:
        self._manifests, self._read_paths, self._own_stems = manifests, read_paths, own_stems
        self._grants = grants  # the console's GRANT_LIST folders (``/folder``), read at every connect (PLAN 6.3a)
        self._created = created  # True for a file this server made in this run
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

    def read_prefixes(self) -> list[str]:
        """Case-folded prefixes ``get`` may read under (own screenshots excluded: they are exact names)."""
        return [
            *self._manifest_keys(("logs", "saves", "writable", "optional_saves", "backup")),
            key(OWN_DIR),
            *self._keys(self._read_paths(), "read_paths"),
        ]

    def write_prefixes(self) -> list[str]:
        """Case-folded prefixes ``put`` may write under."""
        prefixes = [*self._manifest_keys(("writable",)), key(OWN_DIR), *self._grant_keys()]
        return [p for p in prefixes if not any(is_under(p, never) for never in NEVER_WRITE)]

    def _grant_keys(self) -> list[str]:
        """Case-folded prefixes of the granted folders that the shared wall accepts (the never list wins over a grant)."""
        return self._keys([f"sdmc:{g}" for g in self._grants() if wall_allows("grant", g)], "granted folders")

    def granted_folders(self) -> list[str]:
        """The granted folders (``/folder`` form) this policy was given."""
        return [g for g in self._grants() if wall_allows("grant", g)]

    def in_allowed_roots(self, canon: str) -> bool:
        """True when ``canon`` is under /3ds-mcp, /3ds or a granted folder (PLAN 6.3a: the answer to ``not_granted``)."""
        path_key = key(canon)
        roots = [key("sdmc:/3ds-mcp"), key("sdmc:/3ds"), *self._grant_keys()]
        return any(is_under(path_key, r) for r in roots)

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
        if is_image_path(canon) or in_probe_tree(canon):
            return False  # the probe tree is closed to get (a failed open there would leak a Rosalina archive handle)
        path_key = key(canon)
        return any(is_under(path_key, p) for p in self.read_prefixes()) or self.is_own_shot(canon)

    def can_stat(self, canon: str) -> bool:
        """True when ``exists`` may stat ``canon``: readable paths, any name in the screenshot directory (the macro
        looks for names it has not created yet), and a manifest's ``transient`` paths (existence only: see
        ``can_size``). A reply reveals existence only. Never a game image or install file."""
        if is_image_path(canon):
            return False
        path_key = key(canon)
        if in_probe_tree(canon):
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

    def can_write(self, canon: str) -> bool:
        """True when ``put`` may write ``canon``."""
        if never_write(canon) or in_probe_tree(canon) or self.is_protected_log(canon):
            return False
        path_key = key(canon)
        return any(path_key.startswith(p + "/") for p in self.write_prefixes())  # strict child (F10)

    def can_list(self, canon: str) -> bool:
        """True when ``ls`` may list directory ``canon``: a readable tree, or the screenshot directory itself
        (never a path named like a game image or install file)."""
        if is_image_path(canon) or in_probe_tree(canon):
            return False
        path_key = key(canon)
        return any(is_under(path_key, p) for p in self.read_prefixes()) or is_under(path_key, key(SHOT_DIR))

    def sav_owners(self, canon: str) -> list[Manifest]:
        """Manifests that may own a ``.sav`` path: those covering it; all of them when none does."""
        path_key = key(canon)
        covering = [
            m for m in self._manifests()
            if any(is_under(path_key, p) for p in self._keys((*m.saves, *m.writable, *m.logs), f"manifest {m.name}"))
        ]  # fmt: skip
        return covering or list(self._manifests())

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

    @staticmethod
    def allowed_text() -> str:
        """A one-line statement of the rule, for refusals."""
        return (
            "allowed: manifest logs/saves/writable paths, sdmc:/3ds-mcp/, this run's own screenshots, "
            "and the read_paths in console.toml (writes: below a manifest writable directory or sdmc:/3ds-mcp/ only, "
            "never sdmc:/luma/, sdmc:/Nintendo 3DS/, card-root files or any boot.firm/boot.3dsx)"
        )
