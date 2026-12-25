#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Pack the test app's ``.cia`` from a built ``.elf`` and ``.smdh``, and write its build record (UNATTENDED-PLAN 3.4).

  pack_testapp_cia.py [--tools DIR]
  pack_testapp_cia.py --3dsx          only write the record of the built .3dsx (the build machine has no git)

Nothing is compiled: the ``.elf`` and ``.smdh`` come from the build machine. ``--tools`` is the folder with ``makerom`` and
``bannertool``. The record holds the SHA-256 of the ``.cia``, and says ``dirty`` when the ELF's build id does not stand for
the committed sources here. No option sets the commit, the id or "clean". Exit 0 when a record was written (clean or
dirty), 1 when not. No absolute path is printed. There is one record: the last run decides which file may be sent.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threeds_mcp.initcmd.makefile import read_makefile  # noqa: E402
from threeds_mcp.initcmd.model import InitRefused  # noqa: E402
from threeds_mcp.install import scan  # noqa: E402
from threeds_mcp.install.cia import CiaError, install_facts, read_regular  # noqa: E402
from threeds_mcp.manifests.elf import MAX_ELF_BYTES  # noqa: E402
from threeds_mcp.testapp import TEST_APP_TITLE_ID  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
APP_FOLDER = "testapp"
PROBE_RSF = "app-kit.rsf"  # the Makefile's choice for MCPPROBE=1: a +probe build asks for more services than app.rsf gives
SOURCE_FOLDERS = ("testapp", "debugprobe")  # debugprobe too: a +probe build compiles it
TOOL_FOLDERS = ("../../tools/bin", "../../../../../tools/bin")  # the main checkout's, then a lane worktree's
TOOL_NAMES = ("makerom", "bannertool")
DEFINES = ("APP_TITLE", "APP_PRODUCT_CODE", "APP_UNIQUE_ID", "APP_SYSTEM_MODE", "APP_SYSTEM_MODE_EXT", "APP_SAVE_SIZE")
TOOL_TIMEOUT_S = 120
GIT_TIMEOUT_S = 60
MAX_SMDH_BYTES = 1 << 20
MAX_CIA_BYTES = 64 << 20
MAX_3DSX_BYTES = 64 << 20
_BUILD_ID = re.compile(r"([0-9a-f]{7,40})-([0-9]{8}T[0-9]{6}Z)(?:\+kit|\+probe|\+fsmatrix)?")


class Failed(Exception):
    """No record was written; the message says why and holds no absolute path."""


def default_tools(root: Path) -> Path:
    """The first of :data:`TOOL_FOLDERS` (from ``root``) that holds both tools; ``Failed`` when neither does."""
    for relative in TOOL_FOLDERS:
        folder = (root / relative).resolve()
        if all((folder / name).is_file() for name in TOOL_NAMES):
            return folder
    raise Failed("makerom and bannertool were not found in the toolkit's tools folder; give --tools DIR")


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(["git", "-C", str(root), *args], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                              errors="replace", timeout=GIT_TIMEOUT_S, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failed(f"git could not be asked ({type(exc).__name__}): nothing written") from None


def _git_out(root: Path, *args: str) -> str:
    done = _git(root, *args)
    if done.returncode != 0:
        raise Failed(f"git could not be asked (git {args[0]} failed): nothing written")
    return done.stdout.strip()


def judge(root: Path, build_id: str) -> tuple[str, str | None]:
    """``(commit, why_dirty)`` for a build with ``build_id``: ``why_dirty`` is None for a clean one.

    ``commit`` is the one the id names, or HEAD when the id names none of this checkout. The first reason that holds wins.
    ``Failed`` when git cannot be asked."""
    head = _git_out(root, "rev-parse", "HEAD")
    match = _BUILD_ID.fullmatch(build_id)
    if match is None:
        return head, "the id does not name a commit"
    short, stamp = match.groups()
    found = _git(root, "rev-parse", "--verify", "--quiet", f"{short}^{{commit}}")
    if found.returncode != 0:
        return head, "this checkout has no commit of the id's hash"
    commit = found.stdout.strip()
    seconds = int(_git_out(root, "show", "-s", "--format=%ct", commit))
    if datetime.fromtimestamp(seconds, UTC).strftime("%Y%m%dT%H%M%SZ") != stamp:
        return head, "the time in the id is not its commit's time"
    if _git_out(root, "status", "--porcelain", "--untracked-files=all", "--", *SOURCE_FOLDERS):
        return commit, "uncommitted or untracked files in " + " or ".join(SOURCE_FOLDERS)
    differs = _git(root, "diff", "--quiet", commit, "HEAD", "--", *SOURCE_FOLDERS).returncode
    if differs == 1:
        return commit, "the sources changed since that build; build again"
    if differs != 0:
        raise Failed("git could not be asked (git diff failed): nothing written")
    return commit, None


def _last_line(done: subprocess.CompletedProcess[bytes], hidden: tuple[Path, ...]) -> str:
    """The last line a tool printed, with the folders in ``hidden`` taken out."""
    lines = (done.stderr or b"").strip().splitlines() or (done.stdout or b"").strip().splitlines()
    text = lines[-1].decode("utf-8", errors="replace") if lines else "it printed nothing"
    for folder in hidden:
        text = text.replace(f"{folder}{os.sep}", "")
    return text


def _run_tool(pack: Callable, argv: list[str], cwd: Path, hidden: tuple[Path, ...]) -> None:
    name = Path(argv[0]).name
    try:
        done = pack(argv, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, timeout=TOOL_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise Failed(f"{name} did not end within {TOOL_TIMEOUT_S} s") from None
    except OSError as exc:
        raise Failed(f"{name} could not be run ({exc.strerror or type(exc).__name__})") from None
    if done.returncode != 0:
        raise Failed(f"{name} failed with code {done.returncode}: {_last_line(done, hidden)}")


def _read(path: Path, limit: int) -> bytes:
    try:
        return read_regular(path, limit)
    except CiaError as exc:
        raise Failed(f"cannot read {APP_FOLDER}/{path.name} ({exc}): build it on the PC and pull the .elf and .smdh first") from None


def _read_elf(app: Path, target: str) -> tuple[bytes, str]:
    """The built ELF and its build id."""
    elf = _read(app / f"{target}.elf", MAX_ELF_BYTES)
    build_id = scan.elf_build_id(elf)
    if not build_id:
        raise Failed("the .elf carries no build id")
    return elf, build_id


def _record(commit: str, why_dirty: str | None, build_id: str, digest: str, target: str, elf: bytes) -> str:
    return json.dumps({"commit": commit, "dirty": why_dirty is not None, "build_id": build_id, "sha256": digest,
                       "elf": f"{APP_FOLDER}/{target}.elf", "elf_sha256": hashlib.sha256(elf).hexdigest()}) + "\n"


def _report(kind: str, build_id: str, digest: str, commit: str, why_dirty: str | None) -> list[str]:
    state = (f"clean: commit {commit[:12]}" if why_dirty is None
             else f"DIRTY: {why_dirty}; an install with nobody at the window will be refused (c10_untracked)")
    return [f"build id: {build_id}", f"{kind} SHA-256: {digest}", state]


def record_3dsx(root: Path) -> list[str]:
    """Write ``build-record.json`` for the built ``testapp/<TARGET>.3dsx`` under ``root``; return the lines to print.

    The old record is removed first. ``Failed`` when nothing was written, also when the .3dsx does not hold the ELF's id."""
    root = root.resolve()
    app = root / APP_FOLDER
    try:
        target = read_makefile(app / "Makefile", app).values["TARGET"]
    except InitRefused as exc:
        raise Failed(f"{APP_FOLDER}/Makefile cannot be read ({exc})") from None
    except KeyError:
        raise Failed(f"{APP_FOLDER}/Makefile does not set TARGET") from None
    record_path = root / scan.RECORD_NAME
    try:
        record_path.unlink(missing_ok=True)
        elf, build_id = _read_elf(app, target)
        data = _read(app / f"{target}.3dsx", MAX_3DSX_BYTES)
        if not data.startswith(b"3DSX") or build_id.encode() + b"\0" not in data:
            raise Failed("the .3dsx is not of the same build as the .elf: pull both again")
        commit, why_dirty = judge(root, build_id)
        digest = hashlib.sha256(data).hexdigest()
        draft = record_path.with_suffix(".tmp")
        draft.write_text(_record(commit, why_dirty, build_id, digest, target, elf), encoding="utf-8")
        os.replace(draft, record_path)
    except OSError as exc:
        raise Failed(f"a file cannot be written ({exc.strerror or type(exc).__name__})") from None
    return _report(".3dsx", build_id, digest, commit, why_dirty)


def pack_cia(root: Path, tools: Path | None, pack: Callable) -> list[str]:
    """Pack ``testapp/<TARGET>.cia`` under ``root``, write ``build-record.json`` there, and return the lines to print.

    The old record is removed first, so a pack that fails leaves none. ``Failed`` when nothing was written."""
    root = root.resolve()
    app = root / APP_FOLDER
    try:
        values = read_makefile(app / "Makefile", app).values
        target, rsf, image, audio = (values[name] for name in ("TARGET", "RSF", "BANNER_IMAGE", "BANNER_AUDIO"))
        defines = [f"-D{name}={values[name]}" for name in DEFINES]
    except InitRefused as exc:
        raise Failed(f"{APP_FOLDER}/Makefile cannot be read ({exc})") from None
    except KeyError as exc:
        raise Failed(f"{APP_FOLDER}/Makefile does not set {exc.args[0]}") from None
    elf_path, smdh_path = app / f"{target}.elf", app / f"{target}.smdh"
    elf, build_id = _read_elf(app, target)
    _read(smdh_path, MAX_SMDH_BYTES)
    if build_id.endswith("+probe"):
        rsf = PROBE_RSF
    commit, why_dirty = judge(root, build_id)
    tools = tools.resolve() if tools is not None else default_tools(root)
    record_path = root / scan.RECORD_NAME
    try:
        record_path.unlink(missing_ok=True)
        (app / "build").mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=app / "build") as temp_name:
            temp = Path(temp_name)
            banner, out = temp / "banner.bnr", temp / "out.cia"
            hidden = (temp, tools, app, root)
            _run_tool(pack, [str(tools / "bannertool"), "makebanner", "-i", image, "-a", audio, "-o", str(banner)], app, hidden)
            _run_tool(pack, [str(tools / "makerom"), "-f", "cia", "-o", str(out), "-target", "t", "-exefslogo", "-elf", elf_path.name,
                             "-rsf", rsf, "-icon", smdh_path.name, "-banner", str(banner), *defines], app, hidden)
            try:
                data = read_regular(out, MAX_CIA_BYTES)
                title_id = install_facts(data).title_id
            except CiaError as exc:
                raise Failed(f"the packed .cia cannot be read ({exc})") from None
            if title_id != int(TEST_APP_TITLE_ID, 16):
                raise Failed("the packed .cia is not the test app's title")
            if _read(elf_path, MAX_ELF_BYTES) != elf:
                raise Failed("the .elf changed while it was packed: run it again")
            digest = hashlib.sha256(data).hexdigest()
            os.replace(out, app / f"{target}.cia")
            draft = temp / scan.RECORD_NAME
            draft.write_text(_record(commit, why_dirty, build_id, digest, target, elf), encoding="utf-8")
            os.replace(draft, record_path)
    except OSError as exc:
        raise Failed(f"a file cannot be written ({exc.strerror or type(exc).__name__})") from None
    return _report(".cia", build_id, digest, commit, why_dirty)


def main(argv: list[str] | None = None, *, root: Path = ROOT, pack: Callable = subprocess.run) -> int:
    """Run the script; 0 when a record was written, 1 when refused or failed."""
    parser = argparse.ArgumentParser(description="Pack the test app's .cia and write its build record.")
    parser.add_argument("--tools", type=Path, metavar="DIR", help="the folder with makerom and bannertool")
    parser.add_argument("--3dsx", dest="homebrew", action="store_true", help="pack nothing: write the record of the built .3dsx")
    args = parser.parse_args(argv)
    try:
        lines = record_3dsx(Path(root)) if args.homebrew else pack_cia(Path(root), args.tools, pack)
    except Failed as exc:
        print(f"{'no record' if args.homebrew else 'not packed'}: {exc}", file=sys.stderr)
        return 1
    print("\n".join(lines))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
