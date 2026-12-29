"""The host files ``n3ds_put`` may read: an allowlist, then a denylist, then an inode-checked read (PLAN 3.6).

A local file is read only from (a) the current run folder or (b) a directory listed in ``put_sources`` in
``console.toml``. The path is resolved with ``realpath`` and compared component by component, case- and
Unicode-normalisation-insensitively (APFS/HFS+ are case-insensitive by default; being stricter costs nothing).
The old denylist stays as a second layer: secret homes, and this tool's own config/state (except ``runs/``, for every
console: ``<state>/runs`` and ``<state>/consoles/<id>/runs``).

The read itself closes the check-then-read gap: ``lstat`` the resolved path, ``open`` it with ``O_NOFOLLOW``,
``fstat`` the open descriptor and require the same device and inode, refuse a file with more than one hard
link, and read only from that descriptor. Where the OS can name the open file (``F_GETPATH``, ``/proc``),
the allow/deny rules are re-applied to that name too, which catches a directory swapped for a symlink.
"""

from __future__ import annotations

import os
import subprocess
import stat as stat_module
import unicodedata
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from threeds_mcp.config import CONSOLES_FOLDER, ConfigError, config_dir, read_console_config, state_dir
from threeds_mcp.server.results import Reason, Refused

# Directories and files under $HOME a put never reads, even from inside a configured source.
SECRET_HOMES = (
    ".ssh", ".aws", ".gnupg", ".claude", ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".gitconfig",
    ".config/gh", ".config/gcloud", ".config/3ds-mcp", ".kube", ".docker", ".azure", ".password-store",
    "Library/Keychains", "Library/Cookies", ".zsh_history", ".bash_history", ".python_history", ".env",
)  # fmt: skip
# Final names that are secrets wherever they sit.
SECRET_NAMES = frozenset({
    ".env", ".netrc", ".git-credentials", ".npmrc", ".pypirc", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519",
    "credentials", "credentials.json", "secrets.json", ".htpasswd",
})  # fmt: skip
READ_CHUNK = 64 << 10
BULK_HINT = '; up to 4 MiB: `route="ftp"` with ftpd open on the console'  # ends a too-large refusal of a stock or link put (and of a stock get)

_Parts = tuple[str, ...]
_open = os.open  # indirection so a test can race the check against the open


def _fold(part: str) -> str:
    return unicodedata.normalize("NFC", part).casefold()


def _parts(path: str | os.PathLike[str]) -> _Parts:
    """The resolved path as folded components."""
    return tuple(_fold(part) for part in Path(os.path.realpath(path)).parts)


def _under(parts: _Parts, root: _Parts) -> bool:
    return len(parts) >= len(root) and parts[: len(root)] == root


def default_put_sources() -> Sequence[str]:
    """``put_sources`` from ``console.toml`` (none when the file is missing or broken)."""
    try:
        return read_console_config().put_sources
    except ConfigError:
        return ()


def _refuse(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def _in_a_runs_folder(below_state: _Parts) -> bool:
    """Whether a path (its parts below the state folder) is in a console's run folders: ``runs/`` or ``consoles/<id>/runs/``."""
    return below_state[:1] == ("runs",) or (below_state[:1] == (CONSOLES_FOLDER,) and below_state[2:3] == ("runs",))


def _closed_folder(parts: _Parts) -> str | None:
    """Why ``parts`` is in a secret folder of this Mac or the tool's own private state, or None."""
    home = _parts(Path.home())
    for relative in SECRET_HOMES:
        if _under(parts, home + tuple(_fold(piece) for piece in relative.split("/"))):
            return f"~/{relative}"
    if _under(parts, _parts(config_dir())):
        return "the tool's config directory"
    state = _parts(state_dir())
    if _under(parts, state) and not _in_a_runs_folder(parts[len(state):]):
        return "the tool's state directory (only runs/ is open)"
    return None


def _denied(parts: _Parts) -> str | None:
    """Why ``parts`` is a secret or the tool's own private state, or None."""
    if (folder := _closed_folder(parts)) is not None:
        return folder
    if parts and parts[-1] in SECRET_NAMES:
        return f"a file named {parts[-1]!r}"
    return None


def denied_name(name: str) -> str | None:
    """Why a single file or folder ``name`` is a secret wherever it sits (``SECRET_NAMES``, and the one-component ``SECRET_HOMES``
    such as ``.ssh`` or ``.gnupg``), or None. A folder copy checks every component below its root with this; ``_denied`` checks the
    real path of each file."""
    folded = _fold(name)
    if folded in SECRET_NAMES:
        return f"a name {name!r} (a secret)"
    if any("/" not in home and folded == _fold(home) for home in SECRET_HOMES):
        return f"a name {name!r} (a secret folder or file)"
    return None


def _allowed_roots(run_folder: Path | None, sources: Iterable[str]) -> list[_Parts]:
    roots = [_parts(run_folder)] if run_folder is not None else []
    roots += [_parts(os.path.expanduser(source)) for source in sources if source]
    return roots


def _how_to_allow(run_folder: Path | None) -> str:
    where = f"the current run folder ({run_folder})" if run_folder else "the current run folder (none is open)"
    return (
        f"a put reads host files only from {where} or from a directory listed in put_sources in console.toml "
        'under the config directory, e.g. put_sources = ["/srv/payloads"]'
    )


def _check_name(real: str, roots: list[_Parts], run_folder: Path | None) -> None:
    parts = _parts(real)
    why = _denied(parts)
    if why is not None:
        raise _refuse(f"put does not read from {why}")
    if not any(_under(parts, root) for root in roots):
        raise _refuse(f"{os.path.basename(real)!r} is outside the allowed host directories; {_how_to_allow(run_folder)}")


def _fd_path(fd: int) -> str | None:
    """The OS's own name for an open descriptor, where it has one."""
    try:
        import fcntl

        if hasattr(fcntl, "F_GETPATH"):
            raw = fcntl.fcntl(fd, fcntl.F_GETPATH, b"\0" * 1024)
            return raw.split(b"\0", 1)[0].decode("utf-8", "replace") or None
    except (ImportError, OSError, ValueError, TypeError):
        pass
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        return None


def read_local(
    local: str,
    cap: int,
    *,
    run_folder: Path | None = None,
    sources: Iterable[str] = (),
    fd_path: Callable[[int], str | None] = _fd_path,
    one_pass: bool = False,
    hint: str = "",
) -> bytes:
    """Return the bytes of host file ``local`` under the rules above; raise ``Refused`` otherwise.

    ``cap`` is the transfer cap; a put moves its bytes twice, so the largest file is ``cap // 2``. A link put sends its bytes
    once (the console checks them itself): its caller passes ``2 * limit`` and ``one_pass=True`` for the link's wording.
    ``hint`` ends a too-large refusal (the stock and link puts say where a bigger file can go; an FTP put says nothing).
    Blocking (a file read): call it in a worker thread.
    """
    if not isinstance(local, str) or not local or "\0" in local:
        raise _refuse("the local path must be non-empty text without NUL")
    real = os.path.realpath(os.path.expanduser(local))
    roots = _allowed_roots(run_folder, sources)
    _check_name(real, roots, run_folder)
    try:
        checked = os.lstat(real)
    except OSError as exc:
        raise _refuse(f"cannot read {local!r}: {exc.strerror}") from exc
    if not stat_module.S_ISREG(checked.st_mode):
        raise _refuse(f"{local!r} is not a regular file")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = _open(real, flags)
    except OSError as exc:
        raise _refuse(f"cannot open {local!r} (a symbolic link or a changed file is refused): {exc.strerror}") from exc
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino):
            raise _refuse(f"{local!r} changed between the check and the open; refused")
        if not stat_module.S_ISREG(opened.st_mode):
            raise _refuse(f"{local!r} is not a regular file")
        if opened.st_nlink > 1:
            raise _refuse(f"{local!r} has {opened.st_nlink} hard links; a put refuses a multiply linked file")
        if 2 * opened.st_size > cap:
            why = "a link put sends its bytes once" if one_pass else "a put moves its bytes twice in 30 s"
            raise _refuse(f"{local!r} is {opened.st_size} bytes; the largest put is {cap // 2} bytes ({why}){hint}")
        named = fd_path(fd)
        if named is not None:
            _check_name(named, roots, run_folder)
        return _read_fd(fd, cap // 2, local)
    finally:
        os.close(fd)


def _read_fd(fd: int, limit: int, local: str) -> bytes:
    """Read the descriptor to EOF, at most ``limit`` bytes (a file that grows is refused)."""
    out = bytearray()
    while True:
        try:
            piece = os.read(fd, READ_CHUNK)
        except BlockingIOError:
            break
        if not piece:
            break
        out += piece
        if len(out) > limit:
            raise _refuse(f"{local!r} grew past the {limit}-byte put limit while being read")
    return bytes(out)


def check_local_folder(local: str, *, run_folder: Path | None = None, sources: Iterable[str] = ()) -> str:
    """The resolved path of host folder ``local`` when a folder copy may read below it (the same allowlist and denylist as a
    single put); ``Refused`` otherwise. The folder itself must be a real directory (not a link)."""
    if not isinstance(local, str) or not local or "\0" in local:
        raise _refuse("the local folder must be non-empty text without NUL")
    real = os.path.realpath(os.path.expanduser(local))
    _check_name(real, _allowed_roots(run_folder, sources), run_folder)
    if (why := denied_name(os.path.basename(real))) is not None:  # the root is held to the same names as every child (re-check N6)
        raise _refuse(f"a folder copy does not read {why}")
    if not os.path.isdir(real):
        raise _refuse(f"{local!r} is not a folder")
    return real


def check_local_source(local: str, *, run_folder: Path | None = None, sources: Iterable[str] = ()) -> str:
    """``check_local_folder``, or for a file the same allowlist and denylist: the resolved path a copy to the card may read."""
    if not isinstance(local, str) or not local or "\0" in local or not os.path.isfile(real := os.path.realpath(os.path.expanduser(local))):
        return check_local_folder(local, run_folder=run_folder, sources=sources)
    _check_name(real, _allowed_roots(run_folder, sources), run_folder)
    if (why := denied_name(os.path.basename(real))) is not None:
        raise _refuse(f"a copy does not read {why}")
    return real


def open_tree_file(root_real: str, path: str) -> tuple[int, os.stat_result]:
    """Open a regular file inside the checked folder ``root_real`` for a folder copy: no symbolic link, one hard link, the same
    inode as the check saw, and the OS's own name for the descriptor still inside the folder. The caller closes the descriptor.
    Raises ``Refused`` (the text says why) otherwise."""
    root = _parts(root_real)
    try:
        checked = os.lstat(path)
    except OSError as exc:
        raise _refuse(f"cannot read {os.path.basename(path)!r}: {exc.strerror}") from exc
    if not stat_module.S_ISREG(checked.st_mode):
        raise _refuse(f"{os.path.basename(path)!r} is not a regular file (a link or a special file is refused)")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = _open(path, flags)
    except OSError as exc:
        raise _refuse(f"cannot open {os.path.basename(path)!r}: {exc.strerror}") from exc
    try:
        opened = os.fstat(fd)
        if (opened.st_dev, opened.st_ino) != (checked.st_dev, checked.st_ino) or not stat_module.S_ISREG(opened.st_mode):
            raise _refuse(f"{os.path.basename(path)!r} changed between the check and the open; refused")
        if opened.st_nlink > 1:
            raise _refuse(f"{os.path.basename(path)!r} has {opened.st_nlink} hard links; a folder copy refuses a multiply linked file")
        named = _fd_path(fd)
        if named is not None and not _under(_parts(named), root):
            raise _refuse(f"{os.path.basename(path)!r} resolves outside the folder; refused")
        for real in (path, named):  # the put denylist on the file's real name, as ``read_local`` does
            if real is not None and (why := _denied(_parts(real))) is not None:
                raise _refuse(f"a folder copy does not read from {why}")
    except BaseException:
        os.close(fd)
        raise
    return fd, opened


# ---- the targets of a download (FULL-FTP-PLAN 4.8) ----
GIT_ARGS_CAP = 500  # paths per ``git check-ignore`` call
GIT_TIMEOUT_S = 30.0


def check_download_folder(folder: Path) -> str | None:
    """Why nothing may be downloaded into ``folder``, or None: it is, with links resolved, a secret folder of this Mac, the tool's
    own private state, or inside a ``.git`` folder."""
    parts = _parts(folder)
    if (why := _closed_folder(parts)) is not None:
        return f"nothing is downloaded into {why}"
    if ".git" in parts:
        return "nothing is downloaded into a .git folder"
    return None


def _ignored(repo: Path, paths: Sequence[str]) -> bool | str:
    """True when git ignores every one of ``paths`` (relative to ``repo``), False when not, or the words of why git could not say.
    The paths go as arguments and the answer is counted: one line comes back for each ignored path, whatever its letters."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}  # no GIT_DIR of a caller redirects it
    for start in range(0, len(paths), GIT_ARGS_CAP):
        batch = [f"./{path}" for path in paths[start:start + GIT_ARGS_CAP]]  # "./": a leading ":" is no pathspec magic
        try:
            done = subprocess.run(["git", "-C", str(repo), "check-ignore", "--", *batch], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, timeout=GIT_TIMEOUT_S, check=False)
        except (OSError, subprocess.SubprocessError):
            return "git could not be run"
        if done.returncode not in (0, 1):  # 1: none of them is ignored
            return "git could not say what the repository ignores"
        if len(done.stdout.splitlines()) != len(batch):
            return False
    return True


def check_download_targets(targets: Sequence[Path], *, root: Path, suggest: Path) -> str | None:
    """Why these files may not be written, or None; asked before the first byte of a download. ``root`` is the folder the call
    chose. Each target, with links resolved, stays under it, outside this Mac's secret folders and ``.git``, and is a new name.
    In a git repository every one of them must be ignored, so a card's files are never committed by accident. ``suggest`` is a
    folder the refusal names."""
    if (why := check_download_folder(root)) is not None:
        return why
    base = _parts(root)
    in_repo: dict[Path, list[str]] = {}
    for target in targets:
        real = Path(os.path.realpath(target.parent)) / target.name
        if not _under(_parts(real), base):
            return f"{target.name!r} would be written outside the chosen folder"
        if (why := check_download_folder(real)) is not None:
            return why
        if os.path.lexists(real):
            return f"{real} exists already; a download only makes new files. {suggest} would do"
        repo = next((folder for folder in real.parents if (folder / ".git").exists()), None)
        if repo is not None:
            in_repo.setdefault(repo, []).append(real.relative_to(repo).as_posix())
    for repo, paths in in_repo.items():
        answer = _ignored(repo, paths)
        if answer is not True:
            why = answer if isinstance(answer, str) else "git does not ignore every file there"
            return f"{root} is inside a git repository and {why}. {suggest} would do"
    return None
