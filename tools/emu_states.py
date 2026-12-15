#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Make, check and verify the saved emulator states of the test app (EMU-STATES Part C; docs/rosalina-mcp/EMU-STATES-PLAN.md section 3).

  emu_states.py list                       the map rows of every set
  emu_states.py check                      one status per states.toml entry for the current $MCP_EMU_BUILD (exit 0 when all are fresh)
  emu_states.py make NAME... | --stale | --all
                                           one PC job per state, one at a time; writes states/<set>/<name>-<app12>/ and the map
  emu_states.py verify NAME [--noise F]    loads the state in a PC job, runs 1 frame, shoots, compares with the saved shots

NAME is ``<set>/<name>`` or a bare name. Statuses: fresh, stale (app), stale (core), stale (recipe), missing, partial. ``stale (core)``
compares a row's ``fp`` with the one the PC reported on the last make (``states/pc-fp.txt``).

``make`` and ``verify`` hold the Mac's heavy lock without waiting (exit 75, "not run", nothing written, when it is held) and send their
job to the PC only: ``EMU_HOST=mac`` and an unset ``$MCP_EMU_BUILD`` are refused. There is no prune and no delete: states are kept
forever (Guy 2026-12-08); a remake swaps only its own folder, and the tool never removes anything under ``states/``. A make fills a scratch
folder first and touches ``states/`` only after the whole snapshot is checked. ``verify`` compares with the shot compare of
``run/diff.py`` at zero noise (``--noise`` overrides; the console's calibrated value is not read here).

Exit codes: 0 ok, 1 a state failed or is not fresh or differs, 2 refused (nothing sent), 75 not run (busy). Run with the project's venv."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import tempfile
import zlib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Any, TextIO

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from threeds_mcp.config import state_dir  # noqa: E402
from threeds_mcp.recipes import backend_emu_batch as batch  # noqa: E402
from threeds_mcp.recipes import emu_seed  # noqa: E402
from threeds_mcp.recipes import emu_states as es  # noqa: E402
from threeds_mcp.recipes.backend_emu import EmulatorUnavailable  # noqa: E402
from threeds_mcp.recipes.emu_bind import EmuBuild, read_build  # noqa: E402
from threeds_mcp.recipes.emu_tool import process_busy  # noqa: E402
from threeds_mcp.run.diff import BLOCK_LEVELS, NOISE_FACTOR, block_difference  # noqa: E402
from threeds_mcp.screens.image import ImageError, Pixels, decode_png  # noqa: E402
from threeds_mcp.screens.video import heavy_lock  # noqa: E402
from threeds_mcp.server.results import Refused  # noqa: E402

PROJECT = Path(__file__).resolve().parents[1]
VERIFY_NOISE = 0.0  # both first states verified at 0 px live (EMU-STATES-D), so verify now takes no noise by default (as-built review section 3)
EXIT_OK, EXIT_FAIL, EXIT_REFUSED, EXIT_BUSY = 0, 1, 2, 75
PC_FP_FILE = "pc-fp.txt"
MADE_FORMAT = "%Y-%m-%d %H:%M"
_FOLDER = re.compile(r"(?P<name>.+)-(?P<app>[0-9a-f]{12})")
_REQUIRED_FILES = ("state", "state.meta", "top.png", "bottom.png")


class ToolError(Exception):
    """A state that could not be made or verified, with the reason to print."""


@dataclass
class Env:
    """What a run needs from the outside, so a test can pass fakes: no emulator, no PC, no clock."""

    environ: Mapping[str, str]
    project: Path = PROJECT
    run_wrapper: batch.WrapperRun = batch.subprocess_wrapper
    busy: Callable[[], str | None] = process_busy
    now: Callable[[], datetime] = datetime.now
    out: TextIO = field(default_factory=lambda: sys.stdout)
    states_toml: Path | None = None
    wrapper: Path | None = None

    def say(self, text: str = "") -> None:
        print(text, file=self.out)


# ---------------------------------------------------------------- where things are
def _build(env: Env) -> EmuBuild:
    build = read_build(env.environ)
    if build is None or not build.sha:
        raise ToolError("no emulator build: set MCP_EMU_BUILD to a build file naming the test app's .3dsx")
    return build


def _host(env: Env) -> str:
    host = env.environ.get("EMU_HOST", "")
    if host.lower() == es.HOST_MAC:
        raise ToolError("EMU_HOST=mac: states are made and loaded on the PC only (they do not load on the Mac)")
    return host


def _wrapper(env: Env) -> Path:
    wrap = env.wrapper or batch.find_wrapper(env.environ)  # the same lookup the emulator tool uses
    if wrap is None or not Path(wrap).is_file():
        raise ToolError("the toolkit's lazpy-py wrapper was not found")
    return Path(wrap)


def _rows(env: Env) -> tuple[es.StateRow, ...]:
    try:
        return es.load_states(env.states_toml or es.default_states_path())
    except es.StatesError as err:
        raise ToolError(f"states.toml: {err}") from err


def _root_for_make(env: Env) -> Path:
    """The states folder, made when it does not exist yet (the main checkout's ``states/``, or ``$MCP_EMU_STATES``)."""
    named = env.environ.get(es.STATES_ENV)
    top = None if named else es.common_root(env.project)
    want = Path(named) if named else (top / "states" if top is not None else None)
    if want is None:
        raise ToolError("no states folder: this checkout has no .git to find the main checkout from; set MCP_EMU_STATES")
    private, here = state_dir().resolve(), want.resolve()
    if here == private or private in here.parents:
        raise ToolError("the states folder may not be the private state dir or under it")
    want.mkdir(parents=True, exist_ok=True)
    root = es.states_root(env.environ, env.project)
    if root is None:
        raise ToolError("the states folder was not found after it was made")
    return root


def _pick_rows(env: Env, rows: Sequence[es.StateRow], names: Sequence[str]) -> list[es.StateRow]:
    out: list[es.StateRow] = []
    for name in names:
        hit = [r for r in rows if name in (f"{r.set}/{r.name}", r.name)]
        if len(hit) != 1:
            raise ToolError(f"{'no state' if not hit else 'more than one state'} named {name!r} in states.toml")
        out.append(hit[0])
    return out


# ---------------------------------------------------------------- status
def _older_builds(root: Path, current12: str) -> list[tuple[Path, dict[str, Any]]]:
    out: list[tuple[Path, dict[str, Any]]] = []
    for set_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        for folder in sorted(p for p in set_dir.iterdir() if p.is_dir()):
            found = _FOLDER.fullmatch(folder.name)
            row = es.read_row(folder) if found else None
            if found and row is not None and found["app"] != current12:
                out.append((folder, row))
    return out


def _pc_fp(root: Path) -> str:
    try:
        return (root / PC_FP_FILE).read_text(encoding="utf-8").strip().partition("\n")[0]
    except OSError:
        return ""


def status_of(root: Path | None, row: es.StateRow, sha: str) -> tuple[str, str]:
    """``(status, detail)`` of one states.toml entry for the build ``sha``."""
    if root is None:
        return "missing", "no states folder yet"
    app12 = sha[:12]
    folder = root / row.set / f"{row.name}-{app12}"
    saved = es.read_row(folder) if folder.is_dir() else None
    if saved is None:
        leftovers = sorted(p.name for p in (root / row.set).glob(f"{row.name}-{app12}*") if p.is_dir()) if (root / row.set).is_dir() else []
        if leftovers:
            return "partial", ", ".join(leftovers)
        older = [f.name for f, _ in _older_builds(root, app12) if _FOLDER.fullmatch(f.name)["name"] == row.name and f.parent.name == row.set]  # type: ignore[index]
        return ("stale (app)", f"made for {', '.join(older)}") if older else ("missing", "")
    if saved["app_sha256"] != sha:
        return "stale (app)", "the first 12 hex match, the full sha does not"
    problem = es.parts_problem(folder, saved)
    if problem is None and saved["frame_at_save"] >= es.FRAME_BOUND:
        problem = f"frame at save {saved['frame_at_save']} is {es.FRAME_BOUND} or more"
    if problem is not None:
        return "partial", problem
    if saved["recipe_sha"] != es.recipe_sha(row) or saved["seed_flag"] != row.seed_flag:
        return "stale (recipe)", "states.toml changed since it was made"
    pc = _pc_fp(root)
    if pc and saved["fp"] != pc:
        return "stale (core)", "the PC's core differs from the one it was made on"
    return "fresh", f"made {saved['made']}"


def cmd_check(env: Env, _args: argparse.Namespace) -> int:
    build = _build(env)
    rows = _rows(env)
    root = es.states_root(env.environ, env.project)
    bad = 0
    for row in rows:
        status, detail = status_of(root, row, build.sha)
        bad += status != "fresh"
        env.say(f"{row.set}/{row.name}: {status}" + (f" ({detail})" if detail else ""))
    if root is not None:
        for folder, saved in _older_builds(root, build.sha[:12]):
            env.say(f"old build (kept): {folder.parent.name}/{folder.name} (made {saved['made']})")
        for folder in es.partial_folders(root):
            env.say(f"partial folder (never picked): {folder.parent.name}/{folder.name}")
    return EXIT_FAIL if bad else EXIT_OK


def cmd_list(env: Env, _args: argparse.Namespace) -> int:
    root = es.states_root(env.environ, env.project)
    shown = 0
    for set_dir in sorted(p for p in root.iterdir() if p.is_dir()) if root is not None else []:
        for r in es.read_map(set_dir / "MAP.md"):
            env.say(f"{set_dir.name}/{r.name} | {r.shows} | app {r.app12} | core {r.core} | frame {r.frame} | made {r.made}")
            shown += 1
    if not shown:
        env.say("no states")
    return EXIT_OK


# ---------------------------------------------------------------- the PC job
def _job_spec(env: Env, scratch: Path, *, frames: int, inputs: Sequence[Sequence[Any]], app: Path, extra_argv: Sequence[str],
              extra_cas: Mapping[str, str], pull: Sequence[str], shots: Sequence[int] = ()) -> tuple[dict[str, Any], int]:
    (scratch / "timeline.json").write_text(json.dumps({"v": batch.TIMELINE_VERSION, "frames": frames, "inputs": [list(r) for r in inputs],
                                                       "shots": list(shots)}), encoding="utf-8")
    deadline = int(batch.DEFAULT_WALL_S + batch.DEFAULT_BOOT_TIMEOUT_S + batch.JOB_GRACE_S)
    cas = {"emu_batch_boot.py": str(batch.BOOT_SCRIPT), "app.3dsx": str(app), "timeline.json": str(scratch / "timeline.json"), **extra_cas}
    argv = ["{I}/emu_batch_boot.py", "--app", "{I}/app.3dsx", "--workdir", "{I}/wd", "--options", "{I}/timeline.json", "--wall",
            repr(batch.DEFAULT_WALL_S), "--cap", str(frames), "--boot-timeout", repr(batch.DEFAULT_BOOT_TIMEOUT_S), *extra_argv]
    spec = {"id": scratch.name, "owner": batch.OWNER, "cas": cas, "argv": argv, "cwd": "{W}", "env": {}, "pull": list(pull), "copies": 1,
            "deadline": deadline, "into": str(scratch / "pc")}
    return spec, deadline


def _run_make_job(env: Env, build: EmuBuild, row: es.StateRow, scratch: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run the make job; ``(the script's result document, the wrapper's result)``. ``EmulatorUnavailable`` and ``ToolError`` for a bad one."""
    cas: dict[str, str] = {}
    if row.seed_flag:  # the seed flag goes into the SD before the boot: the app samples it once, at start
        seed = batch.clean_seed({emu_seed.SEED_FLAG_PATH: b"1\n"})
        batch.write_seed(scratch / "seed", seed)
        cas = {f"wd/sys/Azahar/sdmc/{name}": str(scratch / "seed" / name) for name in seed}
    spec, deadline = _job_spec(env, scratch, frames=row.frames, inputs=row.inputs, app=build.app, extra_argv=["--save-state", "out/state", "--shots-after-save"],
                               extra_cas=cas, pull=["out/**"])
    spec_path = scratch / "spec.json"
    spec_path.write_text(json.dumps(spec), encoding="utf-8")
    rc, out, _err = env.run_wrapper([str(_wrapper(env)), "--pyjob", str(spec_path)], dict(env.environ), deadline + batch.STAGE_SLACK_S)
    res = batch.wrapper_result(out, rc)
    try:
        text = (scratch / "pc" / "stdout.txt").read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise EmulatorUnavailable(f"the job's output did not come back: {type(exc).__name__}") from exc
    script_rc = res.get("rc")
    job = batch.parse_job(text, script_rc if isinstance(script_rc, int) and not isinstance(script_rc, bool) else -1, (), str(res.get("host") or ""))
    line = next((ln for ln in reversed(text.splitlines()) if ln.lstrip().startswith("{")), None)
    if line is None:
        raise ToolError("the job printed no result line")
    try:
        doc = json.loads(line)
    except ValueError as exc:
        raise ToolError("the job's last result line is not JSON") from exc
    if job.stopped_by != "frames" or job.frames != row.frames:
        raise ToolError(f"the job ran {job.frames} of {row.frames} frames (stopped by {job.stopped_by or 'nothing'}): not saved")
    return doc, res


def _plain(rel: object) -> str:
    path = PurePosixPath(str(rel))
    if not isinstance(rel, str) or not rel or "\\" in rel or path.is_absolute() or ".." in path.parts or "\0" in rel:
        raise ToolError(f"the job named a file {str(rel)[:40]!r} that is not a plain relative path")
    return rel


def _checked_snapshot(doc: Mapping[str, Any], out: Path) -> tuple[list[str], list[str]]:
    """The job's file and folder lists, checked against what came back (S10). ``(files, dirs)``; ``ToolError`` when they differ."""
    files = sorted(_plain(f) for f in doc.get("files") or [])
    dirs = sorted(_plain(d) for d in doc.get("dirs") or [])
    pulled = sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()) if out.is_dir() else []
    if pulled != files:
        diff = sorted(set(pulled) ^ set(files))
        raise ToolError(f"the pulled file list differs from the job's ({len(pulled)} pulled, {len(files)} listed; first difference {diff[0]})")
    missing = [f for f in _REQUIRED_FILES if f not in files]
    if missing:
        raise ToolError(f"the snapshot has no {missing[0]}")
    if "state.sd" not in dirs and not any(f.startswith("state.sd/") for f in files):
        raise ToolError("the snapshot has no state.sd folder")
    return files, dirs


def make_one(env: Env, build: EmuBuild, row: es.StateRow, root: Path) -> str:
    """Make one state: the job, every check, then the folder (``.tmp-<pid>`` first, ``row.json`` last, swapped in). Returns the line to print."""
    jobs = state_dir() / "emu-jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    scratch = Path(tempfile.mkdtemp(prefix="emu-states-", dir=jobs))
    try:
        doc, res = _run_make_job(env, build, row, scratch)
        saved = doc.get("saved")
        k = saved.get("k") if isinstance(saved, dict) else None
        if isinstance(k, bool) or not isinstance(k, int) or k < 0:
            raise ToolError("the job reported no save (saved.k)")
        if row.frames + k >= es.FRAME_BOUND:
            raise ToolError(f"drain ran {k} frames: state past the bound ({row.frames} + {k} = {row.frames + k}, the bound is {es.FRAME_BOUND}); nothing kept")
        out = scratch / "pc" / "out"
        files, dirs = _checked_snapshot(doc, out)
        for shot in ("top.png", "bottom.png"):
            try:
                shot_pixels((out / shot).read_bytes())
            except (ImageError, OSError) as exc:
                raise ToolError(f"{shot} is not a readable PNG ({type(exc).__name__})") from exc
        fp = str(res.get("fp") or "unknown")
        core = str(doc.get("core_version") or "unknown")
        made = env.now().strftime(MADE_FORMAT)
        tmp = es.begin_folder(root, row.set, row.name, build.sha[:12])
        try:
            for rel in files:
                (tmp / rel).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(out / rel, tmp / rel)
            for rel in dirs:
                (tmp / rel).mkdir(parents=True, exist_ok=True)
            folders = sorted(d[len("state.sd/"):] for d in dirs if d.startswith("state.sd/"))
            new = es.new_row(tmp, app_sha=build.sha, n=row.frames, k=k, core=core, fp=fp, seed_flag=row.seed_flag, recipe_sha=es.recipe_sha(row), made=made,
                             folders=folders)
            final = es.finish_folder(tmp, new)
        except Exception:  # a kill (KeyboardInterrupt, SIGKILL) leaves it for ``check`` to list as partial
            if tmp.exists():  # only the folder this make began (``.tmp-<pid>``); once swapped in it is gone, and the good state is never touched
                shutil.rmtree(tmp, ignore_errors=True)  # own-tmp: the folder this make began
            raise
        _write_map(root, row, build, new, final)
        _write_pc_fp(root, fp, str(res.get("core_sha") or ""))
        return f"made {row.set}/{row.name}-{build.sha[:12]}: N {row.frames} + k {k} = {row.frames + k}, state {new['parts']['state'][:12]}"
    finally:
        shutil.rmtree(scratch, ignore_errors=True)  # the job's own scratch folder, outside states/


def _write_pc_fp(root: Path, fp: str, core_sha: str = "") -> None:
    """``pc-fp.txt``: line 1 the wrapper's ``fp``, and ``core_sha=<sha>`` as line 2 when the wrapper reported it (review N-11)."""
    tmp = root / f"{PC_FP_FILE}.tmp"
    tmp.write_text(fp + "\n" + (f"core_sha={core_sha}\n" if core_sha else ""), encoding="utf-8")
    tmp.replace(root / PC_FP_FILE)


def _write_map(root: Path, row: es.StateRow, build: EmuBuild, new: Mapping[str, Any], final: Path) -> None:
    """Replace this state's map line (keyed by name and build), then rewrite the README's one line per set."""
    path = root / row.set / "MAP.md"
    app12 = build.sha[:12]
    line = es.MapRow(row.name, row.shows, "own-build", app12, "win", str(new["core"]), str(new["fp"])[:12], f"states.toml:{row.set}/{row.name}",
                     str(new["recipe_sha"])[:12], str(new["parts"]["state"])[:12], f"{new['n']} + {new['k']} = {new['frame_at_save']}", str(new["made"]))
    kept = [r for r in es.read_map(path) if (r.name, r.app12) != (row.name, app12)]
    es.write_map(path, sorted([*kept, line], key=lambda r: (r.name, r.app12)))
    sets = []
    for set_dir in sorted(p for p in root.iterdir() if p.is_dir()):
        mapped = es.read_map(set_dir / "MAP.md")
        if mapped:
            sets.append((set_dir.name, f"states/{set_dir.name}/MAP.md", len(mapped), max(r.made for r in mapped)))
    es.write_readme(root / "README.md", sets)


# ---------------------------------------------------------------- the commands that hold the lock
def _locked(env: Env, body: Callable[[], int]) -> int:
    try:
        with heavy_lock(state_dir(), "emu_states", also_busy=env.busy):
            return body()
    except Refused as exc:
        env.say(f"not run: {exc.text}")
        return EXIT_BUSY


def cmd_make(env: Env, args: argparse.Namespace) -> int:
    if bool(args.names) + bool(args.stale) + bool(args.all) != 1:
        raise ToolError("make takes NAME... or --stale or --all")
    rows = _rows(env)
    build = _build(env)
    _host(env)
    _wrapper(env)
    picked = list(rows) if (args.all or args.stale) else _pick_rows(env, rows, args.names)

    def body() -> int:
        root = _root_for_make(env)
        todo = [r for r in picked if not args.stale or status_of(root, r, build.sha)[0] != "fresh"]
        failed = 0
        for row in todo:
            try:
                env.say(make_one(env, build, row, root))
            except (ToolError, EmulatorUnavailable, es.StatesError, OSError) as exc:
                failed += 1
                env.say(f"failed {row.set}/{row.name}: {exc}")
        if not todo:
            env.say("nothing to make")
        return EXIT_FAIL if failed else EXIT_OK

    return _locked(env, body)


def shot_pixels(data: bytes) -> Pixels:
    """Pixels of a screen shot PNG. The PC emulator's shots are 8-bit RGB or RGBA with row filters 0-4 (``decode_png`` takes only
    its own RGB, filter 0). Bounded like ``decode_png``: the geometry is checked first and inflation stops one byte past it."""
    try:
        return decode_png(data)
    except ImageError:
        pass
    if data[:8] != b"\x89PNG\r\n\x1a\n":
        raise ImageError("not a PNG")
    pos, ihdr, idat = 8, None, []
    while pos + 8 <= len(data):
        length = int.from_bytes(data[pos : pos + 4], "big")
        tag, body = data[pos + 4 : pos + 8], data[pos + 8 : pos + 8 + length]
        if len(body) != length:
            raise ImageError("truncated PNG chunk")
        if tag == b"IHDR" and length == 13:
            ihdr = (int.from_bytes(body[:4], "big"), int.from_bytes(body[4:8], "big"), body[8], body[9], body[10], body[11], body[12])
        elif tag == b"IDAT":
            idat.append(body)
        pos += 12 + length
    if ihdr is None or ihdr[2] != 8 or ihdr[3] not in (2, 6) or ihdr[4:] != (0, 0, 0):
        raise ImageError("only 8-bit RGB or RGBA non-interlaced PNGs are supported")
    width, height, bpp = ihdr[0], ihdr[1], 3 if ihdr[3] == 2 else 4
    if not 1 <= width <= 400 or not 1 <= height <= 240:
        raise ImageError("PNG geometry is outside the 3DS screens")
    stride = width * bpp
    inflater = zlib.decompressobj()
    try:
        raw = inflater.decompress(b"".join(idat), height * (stride + 1) + 1)
    except zlib.error as exc:
        raise ImageError(f"bad PNG data: {exc}") from exc
    if len(raw) != height * (stride + 1) or not inflater.eof:
        raise ImageError("PNG data does not match its geometry")
    prev = bytearray(stride)
    out = bytearray()
    for y in range(height):
        kind, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1 : (y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            if kind == 1:
                line[i] = (line[i] + a) & 255
            elif kind == 2:
                line[i] = (line[i] + b) & 255
            elif kind == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif kind == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
            elif kind != 0:
                raise ImageError("unsupported PNG row filter")
        prev = line
        out += b"".join(line[x * bpp : x * bpp + 3] for x in range(width)) if bpp == 4 else line
    return Pixels(width, height, bytes(out))


def _pixels_apart(a: Pixels, b: Pixels) -> int:
    """How many pixels differ in grey by more than ``BLOCK_LEVELS`` (the picture-difference's own level)."""
    grey = lambda p, i: (299 * p.rgb[i] + 587 * p.rgb[i + 1] + 114 * p.rgb[i + 2]) // 1000  # noqa: E731
    return sum(1 for i in range(0, len(a.rgb), 3) if abs(grey(a, i) - grey(b, i)) > BLOCK_LEVELS)


def compare_shots(saved: bytes, now: bytes, noise: float) -> tuple[bool, int]:
    """``(same, differing pixels)`` of two PNGs with the shot compare of ``run/diff.py``: same while the share of changed 4x4 blocks stays
    within ``noise * NOISE_FACTOR``. A size change is a difference."""
    a, b = shot_pixels(saved), shot_pixels(now)
    if (a.width, a.height) != (b.width, b.height):
        return False, max(a.width * a.height, b.width * b.height)
    return block_difference(a, b) <= noise * NOISE_FACTOR, _pixels_apart(a, b)


def cmd_verify(env: Env, args: argparse.Namespace) -> int:
    rows = _rows(env)
    build = _build(env)
    host = _host(env)
    wrapper = _wrapper(env)
    (row,) = _pick_rows(env, rows, [args.name])
    noise = VERIFY_NOISE if args.noise is None else args.noise
    label = f"{row.set}/{row.name}"

    def body() -> int:
        root = es.states_root(env.environ, env.project)
        jobs = state_dir() / "emu-jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        scratch = Path(tempfile.mkdtemp(prefix="emu-verify-", dir=jobs))
        try:
            chosen = es.pick(f"{row.set}/{row.name}", None, build, row.seed_flag, host or None, root, dest=scratch / "st", rows=rows, verify=True)
            if not chosen.from_state or chosen.state is None:
                env.say(f"{label}: not verified ({chosen.why})")
                return EXIT_FAIL
            folder = root / row.set / f"{row.name}-{build.sha[:12]}"  # type: ignore[operator]  # pick found it, so root is set
            harness = batch.BatchHarness(build.app, scratch / "job", wrapper, False, {}, dict(env.environ), run_wrapper=env.run_wrapper, state=chosen.state)
            try:
                job = harness.run_job(batch.Timeline(1, (), (1,), ()))
                shots = job.shots[1]
            except (EmulatorUnavailable, KeyError) as exc:
                env.say(f"{label}: not verified (the load job failed: {exc})")
                return EXIT_FAIL
            moved: dict[str, int] = {}
            same = True
            for screen in ("top", "bottom"):
                ok, px = compare_shots((folder / f"{screen}.png").read_bytes(), shots[screen], noise)
                same &= ok
                moved[screen] = px
        except (ImageError, OSError) as exc:
            env.say(f"{label}: not verified ({type(exc).__name__}: {exc})")
            return EXIT_FAIL
        finally:
            shutil.rmtree(scratch, ignore_errors=True)  # the job's own scratch folder (and the state copy), outside states/
        if same:
            env.say(f"{label}: same")
            return EXIT_OK
        env.say(f"{label}: differs ({sum(moved.values())} px)")
        env.say(f"  top {moved['top']} px, bottom {moved['bottom']} px; a state that loads but shows the wrong screen is a bug in the map")
        return EXIT_FAIL

    return _locked(env, body)


# ---------------------------------------------------------------- main
def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="emu_states.py", description=__doc__.split("\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="the map rows")
    sub.add_parser("check", help="one status per states.toml entry")
    mk = sub.add_parser("make", help="make states on the PC, one job each")
    mk.add_argument("names", nargs="*")
    mk.add_argument("--stale", action="store_true", help="every entry that is not fresh")
    mk.add_argument("--all", action="store_true", help="every entry")
    vf = sub.add_parser("verify", help="load a state in a PC job and compare its shot")
    vf.add_argument("name")
    vf.add_argument("--noise", type=float, default=None)
    return ap


COMMANDS: dict[str, Callable[[Env, argparse.Namespace], int]] = {"list": cmd_list, "check": cmd_check, "make": cmd_make, "verify": cmd_verify}


def main(argv: Sequence[str], env: Env | None = None) -> int:
    import os  # noqa: PLC0415

    env = env or Env(environ=dict(os.environ))
    try:
        args = build_parser().parse_args(list(argv))
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else EXIT_REFUSED
    try:
        return COMMANDS[args.cmd](env, args)
    except ToolError as exc:
        env.say(f"refused: {exc}")
        return EXIT_REFUSED


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
