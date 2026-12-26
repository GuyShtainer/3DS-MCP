"""`3ds-mcp rosalina install`: put the Rosalina-MCP module on the console's SD card (PLAN section 3.2).

The steps, in this order, each stopping at its first failure with a one-line message and exit code 1:

  1. check the build file against `MANIFEST.json` (size, SHA-256) and against the loader's header rules
     (`threeds_mcp.rosalina.cxi.check`: size = contentSize x 0x200, magic NCCH, title `rosalina`, size <= cap);
  2. list `/luma` and `/luma/sysmodules`; an external FIRM, a `cetk` file or another `.cxi` stops the install and is
     named (`--keep NAME` lets one pass; names starting with `._` are ignored);
  3. copy to `rosalina.cxi.new`, read it back from the card, check size, SHA-256 and the header rules again;
  4. swap by delete, then rename, never a rename onto an existing name (PLAN section 6.2a);
  5. read back the three names and print each one's size and SHA-256;
  6. write the link key to `/luma/mcp/key.bin` when the card has none (PLAN section 8.3), and store the same key in
     the server's config folder. The key is never printed. Over `--ftp` no key is written unless `--key-over-ftp` is
     given (the key would cross the Wi-Fi in clear; PLAN section 8.3).

Before the card is touched: the Mac's key state is read (a bad key stops the install), the card must already have a
`/luma` folder, and the size cap is the one in `pins.env`, which the manifest must agree with.

The set must fit the console id (`set_family_problem`): an `o` id (an Old console) takes only the set `old`, every other id
refuses it, and this is checked before the card is touched or anything is asked. An id is only a label: the Old console has
to be named `o1` (`--console o1`) at install. The drill file has no set and goes to any id.

`--drill` installs only the E4 drill file (magic `NCCX`, PLAN section 3.3) and writes no key; a normal install refuses
a file with that magic.

One `Target` interface has two back ends: a mounted folder (`FolderTarget`) and `ftplib` (`FtpTarget`). Paths are
POSIX paths relative to the SD root, for example `luma/sysmodules/rosalina.cxi`.
"""

from __future__ import annotations

import ftplib
import hashlib
import io
import json
import os
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, TextIO

try:
    import fcntl
except ImportError:  # not a POSIX host: no F_FULLFSYNC, plain fsync only
    fcntl = None  # type: ignore[assignment]

from threeds_mcp import config
from threeds_mcp.rosalina import cxi, trialcard

MODULE_DIR = "luma/sysmodules"
MODULE_NAME = "rosalina.cxi"
MODULE = f"{MODULE_DIR}/{MODULE_NAME}"
MODULE_NEW = f"{MODULE}.new"
MODULE_BAK = f"{MODULE}.bak"
MODULE_BAD = f"{MODULE}.bad"  # the module a failed update trial moved aside (rosalina-mcp trial.h)
KEY_DIR = "luma/mcp"
KEY_FILE = f"{KEY_DIR}/key.bin"
KEY_TEMP = f"{KEY_FILE}.new"  # `--new-key` writes here first, then renames over KEY_FILE (R2-N7)
LUMA_DIR = "luma"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BUILD_DIR = PROJECT_ROOT / "rosalina-mcp" / "out"
PINS_FILE = PROJECT_ROOT / "rosalina-mcp" / "pins.env"
DRILL_FILE_NAME = "rosalina-drill.cxi"
FTP_TIMEOUT_S = 15.0

NEXT_STEPS = (
    "With --sd, first: eject the card (diskutil eject MOUNT), put it back in the Mac, and run\n"
    "  3ds-mcp rosalina check --sd MOUNT\n"
    "  It compares the SHA-256 of rosalina.cxi on the card with MANIFEST.json. A remount empties the Mac's cache,\n"
    "  so that is the real read-back. Then put the card in the console.\n"
    "After the install, Guy does three things:\n"
    "  1. With the console on and the debugger on by hand: 3ds-mcp rosalina check\n"
    "     (it says go or no-go for the pinned Luma3DS version).\n"
    "  2. Power off. Hold SELECT, power on, tick \"Enable loading external FIRMs and modules\", press START.\n"
    "     (Once.)\n"
    "  3. The Rosalina menu title now reads \"Rosalina-MCP\". Open \"MCP...\" and turn the toggle on."
)


class InstallError(Exception):
    """A step failed; the message is the one line shown to the user."""


class TargetError(InstallError):
    """The card (folder or FTP) could not do what was asked."""


class Target(Protocol):
    """A card to install onto. Paths are POSIX, relative to the SD root."""

    def listdir(self, path: str) -> list[str]:
        """Names in the folder `path` (no `._` files); an empty list when the folder does not exist."""

    def size(self, path: str) -> int | None:
        """Size of the file `path` in bytes, or None when it does not exist."""

    def read(self, path: str) -> bytes:
        """Whole content of the file `path`."""

    def write(self, path: str, data: bytes) -> None:
        """Create the file `path` (its folder exists) with `data`. Fails when `path` exists."""

    def delete(self, path: str) -> None:
        """Delete the file `path`."""

    def rename(self, source: str, destination: str) -> None:
        """Rename a file to a name that does not exist. Fails when `destination` exists."""

    def make_dir(self, path: str) -> None:
        """Create the folder `path` (its parent exists)."""

    def fresh(self) -> "Target":
        """A target on a new connection (the same object for a folder); used to report the card after a failure."""


def visible(names: Sequence[str]) -> list[str]:
    """Drop the macOS `._name` companion files, which are ignored everywhere (PLAN section 3.2)."""
    return [name for name in names if not name.startswith("._")]


class FolderTarget:
    """A mounted card, or any folder standing in for one."""

    def __init__(self, root: Path) -> None:
        self._root = Path(root)

    def _path(self, path: str) -> Path:
        return self._root.joinpath(*path.split("/"))

    def listdir(self, path: str) -> list[str]:
        try:
            return sorted(visible(os.listdir(self._path(path))))
        except FileNotFoundError:
            return []
        except OSError as exc:
            raise TargetError(f"cannot list {path}: {exc.strerror or type(exc).__name__}") from exc

    def size(self, path: str) -> int | None:
        try:
            return self._path(path).stat().st_size
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise TargetError(f"cannot stat {path}: {exc.strerror or type(exc).__name__}") from exc

    def read(self, path: str) -> bytes:
        try:
            return self._path(path).read_bytes()
        except OSError as exc:
            raise TargetError(f"cannot read {path}: {exc.strerror or type(exc).__name__}") from exc

    def write(self, path: str, data: bytes) -> None:
        try:
            with open(self._path(path), "xb") as handle:
                handle.write(data)
                handle.flush()
                _flush_to_device(handle.fileno())
        except OSError as exc:
            raise TargetError(f"cannot write {path}: {exc.strerror or type(exc).__name__}") from exc

    def delete(self, path: str) -> None:
        try:
            self._path(path).unlink()
        except OSError as exc:
            raise TargetError(f"cannot delete {path}: {exc.strerror or type(exc).__name__}") from exc

    def rename(self, source: str, destination: str) -> None:
        # os.rename would silently replace on a POSIX host; the console's FAT card is not known to, so we never ask.
        if self._path(destination).exists():
            raise TargetError(f"refusing to rename onto the existing {destination}")
        try:
            os.rename(self._path(source), self._path(destination))
        except OSError as exc:
            raise TargetError(f"cannot rename {source}: {exc.strerror or type(exc).__name__}") from exc

    def replace(self, source: str, destination: str) -> None:
        """Rename ``source`` over ``destination`` in one step: the one place a card file is replaced (``--new-key``'s last
        step), so a crash leaves the old file or the new one, never neither. Only a mounted card has it."""
        try:
            os.replace(self._path(source), self._path(destination))
        except OSError as exc:
            raise TargetError(f"cannot replace {destination}: {exc.strerror or type(exc).__name__}") from exc

    def make_dir(self, path: str) -> None:
        try:
            self._path(path).mkdir()
        except OSError as exc:
            raise TargetError(f"cannot create {path}: {exc.strerror or type(exc).__name__}") from exc

    def fresh(self) -> "FolderTarget":
        return self


def _flush_to_device(fd: int) -> None:
    """fsync, and on macOS `F_FULLFSYNC` where the volume supports it (plain fsync does not flush the device cache)."""
    os.fsync(fd)
    full = getattr(fcntl, "F_FULLFSYNC", None)
    if full is not None:
        try:
            fcntl.fcntl(fd, full)
        except OSError:
            pass  # the volume does not support it: the fsync above is all there is


class FtpTarget:
    """The card over FTP (the console's ftpd). `ftp` is a logged-in `ftplib.FTP` or anything with the same calls.

    Existence is decided from the parent folder's listing, never from an error reply: a name in the listing exists, a
    name absent from a successful listing does not, and any other answer (a 5xx on a folder the server lists, a failed
    SIZE on a listed name) stops with a `TargetError`. SIZE gives only the number. `reopen` makes a new connection.
    """

    def __init__(self, ftp: ftplib.FTP, reopen: Callable[[], ftplib.FTP] | None = None) -> None:
        self._ftp = ftp
        self._reopen = reopen

    @staticmethod
    def _abs(path: str) -> str:
        return "/" + path

    def _names(self, path: str) -> list[str] | None:
        """Raw names in the folder `path`, or None when the folder is not there (decided by its parent's listing)."""
        try:
            names = self._ftp.nlst(self._abs(path))
        except ftplib.error_perm as exc:
            if not str(exc).startswith("550") or path == "":
                raise TargetError(f"cannot list {path or '/'}: the server answered {str(exc)[:3]}") from exc
            parent, _, name = path.rpartition("/")
            siblings = self._names(parent)
            if siblings is None or name.casefold() not in {item.casefold() for item in siblings}:
                return None
            raise TargetError(f"cannot list {path}: the server answered 550 for a folder it lists; stopping") from exc
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot list {path or '/'}: {type(exc).__name__}") from exc
        return [name.rstrip("/").rsplit("/", 1)[-1] for name in names]

    def listdir(self, path: str) -> list[str]:
        names = self._names(path)
        return [] if names is None else sorted(visible(names))

    def _lists(self, path: str) -> bool:
        """True when the parent folder's listing shows the name `path`."""
        parent, _, name = path.rpartition("/")
        names = self._names(parent)
        return names is not None and name.casefold() in {item.casefold() for item in names}

    def size(self, path: str) -> int | None:
        if not self._lists(path):
            return None
        try:
            value = self._ftp.size(self._abs(path))
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot stat {path}: the server lists it but SIZE failed ({type(exc).__name__})") from exc
        if value is None:
            raise TargetError(f"cannot stat {path}: the server lists it but gave no SIZE")
        return value

    def probe(self) -> None:
        """Refuse a server whose SIZE does not work on a name it lists (else every size check would be a guess)."""
        names = [n for n in self._names("") or [] if not n.startswith("._")]
        names += [f"{LUMA_DIR}/{n}" for n in visible(self._names(LUMA_DIR) or [])]
        for name in names[:40]:
            try:
                if self._ftp.size(self._abs(name)) is not None:
                    return
            except ftplib.error_perm as exc:
                if str(exc).startswith("550"):
                    continue  # most likely a folder
                raise TargetError(f"the FTP server does not answer SIZE ({str(exc)[:3]}); --ftp is refused") from exc
            except ftplib.all_errors as exc:
                raise TargetError(f"the FTP server failed on SIZE ({type(exc).__name__}); --ftp is refused") from exc
        raise TargetError("cannot confirm that the FTP server answers SIZE (no file to ask about); --ftp is refused")

    def read(self, path: str) -> bytes:
        buffer = io.BytesIO()
        try:
            self._ftp.retrbinary("RETR " + self._abs(path), buffer.write)
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot read {path}: {type(exc).__name__}") from exc
        return buffer.getvalue()

    def write(self, path: str, data: bytes) -> None:
        if self.size(path) is not None:
            raise TargetError(f"refusing to write over the existing {path}")
        try:
            self._ftp.storbinary("STOR " + self._abs(path), io.BytesIO(data))
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot write {path}: {type(exc).__name__}") from exc

    def delete(self, path: str) -> None:
        try:
            self._ftp.delete(self._abs(path))
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot delete {path}: {type(exc).__name__}") from exc

    def rename(self, source: str, destination: str) -> None:
        if self.size(destination) is not None:
            raise TargetError(f"refusing to rename onto the existing {destination}")
        try:
            self._ftp.rename(self._abs(source), self._abs(destination))
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot rename {source}: {type(exc).__name__}") from exc

    def make_dir(self, path: str) -> None:
        try:
            self._ftp.mkd(self._abs(path))
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot create {path}: {type(exc).__name__}") from exc

    def fresh(self) -> "FtpTarget":
        if self._reopen is None:
            return self
        try:
            return FtpTarget(self._reopen(), self._reopen)
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot reconnect: {type(exc).__name__}") from exc


def ensure_dir(target: Target, path: str) -> None:
    """Create `path` and its parents on the card where missing (listing first, so no error is swallowed)."""
    parts = path.split("/")
    for depth in range(1, len(parts) + 1):
        parent = "/".join(parts[: depth - 1])
        name = parts[depth - 1]
        if name not in target.listdir(parent):
            target.make_dir("/".join(parts[:depth]))


def sha256(data: bytes) -> str:
    """Hex SHA-256 of `data`."""
    return hashlib.sha256(data).hexdigest()


@dataclass(frozen=True)
class Build:
    """The build file the install puts on the card, already checked."""

    data: bytes
    sha256: str
    drill: bool
    build_number: int = 0  # from the manifest (0 = none); SELF_UPDATE carries it to the console's page
    manifest: dict[str, object] | None = None  # the manifest the build was checked against (None for a drill); AU4b reads it


def pinned_cap() -> int:
    """`SIZE_CAP` from `pins.env`: the one cap the install trusts (a `MANIFEST.json` can carry an override)."""
    try:
        cap = int(cxi.read_pin_values(PINS_FILE)["SIZE_CAP"], 0)
    except (OSError, KeyError, ValueError) as exc:
        raise InstallError(f"cannot read SIZE_CAP from {PINS_FILE.name} ({type(exc).__name__})") from exc
    if cap <= 0:
        raise InstallError(f"SIZE_CAP in {PINS_FILE.name} is {cap}; set the real cap first")
    return cap


SET_NAME_RE = re.compile(r"[a-z0-9][a-z0-9-]*")


def set_files(set_name: str) -> tuple[str, str]:
    """(module file, manifest file) of a named set in the build folder: `release`, or a debug set such as `h1c`."""
    if not SET_NAME_RE.fullmatch(set_name):
        raise InstallError(f"{set_name!r} is not a set name (lower-case letters, digits and '-')")
    if set_name == "release":
        return "rosalina-release.cxi", "MANIFEST-release.json"
    if set_name == "release-pack":  # build.sh --pack names a release build so; the files carry no "debug"
        return "rosalina-release-pack.cxi", "MANIFEST-release-pack.json"
    return f"rosalina-debug-{set_name}.cxi", f"MANIFEST-debug-{set_name}.json"


def manifest_set(manifest: dict[str, object]) -> str | None:
    """The set a manifest records: its `debug_set`; `release` for an older release manifest; None when unknown.

    A manifest with a `pack` field is a packed build (AU4a2): its set name ends in `-pack`, the name its files carry.
    """
    named = manifest.get("debug_set")
    if isinstance(named, str) and named:
        recorded: str | None = named
    else:
        recorded = "release" if manifest.get("mode") == "release" else None
    if recorded is not None and "pack" in manifest and not recorded.endswith("-pack"):
        return f"{recorded}-pack"
    return recorded


OLD_SETS = ("old", "old-pack")  # the sets built with MCP_OLD3DS_OK (build.sh --debug=old, with or without --pack)
OLD_ID_PREFIX = "o"  # o1 to o4: the Old consoles (MULTI-CONSOLE 2.1)


def set_family_problem(console_id: str, set_name: str | None) -> str | None:
    """May a build of set ``set_name`` (None: not recorded) go to the console ``console_id``? None when it may, else the
    reason as one phrase. An `o` id takes only an Old set, so an unrecorded set is refused there; an Old set goes only to
    an `o` id."""
    old_id = console_id.startswith(OLD_ID_PREFIX)
    if old_id == (set_name in OLD_SETS):
        return None
    found = f"this build is set {set_name or 'unknown'}"
    if old_id:
        return f"{console_id} is an Old console id and takes only the set `old` (--set old); {found}"
    return (f"{console_id} is not an Old console id; {found}, which goes only to an `o` id (an Old console must be named o1 "
            "at install: --console o1)")


def self_update_problem(console_id: str) -> str | None:
    """None when a build may be sent to ``console_id`` over the link, else the reason. No `o` id takes one until an Old
    size cap is pinned."""
    if not console_id.startswith(OLD_ID_PREFIX):
        return None
    return f"{console_id} is an Old console id and takes no update over the link yet; use a card (`rosalina install --sd`)"


def load_build(build_dir: Path, drill: bool, set_name: str | None = None) -> Build:
    """Step 1: read the build file and check it against its manifest, `pins.env` and the loader's header rules.

    A normal install reads `rosalina.cxi` and `MANIFEST.json` and needs every `cxi.check` to pass, so a cut file, a
    padded file, a wrong title or a wrong magic (the drill's `NCCX` too) is refused. A drill install reads
    `rosalina-drill.cxi`, which must fail the magic check and nothing else; it has no manifest (its size is the point).
    With `set_name` the set's own pair is read (`set_files`) and its recorded set must be that name. Without it, a
    debug `MANIFEST.json` is refused: the sitting has to name its set.
    """
    if drill and set_name is not None:
        raise InstallError("--set and --drill do not go together; the drill file belongs to no set")
    name = DRILL_FILE_NAME if drill else MODULE_NAME
    manifest_name = "MANIFEST.json"
    if set_name is not None:
        name, manifest_name = set_files(set_name)
    path = build_dir / name
    try:
        data = path.read_bytes()
    except OSError as exc:
        if set_name is not None and not path.exists():
            raise InstallError(f"no build for set {set_name} in {build_dir.name}/ ({name} is missing); build it first") from exc
        raise InstallError(f"cannot read {path}: {exc.strerror or type(exc).__name__}") from exc
    if drill:
        found = cxi.problems_bytes(data, len(data))  # the drill is over the cap on purpose: its cap is its own size
        if found != ["magic"] or cxi.parse_bytes(data).magic != cxi.MAGIC_DRILL:
            raise InstallError(f"{name} is not a drill file: it must fail the magic check only (failed: {', '.join(found) or 'none'})")
        return Build(data, sha256(data), True)
    manifest_path = build_dir / manifest_name
    if set_name is not None and not manifest_path.exists():
        raise InstallError(f"no build for set {set_name} in {build_dir.name}/ ({manifest_name} is missing); build it first")
    manifest = read_manifest(manifest_path)
    if manifest.get("measure_only"):
        raise InstallError(f"{manifest_name} is a measure-only build; it is not installed")
    recorded = manifest_set(manifest)
    if set_name is not None:
        if recorded != set_name:
            raise InstallError(f"this build is set {recorded or 'unknown'}, the sitting wants {set_name}")
    elif manifest.get("mode") == "debug" or (recorded not in (None, "release", "stock", "drill") and manifest.get("debug")):
        if "debug_set" not in manifest:
            raise InstallError("a debug build from before SZ-1: build it again")
        raise InstallError(f"this is debug set {recorded}: name it with --set {recorded}")
    cap = pinned_cap()
    if manifest["size_cap"] != cap:
        raise InstallError(
            f"{manifest_name} records size cap {manifest['size_cap']} but {PINS_FILE.name} says SIZE_CAP {cap} "
            f"(a SIZE_CAP_OVERRIDE build?); build again with the pinned cap")
    if len(data) >= 4 and data[cxi.NCCH_MAGIC_OFFSET : cxi.NCCH_MAGIC_OFFSET + 4] == cxi.MAGIC_DRILL:
        raise InstallError(f"{name} is a drill file (magic NCCX); install it with --drill or not at all")
    found = cxi.problems_bytes(data, cap)
    if found:
        raise InstallError(f"{name} fails the loader's checks: {', '.join(found)} (size {len(data)}, cap {cap})")
    if len(data) != manifest["size"]:
        raise InstallError(f"{name} is {len(data)} bytes; {manifest_name} says {manifest['size']}")
    digest = sha256(data)
    if digest != manifest["sha256"]:
        raise InstallError(f"{name} does not match the SHA-256 in {manifest_name}")
    number = manifest.get("build_number")
    ok = isinstance(number, int) and not isinstance(number, bool) and 0 < number < 2**32
    return Build(data, digest, False, number if ok else 0, manifest)


def read_manifest(path: Path) -> dict[str, object]:
    """`MANIFEST.json` as a dict with a valid `size`, `size_cap` (positive ints) and `sha256`; else `InstallError`."""
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError(f"cannot read {path.name}: {type(exc).__name__}") from exc
    if not isinstance(manifest, dict):
        raise InstallError(f"{path.name} is not a JSON object")
    for key, kind in (("size", int), ("size_cap", int), ("sha256", str)):
        value = manifest.get(key)
        if not isinstance(value, kind) or isinstance(value, bool):
            raise InstallError(f"{path.name} has no valid {key}")
    if manifest["size"] <= 0 or manifest["size_cap"] <= 0:
        raise InstallError(f"{path.name} has a size or size_cap that is not positive")
    if not re.fullmatch(r"[0-9a-f]{64}", manifest["sha256"]):
        raise InstallError(f"{path.name} has no valid sha256")
    return manifest


_FIXED_MANIFESTS = ("MANIFEST.json", "MANIFEST-release.json", "MANIFEST-debug.json", "MANIFEST-release-pack.json")  # PLAN 3.5 "Which manifests", in this order


def manifest_names(build_dir: Path | None = None) -> list[str]:
    """The manifests to look at: the fixed names (the three of PLAN 3.5, then the packed release's), then every `MANIFEST-debug-<set>.json` in the folder, sorted."""
    folder = build_dir or DEFAULT_BUILD_DIR
    try:
        extra = sorted(p.name for p in folder.glob("MANIFEST-debug-*.json"))
    except OSError:
        extra = []
    return [*_FIXED_MANIFESTS, *extra]


MANIFEST_NAMES = _FIXED_MANIFESTS  # kept for callers that want only the fixed names


def manifest_headrooms(build_dir: Path | None = None) -> list[tuple[int, int, str, str]]:
    """(headroom in bytes, build number, sha256, file name) of each of the three manifests of PLAN 3.5 that passes
    `read_manifest` and has a `build_number`, in the order of `manifest_names`; the others are skipped. Headroom is
    `size_cap - size`."""
    found = []
    for name in manifest_names(build_dir):
        try:
            manifest = read_manifest((build_dir or DEFAULT_BUILD_DIR) / name)
        except InstallError:
            continue
        number = manifest.get("build_number")
        if not isinstance(number, int) or isinstance(number, bool):
            continue
        found.append((int(manifest["size_cap"]) - int(manifest["size"]), number, str(manifest["sha256"]), name))  # type: ignore[call-overload]
    return found


def headroom_for_number(build_dir: Path | None, number: int) -> int | None:
    """The headroom of the manifest whose `build_number` is `number`; None ("not known") when none matches, or when
    two matches have different SHA-256 (a repeated number: PLAN 3.5)."""
    hits = [entry for entry in manifest_headrooms(build_dir) if entry[1] == number]
    if not hits or len({entry[2] for entry in hits}) != 1:
        return None
    return hits[0][0]


def set_for_number(build_dir: Path | None, number: int) -> str | None:
    """The set of the manifest whose `build_number` is `number`: its `debug_set`, `release` for a release manifest;
    None ("not known") when none matches, when two matches differ in SHA-256, or when the set is not recorded."""
    hits = [(name, digest) for _, n, digest, name in manifest_headrooms(build_dir) if n == number]
    if not hits or len({digest for _, digest in hits}) != 1:
        return None
    try:
        return manifest_set(read_manifest((build_dir or DEFAULT_BUILD_DIR) / hits[0][0]))
    except InstallError:
        return None


def headroom_for_sha(build_dir: Path | None, sha256: str | None) -> tuple[int, str] | None:
    """(headroom, manifest file name) of the first manifest whose SHA-256 is `sha256`, else None."""
    for headroom, _, digest, name in manifest_headrooms(build_dir):
        if sha256 is not None and digest == sha256:
            return headroom, name
    return None


def headroom_text(headroom: int) -> str:
    """The headroom as one phrase, bytes and KiB."""
    return f"{headroom} bytes ({headroom / 1024:.1f} KiB) under the size cap"


def find_leftovers(target: Target, keep: Sequence[str]) -> list[str]:
    """Step 2: paths under `/luma` that the loader would take up once the option is on (PLAN section 3.1).

    An external FIRM (`*.firm`), a `cetk` file next to one, or a `.cxi` in `luma/sysmodules` other than ours. A name
    in `keep` is allowed through. `._` files never show up in a listing.
    """
    found = []
    for name in target.listdir(LUMA_DIR):
        lower = name.lower()
        if lower.endswith(".firm") or "cetk" in lower:
            found.append(f"{LUMA_DIR}/{name}")
    for name in target.listdir(MODULE_DIR):
        if name.lower().endswith(".cxi") and name != MODULE_NAME:
            found.append(f"{MODULE_DIR}/{name}")
    return [path for path in found if path.rsplit("/", 1)[-1] not in keep]


def copy_and_verify(target: Target, build: Build) -> None:
    """Step 3: copy to `rosalina.cxi.new`, read it back, and check size, SHA-256 and the header rules again."""
    ensure_dir(target, MODULE_DIR)
    if target.size(MODULE_NEW) is not None:
        target.delete(MODULE_NEW)  # a leftover of a cut run
    target.write(MODULE_NEW, build.data)
    back = target.read(MODULE_NEW)
    if len(back) != len(build.data):
        raise InstallError(f"read-back of {MODULE_NEW}: {len(back)} bytes, wrote {len(build.data)}")
    if sha256(back) != build.sha256:
        raise InstallError(f"read-back of {MODULE_NEW}: SHA-256 differs from what was written")
    if not build.drill:
        found = cxi.problems_bytes(back, max(len(back), 1))
        if found:  # the cap is the manifest's and was checked on the local file; the card copy must pass the rest
            raise InstallError(f"read-back of {MODULE_NEW} fails the loader's checks: {', '.join(found)}")


def already_installed(target: Target, build: Build, out: TextIO) -> bool:
    """True when `rosalina.cxi` on the card already is this build (same size and SHA-256).

    Then a stale `.new` is deleted and the copy and the swap are skipped, so a repeated install never rotates the
    identical build into `.bak` and loses the previous one.
    """
    if target.size(MODULE) != len(build.data) or sha256(target.read(MODULE)) != build.sha256:
        return False
    if target.size(MODULE_NEW) is not None:
        target.delete(MODULE_NEW)
    out.write(f"{MODULE_NAME} on the card already is this build; copy and swap skipped, {MODULE_NAME}.bak kept as it is\n")
    return True


def swap(target: Target) -> None:
    """Step 4: delete, then rename (PLAN sections 3.2 and 6.2a). Never a rename onto an existing name.

    delete an old `.bak` -> rename `.cxi` to `.bak` -> rename `.new` to `.cxi`. A stop between the two renames leaves
    no `rosalina.cxi`. When the command runs again in that state there is no `.cxi` to move, and the `.bak` is the
    previous build, so it is kept rather than deleted; the run then only finishes the last rename.
    """
    if target.size(MODULE_NEW) is None:
        raise InstallError(f"{MODULE_NEW} is missing; nothing to swap in")
    if target.size(MODULE) is not None:
        if target.size(MODULE_BAK) is not None:
            target.delete(MODULE_BAK)
        target.rename(MODULE, MODULE_BAK)
    target.rename(MODULE_NEW, MODULE)


@dataclass(frozen=True)
class NameState:
    """What one of the three fixed names holds on the card."""

    name: str
    size: int | None
    sha256: str | None


def three_names(target: Target) -> list[NameState]:
    """Step 5: read back `.cxi`, `.cxi.bak`, `.cxi.new` and `.cxi.bad`: size and SHA-256 of each, or None when absent."""
    states = []
    for path in (MODULE, MODULE_BAK, MODULE_NEW, MODULE_BAD):
        size = target.size(path)
        digest = None if size is None else sha256(target.read(path))
        states.append(NameState(path.rsplit("/", 1)[-1], size, digest))
    return states


def format_names(states: Sequence[NameState]) -> list[str]:
    """One report line per name."""
    return [f"  {s.name}: absent" if s.size is None else f"  {s.name}: {s.size} bytes, sha256 {s.sha256}" for s in states]


def swap_was_cut(states: Sequence[NameState]) -> bool:
    """True for the state "`.new` and `.bak` there, no `.cxi`" (a swap stopped between its two renames)."""
    by_name = {s.name: s for s in states}
    return by_name[MODULE_NAME].size is None and by_name[f"{MODULE_NAME}.new"].size is not None \
        and by_name[f"{MODULE_NAME}.bak"].size is not None


def mac_key_state(console_id: str = config.ONE_CONSOLE_ID) -> bytes | None:
    """The Mac's stored key, or None when there is none. Any problem with it is an `InstallError` (called before the card
    is touched). When there is no key yet, the config folder (or its first existing parent) must be writable."""
    try:
        key = config.read_rosalina_key() if console_id == config.ONE_CONSOLE_ID else config.read_rosalina_key(console_id)
    except (config.ConfigError, OSError) as exc:
        raise InstallError(f"the Mac's stored key is unusable: {exc if isinstance(exc, config.ConfigError) else type(exc).__name__}") from exc
    if key is None:
        folder = config.console_config_dir(console_id)
        while not folder.exists() and folder != folder.parent:
            folder = folder.parent
        if not os.access(folder, os.W_OK):
            raise InstallError(f"the Mac's config folder {folder} is not writable; the key could not be stored")
    return key


def ensure_key(target: Target, out: TextIO, mac_key: bytes | None, key_over_ftp: bool = False,
               console_id: str = config.ONE_CONSOLE_ID) -> None:
    """Step 6: if the card has no `/luma/mcp/key.bin`, put a 32-byte key there and store the same key in the config.

    The key is `os.urandom(32)`, or the one the Mac already stores when it has one (a new card for a paired Mac must
    not strand that Mac's key). It is written, read back, and only then stored through `config.py`; if the store fails
    the card's copy is deleted again. An existing key on the card is never replaced and never read; when the Mac holds
    none the install fails (exit 1), because that pair can never connect. Over FTP no key is written unless
    `key_over_ftp` (it would cross the Wi-Fi in clear). Nothing here prints or logs the key.
    """
    existing = target.size(KEY_FILE)
    if existing is not None:
        note = "" if existing == config.ROSALINA_KEY_LEN else f" (it is {existing} bytes, not {config.ROSALINA_KEY_LEN}; remove it by hand to make a new one)"
        if mac_key is None:
            raise InstallError(
                f"{KEY_FILE} is already on the card{note} but the Mac holds no key: this Mac cannot connect. Delete "
                f"{KEY_FILE} by hand to make a new pair, or pair by code (M2)")
        out.write(f"key: {KEY_FILE} already on the card, left as it is{note}; the card's key is never read, so the "
                  "Mac cannot tell whether the two match\n")
        return
    if isinstance(target, FtpTarget) and not key_over_ftp:
        out.write("key: not written (over FTP it would cross the Wi-Fi in clear); install once with --sd, "
                  "or add --key-over-ftp\n")
        return
    ensure_dir(target, KEY_DIR)
    key = mac_key or os.urandom(config.ROSALINA_KEY_LEN)
    target.write(KEY_FILE, key)
    if target.read(KEY_FILE) != key:
        target.delete(KEY_FILE)
        raise InstallError(f"read-back of {KEY_FILE} differs from what was written; the key file was removed")
    try:
        # n1 takes today's one-argument call; another id names itself
        if console_id == config.ONE_CONSOLE_ID:
            config.store_rosalina_key(key)
        else:
            config.store_rosalina_key(key, console_id)
    except (config.ConfigError, OSError) as exc:
        cause = str(exc) if isinstance(exc, config.KeyShared) else type(exc).__name__
        try:
            target.delete(KEY_FILE)
        except TargetError as delete_exc:
            raise InstallError(
                f"cannot store the key on the Mac ({cause}) and the key file could not be removed from the card "
                f"({delete_exc}); delete {KEY_FILE} by hand") from exc
        raise InstallError(f"cannot store the key on the Mac ({cause}); the key file was removed from the card") from exc
    out.write(f"key: written to {KEY_FILE} and stored on the Mac (not shown)\n")


def preflight_rekey(target: Target, console_id: str, replace: bool, ask: Callable[[str], str], is_tty: bool) -> bytes | None:
    """`--new-key`, before the card is touched (R2-N7): the checks and the typed confirm. Returns the Mac's key for
    ``console_id`` (None when it holds none), for the rollback. Raises `InstallError` with nothing changed.

    The card's key is read and compared on the Mac only, with every stored id's key. If it equals one, the human types the id
    to re-key for; without a terminal this refuses. `replace` re-keys a card for an id that already holds a key, after a
    typed confirm of that id. A leftover temp key file from a cut run is deleted here."""
    if not isinstance(target, FolderTarget):
        raise InstallError("--new-key works only over --sd: the new key must not cross the Wi-Fi")
    mac_key = mac_key_state(console_id)
    if mac_key is not None and not replace:
        raise InstallError(f"{console_id} already holds a link key on this Mac; add --replace to re-key it (the old key is lost)")
    if mac_key is None and replace:
        raise InstallError(f"{console_id} holds no key on this Mac, so there is nothing to replace; leave out --replace")
    if target.size(KEY_TEMP) is not None:
        target.delete(KEY_TEMP)  # left by a run that was cut off; never the live key
    on_card = target.size(KEY_FILE)
    owner = None
    if on_card == config.ROSALINA_KEY_LEN:
        owner = config.find_key_owner(target.read(KEY_FILE))
        if owner is None and mac_key is not None and target.read(KEY_FILE) == mac_key:
            owner = console_id
    if owner is None and not replace:
        return mac_key
    if owner is not None and owner != console_id:
        prompt = f"this card holds {owner}'s key; type {console_id} to re-key it for {console_id}: "
    elif owner == console_id:
        prompt = f"this card holds {console_id}'s key already; type {console_id} to make a new one: "
    else:
        prompt = f"type {console_id} to replace {console_id}'s key: "
    if not is_tty:
        raise InstallError(f"{prompt.rstrip(': ')}; that needs a terminal to ask, and none is attached. Nothing was changed")
    if ask(prompt).strip() != console_id:
        raise InstallError("stopped: the id was not typed exactly; nothing was changed")
    return mac_key


def write_rekey(target: Target, out: TextIO, console_id: str, old_mac_key: bytes | None) -> None:
    """`--new-key`, step 6: a fresh key, written in the crash-safe order (R2-N7): a temp file on the card, read back, stored
    on the Mac under the id (temp file and rename), and only then the card's temp file renamed over the key file. A crash
    leaves the card holding the old key or the new one, never neither. If the Mac store or the last rename fails, the Mac
    is put back as it was. Nothing here prints or logs the key."""
    if not isinstance(target, FolderTarget):
        raise InstallError("--new-key works only over --sd")
    ensure_dir(target, KEY_DIR)
    key = os.urandom(config.ROSALINA_KEY_LEN)
    target.write(KEY_TEMP, key)
    if target.read(KEY_TEMP) != key:
        target.delete(KEY_TEMP)
        raise InstallError(f"read-back of {KEY_TEMP} differs from what was written; the temp file was removed, the card's key is unchanged")
    try:
        config.store_rosalina_key(key, console_id, replace=old_mac_key is not None)
    except (config.ConfigError, OSError) as exc:
        target.delete(KEY_TEMP)
        cause = str(exc) if isinstance(exc, config.KeyShared) else type(exc).__name__
        raise InstallError(f"cannot store the new key on the Mac ({cause}); the card's key is unchanged") from exc
    try:
        target.replace(KEY_TEMP, KEY_FILE)
    except TargetError as exc:
        _restore_mac_key(console_id, old_mac_key)
        raise InstallError(f"{exc}; the Mac was put back as it was, the card's key may be the old one: run the install again") from exc
    out.write(f"key: a new key was written to {KEY_FILE} and stored on the Mac as {console_id} (not shown)\n")


def _restore_mac_key(console_id: str, old_key: bytes | None) -> None:
    """Put the Mac's key for ``console_id`` back after a failed card step (best effort: the caller says what to do if it fails)."""
    try:
        if old_key is None:
            config.rosalina_key_path(console_id).unlink(missing_ok=True)
        else:
            config.store_rosalina_key(old_key, console_id, replace=True)
    except (config.ConfigError, OSError):
        pass


def state_unknown(target: Target, cause: TargetError) -> InstallError:
    """The error for a `TargetError` after the first card write: the cause, the three-name report if it can be had
    once (on a new connection for FTP), and "state unknown: run check"."""
    then = "then the install again"
    fresh: Target | None = None
    try:
        fresh = target.fresh()
        if any(fresh.size(path) is not None for path in (trialcard.REC_PATH, trialcard.REC_TMP_PATH)):
            then = "then do what it says; never the install while the update record is there"
    except (InstallError, *ftplib.all_errors):
        then = "then do what it says (the update record could not be asked, so not the install)"
    lines = [f"{cause}; state unknown: run `3ds-mcp rosalina check --sd|--ftp`, {then}"]
    try:
        if fresh is None:
            raise InstallError("no new connection")
        lines.append("card now:\n" + "\n".join(format_names(three_names(fresh))))
    except (InstallError, *ftplib.all_errors):
        lines.append("(the card could not be read either)")
    return InstallError("\n".join(lines))


def refuse_open_trial(target: Target) -> None:
    """Refuse the install while a module update on the card is not finished (AUTO-UPDATE-PLAN 4.9, AU4a2).

    The record (`update-trial` or its `.tmp`), or no record and no `rosalina.cxi` with both `.bad` and `.new` there, or a
    card that cannot be asked: the install would delete or overwrite what may be the only good module. Nothing is changed.
    """
    refusal = InstallError(
        "a module update on this card is not finished; nothing was changed. Run `3ds-mcp rosalina check` with the same "
        "--sd or --ftp and do what it says; do not run the install before that")
    try:
        if target.size(trialcard.REC_PATH) is not None:
            raise refusal
        if target.size(trialcard.REC_TMP_PATH) is not None and trialcard.read_record(target).kind != "none":  # a cut `.tmp` alone is "none" (m8)
            raise refusal
        if target.size(MODULE) is None and target.size(MODULE_BAD) is not None and target.size(MODULE_NEW) is not None:
            raise refusal
    except (InstallError, *ftplib.all_errors) as exc:
        if exc is refusal:
            raise
        raise InstallError(f"{refusal} (the card could not be asked: {exc})") from exc


def install(target: Target, build_dir: Path, keep: Sequence[str], drill: bool, out: TextIO, key_over_ftp: bool = False,
            set_name: str | None = None, *, console_id: str = config.ONE_CONSOLE_ID, new_key: bool = False,
            replace: bool = False, ask: Callable[[str], str] = input, is_tty: bool = False) -> None:
    """Run the six steps of PLAN section 3.2. Raises `InstallError` at the first failure. ``console_id`` picks whose key the
    Mac stores (``n1``: today's files); ``new_key`` makes step 6 the re-key of MULTI-CONSOLE 2.1."""
    build = load_build(build_dir, drill, set_name)
    if not drill:  # before the first write and before the re-key question
        wrong = set_family_problem(console_id, manifest_set(build.manifest or {}))
        if wrong:
            raise InstallError(f"{wrong}; nothing was changed")
    refuse_open_trial(target)
    if new_key and drill:
        raise InstallError("--new-key and --drill do not go together: the drill file writes no key")
    old_key = preflight_rekey(target, console_id, replace, ask, is_tty) if new_key else None
    mac_key = None if drill or new_key else mac_key_state(console_id)
    out.write(f"build ok: {len(build.data)} bytes, sha256 {build.sha256}{' (drill)' if drill else ''}\n")
    leftovers = find_leftovers(target, keep)
    if leftovers:
        raise InstallError(
            "stopped: found " + ", ".join(leftovers) + "; remove each one, or pass --keep NAME after reading what it does")
    try:
        if not already_installed(target, build, out):
            copy_and_verify(target, build)
            swap(target)
        out.write("installed:\n")
        out.write("\n".join(format_names(three_names(target))) + "\n")
        if drill:
            out.write("drill file installed; no key written\n")
        elif new_key:
            write_rekey(target, out, console_id, old_key)
        else:
            ensure_key(target, out, mac_key, key_over_ftp, console_id)
    except TargetError as exc:
        raise state_unknown(target, exc) from exc


def _login_failure(exc: BaseException) -> str:
    if isinstance(exc, (ftplib.error_perm, ftplib.error_temp)) and str(exc).startswith(("530", "430")):
        return ("ftpd refused the login; set THREEDS_MCP_FTP_USER and THREEDS_MCP_FTP_PASS, "
                "or [ftp] user/password in console.toml")
    return f"cannot reach the console's FTP server: {type(exc).__name__}"


def open_target(sd: str | None, ftp: str | None, ftp_factory: Callable[[str, int], ftplib.FTP] | None = None,
                console_id: str = config.ONE_CONSOLE_ID) -> Target:
    """Build the back end for `--sd <mount>` or `--ftp <host:port>`; raises `InstallError` for a bad argument.

    The card must already have a `/luma` folder (Luma makes it on its first boot): a wrong volume stops here."""
    if (sd is None) == (ftp is None):
        raise InstallError("give exactly one of --sd <mount> or --ftp <host:port>")
    target: Target
    if sd is not None:
        root = Path(sd)
        if not root.is_dir():
            raise InstallError(f"--sd {sd}: not a folder")
        target = FolderTarget(root)
    else:
        host, _, port_text = (ftp or "").rpartition(":")
        if not host or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
            raise InstallError("--ftp needs host:port, for example 192.0.2.7:5000")
        try:
            config.validate_host(host)
        except config.ConfigError as exc:
            raise InstallError(f"--ftp: {exc}") from exc
        factory = ftp_factory or (lambda ftp_host, ftp_port: _connect_ftp(ftp_host, ftp_port, console_id))
        port = int(port_text)
        try:
            ftp_target = FtpTarget(factory(host, port), lambda: factory(host, port))
        except config.ConfigError as exc:
            raise InstallError(f"--ftp: {exc}") from exc
        except ftplib.all_errors as exc:
            raise InstallError(_login_failure(exc)) from exc
        ftp_target.probe()
        target = ftp_target
    if "luma" not in {name.casefold() for name in target.listdir("")}:
        raise InstallError("the card has no /luma folder (Luma creates it on its first boot): wrong volume, or boot the console once")
    return target


def _connect_ftp(host: str, port: int, console_id: str = config.ONE_CONSOLE_ID) -> ftplib.FTP:
    login = config.read_ftp_login(console_id=console_id)  # n1: env first; then the console's [ftp]; None: anonymous
    client = ftplib.FTP()
    client.connect(host, port, timeout=FTP_TIMEOUT_S)
    if login is None:
        client.login()
    else:
        client.login(login[0], login[1])
    client.voidcmd("TYPE I")
    return client


def run_install(args: object, out: TextIO, err: TextIO, ftp_factory: Callable[[str, int], ftplib.FTP] | None = None,
                *, ask: Callable[[str], str] = input, is_tty: bool = False) -> int:
    """Entry for the CLI: returns 0 when installed, 1 with one line on `err` on any failure."""
    try:
        key_over_ftp = bool(getattr(args, "key_over_ftp", False))
        if key_over_ftp and getattr(args, "ftp") is None:
            raise InstallError("--key-over-ftp only makes sense with --ftp")
        console_id = getattr(args, "console", None)
        new_key, replace = bool(getattr(args, "new_key", False)), bool(getattr(args, "replace", False))
        try:
            if console_id is not None:
                config.validate_console_id(console_id)
        except config.ConfigError as exc:
            raise InstallError(f"--console: {exc}") from exc
        if (new_key or replace) and console_id is None:
            raise InstallError("--new-key and --replace need --console <id>: a re-key never goes to a default console")
        if replace and not new_key:
            raise InstallError("--replace only goes with --new-key")
        if new_key and getattr(args, "ftp") is not None:
            raise InstallError("--new-key works only over --sd: the new key must not cross the Wi-Fi")
        target = open_target(getattr(args, "sd"), getattr(args, "ftp"), ftp_factory, console_id or config.ONE_CONSOLE_ID)
        build_dir = getattr(args, "build_dir") or DEFAULT_BUILD_DIR
        install(target, Path(build_dir), tuple(getattr(args, "keep") or ()), bool(getattr(args, "drill")), out, key_over_ftp,
                getattr(args, "set_name", None), console_id=console_id or config.ONE_CONSOLE_ID, new_key=new_key,
                replace=replace, ask=ask, is_tty=is_tty)
    except InstallError as exc:
        err.write(f"3ds-mcp: rosalina install: {exc}\n")
        return 1
    out.write(NEXT_STEPS + "\n")
    return 0
