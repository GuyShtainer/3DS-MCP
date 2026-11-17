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
     the server's config folder. The key is never printed.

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

from threeds_mcp import config
from threeds_mcp.rosalina import cxi

MODULE_DIR = "luma/sysmodules"
MODULE_NAME = "rosalina.cxi"
MODULE = f"{MODULE_DIR}/{MODULE_NAME}"
MODULE_NEW = f"{MODULE}.new"
MODULE_BAK = f"{MODULE}.bak"
KEY_DIR = "luma/mcp"
KEY_FILE = f"{KEY_DIR}/key.bin"
LUMA_DIR = "luma"
PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BUILD_DIR = PROJECT_ROOT / "rosalina-mcp" / "out"
DRILL_FILE_NAME = "rosalina-drill.cxi"
FTP_TIMEOUT_S = 15.0

NEXT_STEPS = (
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
                os.fsync(handle.fileno())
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

    def make_dir(self, path: str) -> None:
        try:
            self._path(path).mkdir()
        except OSError as exc:
            raise TargetError(f"cannot create {path}: {exc.strerror or type(exc).__name__}") from exc


class FtpTarget:
    """The card over FTP (the console's ftpd). `ftp` is a logged-in `ftplib.FTP` or anything with the same calls."""

    def __init__(self, ftp: ftplib.FTP) -> None:
        self._ftp = ftp

    @staticmethod
    def _abs(path: str) -> str:
        return "/" + path

    def listdir(self, path: str) -> list[str]:
        try:
            names = self._ftp.nlst(self._abs(path))
        except ftplib.error_perm:
            return []  # 550: no such folder (or an empty one, which FTP servers report the same way)
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot list {path}: {type(exc).__name__}") from exc
        return sorted(visible([name.rstrip("/").rsplit("/", 1)[-1] for name in names]))

    def size(self, path: str) -> int | None:
        try:
            value = self._ftp.size(self._abs(path))
        except ftplib.error_perm:
            return None
        except ftplib.all_errors as exc:
            raise TargetError(f"cannot stat {path}: {type(exc).__name__}") from exc
        return value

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


def load_build(build_dir: Path, drill: bool) -> Build:
    """Step 1: read the build file and check it against its manifest and the loader's header rules.

    A normal install reads `rosalina.cxi` and `MANIFEST.json` and needs every `cxi.check` to pass, so a cut file, a
    padded file, a wrong title or a wrong magic (the drill's `NCCX` too) is refused. A drill install reads
    `rosalina-drill.cxi`, which must fail the magic check and nothing else; it has no manifest (its size is the point).
    """
    name = DRILL_FILE_NAME if drill else MODULE_NAME
    path = build_dir / name
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise InstallError(f"cannot read {path}: {exc.strerror or type(exc).__name__}") from exc
    if drill:
        found = cxi.problems_bytes(data, len(data))  # the drill is over the cap on purpose: its cap is its own size
        if found != ["magic"] or cxi.parse_bytes(data).magic != cxi.MAGIC_DRILL:
            raise InstallError(f"{name} is not a drill file: it must fail the magic check only (failed: {', '.join(found) or 'none'})")
        return Build(data, sha256(data), True)
    manifest = _read_manifest(build_dir / "MANIFEST.json")
    cap = manifest["size_cap"]
    if len(data) >= 4 and data[cxi.NCCH_MAGIC_OFFSET : cxi.NCCH_MAGIC_OFFSET + 4] == cxi.MAGIC_DRILL:
        raise InstallError(f"{name} is a drill file (magic NCCX); install it with --drill or not at all")
    found = cxi.problems_bytes(data, cap)
    if found:
        raise InstallError(f"{name} fails the loader's checks: {', '.join(found)} (size {len(data)}, cap {cap})")
    if len(data) != manifest["size"]:
        raise InstallError(f"{name} is {len(data)} bytes; MANIFEST.json says {manifest['size']}")
    digest = sha256(data)
    if digest != manifest["sha256"]:
        raise InstallError(f"{name} does not match the SHA-256 in MANIFEST.json")
    return Build(data, digest, False)


def _read_manifest(path: Path) -> dict[str, object]:
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise InstallError(f"cannot read {path.name}: {type(exc).__name__}") from exc
    for key, kind in (("size", int), ("size_cap", int), ("sha256", str)):
        if not isinstance(manifest.get(key), kind):
            raise InstallError(f"{path.name} has no valid {key}")
    if not re.fullmatch(r"[0-9a-f]{64}", manifest["sha256"]):
        raise InstallError(f"{path.name} has no valid sha256")
    return manifest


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
    """Step 5: read back `.cxi`, `.cxi.bak` and `.cxi.new`: size and SHA-256 of each, or None when absent."""
    states = []
    for path in (MODULE, MODULE_BAK, MODULE_NEW):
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


def ensure_key(target: Target, out: TextIO) -> None:
    """Step 6: if the card has no `/luma/mcp/key.bin`, put a 32-byte key there and store the same key in the config.

    The key is `os.urandom(32)`, or the one the Mac already stores when it has one (a new card for a paired Mac must
    not strand that Mac's key). It is written, read back, and only then stored through `config.py`; if the store fails
    the card's copy is deleted again. An existing key on the card is never replaced and never read. Nothing here
    prints or logs the key.
    """
    ensure_dir(target, KEY_DIR)
    existing = target.size(KEY_FILE)
    if existing is not None:
        note = "" if existing == config.ROSALINA_KEY_LEN else f" (it is {existing} bytes, not {config.ROSALINA_KEY_LEN}; remove it by hand to make a new one)"
        out.write(f"key: {KEY_FILE} already on the card, left as it is{note}\n")
        return
    try:
        key = config.read_rosalina_key() or os.urandom(config.ROSALINA_KEY_LEN)
    except config.ConfigError as exc:
        raise InstallError(f"the Mac's stored key is unusable: {exc}") from exc
    target.write(KEY_FILE, key)
    if target.read(KEY_FILE) != key:
        target.delete(KEY_FILE)
        raise InstallError(f"read-back of {KEY_FILE} differs from what was written; the key file was removed")
    try:
        config.store_rosalina_key(key)
    except (config.ConfigError, OSError) as exc:
        target.delete(KEY_FILE)
        raise InstallError(f"cannot store the key on the Mac ({type(exc).__name__}); the key file was removed from the card") from exc
    out.write(f"key: written to {KEY_FILE} and stored on the Mac (not shown)\n")


def install(target: Target, build_dir: Path, keep: Sequence[str], drill: bool, out: TextIO) -> None:
    """Run the six steps of PLAN section 3.2. Raises `InstallError` at the first failure."""
    build = load_build(build_dir, drill)
    out.write(f"build ok: {len(build.data)} bytes, sha256 {build.sha256}{' (drill)' if drill else ''}\n")
    leftovers = find_leftovers(target, keep)
    if leftovers:
        raise InstallError(
            "stopped: found " + ", ".join(leftovers) + "; remove each one, or pass --keep NAME after reading what it does")
    copy_and_verify(target, build)
    swap(target)
    out.write("installed:\n")
    out.write("\n".join(format_names(three_names(target))) + "\n")
    if drill:
        out.write("drill file installed; no key written\n")
    else:
        ensure_key(target, out)


def open_target(sd: str | None, ftp: str | None, ftp_factory: Callable[[str, int], ftplib.FTP] | None = None) -> Target:
    """Build the back end for `--sd <mount>` or `--ftp <host:port>`; raises `InstallError` for a bad argument."""
    if (sd is None) == (ftp is None):
        raise InstallError("give exactly one of --sd <mount> or --ftp <host:port>")
    if sd is not None:
        root = Path(sd)
        if not root.is_dir():
            raise InstallError(f"--sd {sd}: not a folder")
        return FolderTarget(root)
    host, _, port_text = (ftp or "").rpartition(":")
    if not host or not port_text.isdigit() or not 1 <= int(port_text) <= 65535:
        raise InstallError("--ftp needs host:port, for example 192.0.2.7:5000")
    try:
        config.validate_host(host)
    except config.ConfigError as exc:
        raise InstallError(f"--ftp: {exc}") from exc
    factory = ftp_factory or _connect_ftp
    try:
        return FtpTarget(factory(host, int(port_text)))
    except ftplib.all_errors as exc:
        raise InstallError(f"cannot reach the console's FTP server: {type(exc).__name__}") from exc


def _connect_ftp(host: str, port: int) -> ftplib.FTP:
    client = ftplib.FTP()
    client.connect(host, port, timeout=FTP_TIMEOUT_S)
    client.login()
    client.voidcmd("TYPE I")
    return client


def run_install(args: object, out: TextIO, err: TextIO, ftp_factory: Callable[[str, int], ftplib.FTP] | None = None) -> int:
    """Entry for the CLI: returns 0 when installed, 1 with one line on `err` on any failure."""
    try:
        target = open_target(getattr(args, "sd"), getattr(args, "ftp"), ftp_factory)
        build_dir = getattr(args, "build_dir") or DEFAULT_BUILD_DIR
        install(target, Path(build_dir), tuple(getattr(args, "keep") or ()), bool(getattr(args, "drill")), out)
    except InstallError as exc:
        err.write(f"3ds-mcp: rosalina install: {exc}\n")
        return 1
    out.write(NEXT_STEPS + "\n")
    return 0
