"""EMU-STATES Part C: ``tools/emu_states.py`` (list, check, make, verify) on a fake ``lazpy-py --pyjob`` wrapper. No emulator, no PC."""

from __future__ import annotations

import base64
import importlib.util
import io
import json
import re
import sys
from datetime import datetime
from pathlib import Path

import pytest

from tests.test_emu_batch import PC_HOST
from tests.test_emu_vs_hw import png
from threeds_mcp.recipes import emu_states as es
from threeds_mcp.recipes.emu_bind import app_sha
from threeds_mcp.screens.image import Pixels, encode_png
from threeds_mcp.screens.video import heavy_lock

TOOL = Path(__file__).resolve().parents[1] / "tools" / "emu_states.py"
TOML = """
[[state]]
name = "booted"
set = "testapp"
shows = "the app running"
seed_flag = false
frames = 450
inputs = []

[[state]]
name = "booted-seeded"
set = "testapp"
shows = "the same, flag present"
seed_flag = true
frames = 450
inputs = [[10, "b", ["A"]], [12, "b", []]]
"""


def load_tool():
    spec = importlib.util.spec_from_file_location("emu_states_tool", TOOL)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["emu_states_tool"] = module
    spec.loader.exec_module(module)
    return module


class FakeJobs:
    """A stand-in for ``lazpy-py --pyjob``: a make job (has ``--save-state``) writes the pulled ``out/`` folder and the script's result
    line; a verify job (has ``--state``) returns one shot pair. ``extra_file`` is listed by the job but never pulled (S10)."""

    def __init__(self, k: int = 5, shade: int = 10, core: str = "core-1.2", fp: str = "f" * 16, rc: int = 0, extra_file: str | None = None,
                 fallback: str | None = None, core_sha: str = "", no_line: bool = False) -> None:
        self.core_sha, self.no_line = core_sha, no_line
        self.k, self.shade, self.core, self.fp, self.rc, self.extra_file, self.fallback = k, shade, core, fp, rc, extra_file, fallback
        self.specs: list[dict] = []

    def __call__(self, argv, env, timeout):
        spec = json.loads(Path(argv[2]).read_text())
        self.specs.append(spec)
        assert argv[1] == "--pyjob" and spec["owner"] == "3dsmcp" and spec["cwd"] == "{W}"
        assert all(a.startswith("{I}") or not a.startswith("/") for a in spec["argv"])  # no local path reaches the PC
        if self.fallback is not None:
            return 75, json.dumps({"fallback": self.fallback}) + "\n", ""
        timeline = json.loads(Path(spec["cas"]["timeline.json"]).read_text())
        into = Path(spec["into"])
        into.mkdir(parents=True, exist_ok=True)
        if "--save-state" in spec["argv"]:
            out = into / "out"
            (out / "state.sd").mkdir(parents=True)
            (out / "state").write_bytes(b"S" * 64)
            (out / "state.meta").write_bytes(b"core_version=" + self.core.encode() + b"\n")
            (out / "state.sd" / "a.txt").write_bytes(b"sd")
            (out / "top.png").write_bytes(png(40))
            (out / "bottom.png").write_bytes(png(50))
            files = ["bottom.png", "state", "state.meta", "state.sd/a.txt", "top.png"]
            if self.extra_file:
                files.append(self.extra_file)
            doc = {"stopped_by": "frames", "frames": timeline["frames"], "error": None, "saved": {"k": self.k, "frame_total": timeline["frames"] + self.k},
                   "core_version": self.core, "files": sorted(files), "dirs": ["state.sd", "state.sd/empty"]}
        else:
            shots = {str(f): {s: base64.b64encode(png(self.shade)).decode() for s in ("top", "bottom")} for f in timeline["shots"]}
            doc = {"stopped_by": "frames", "frames": timeline["frames"], "error": None, "reads": None, "shots": shots}
        (into / "stdout.txt").write_text("noise\n" if self.no_line else "noise\n" + json.dumps(doc) + "\n")
        return self.rc, json.dumps({"stopped_by": "exit", "rc": 0, "host": PC_HOST, "fp": self.fp, **({"core_sha": self.core_sha} if self.core_sha else {})}) + "\n", ""


class Rig:
    """One tool run's world: a project folder, an app build, a states.toml, a states folder and a state dir (all under ``tmp_path``)."""

    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.tool = load_tool()
        self.tmp = tmp_path
        self.state_dir = tmp_path / "private-state"
        self.state_dir.mkdir()
        monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(self.state_dir))
        self.states = tmp_path / "states"
        self.states.mkdir()
        (tmp_path / "proj" / ".git").mkdir(parents=True)
        self.toml = tmp_path / "states.toml"
        self.toml.write_text(TOML)
        self.wrapper = tmp_path / "lazpy-py"
        self.wrapper.write_text("x")
        self.jobs = FakeJobs()
        self.busy: str | None = None
        self.clock = datetime(2026, 12, 9, 14, 30)
        self.environ = {"MCP_EMU_STATES": str(self.states), "EMU_HOST": "pc"}
        self.set_build(b"app-one")

    def set_build(self, content: bytes) -> str:
        app = self.tmp / "app.3dsx"
        app.write_bytes(content)
        build = self.tmp / "build.json"
        build.write_text(json.dumps({"app": str(app)}))
        self.environ["MCP_EMU_BUILD"] = str(build)
        return app_sha(app)

    def run(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        env = self.tool.Env(environ=dict(self.environ), project=self.tmp / "proj", run_wrapper=self.jobs, busy=lambda: self.busy,
                            now=lambda: self.clock, out=out, states_toml=self.toml, wrapper=self.wrapper)
        return self.tool.main(list(argv), env), out.getvalue()

    def folder(self, name: str = "booted", sha: str | None = None) -> Path:
        sha = sha or app_sha(self.tmp / "app.3dsx")
        return self.states / "testapp" / f"{name}-{sha[:12]}"


@pytest.fixture
def rig(tmp_path, monkeypatch):
    return Rig(tmp_path, monkeypatch)


def tree(folder: Path) -> dict[str, bytes]:
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


# ---- make: refusals and the lock
def test_make_refuses_the_mac_host_and_an_unset_build(rig):
    rig.environ["EMU_HOST"] = "mac"
    code, text = rig.run("make", "booted")
    assert code == 2 and "mac" in text.lower() and rig.jobs.specs == []
    rig.environ["EMU_HOST"] = "pc"
    del rig.environ["MCP_EMU_BUILD"]
    code, text = rig.run("make", "booted")
    assert code == 2 and "build" in text.lower() and rig.jobs.specs == []
    assert list(rig.states.iterdir()) == []


def test_make_exits_75_at_once_when_the_heavy_lock_is_held(rig):
    with heavy_lock(rig.state_dir, "someone-else"):
        code, text = rig.run("make", "booted")
    assert code == 75 and "not run" in text and rig.jobs.specs == [] and list(rig.states.iterdir()) == []


def test_make_exits_75_when_a_pytest_or_gate_is_running(rig):
    rig.busy = "pytest is running"
    code, text = rig.run("make", "--all")
    assert code == 75 and "pytest is running" in text and rig.jobs.specs == []


def test_verify_takes_the_same_lock(rig):
    assert rig.run("make", "booted")[0] == 0
    with heavy_lock(rig.state_dir, "someone-else"):
        code, text = rig.run("verify", "booted")
    assert code == 75 and "not run" in text


def test_a_states_folder_under_the_private_state_dir_is_refused(rig):
    rig.environ["MCP_EMU_STATES"] = str(rig.state_dir / "states")
    code, _ = rig.run("make", "booted")
    assert code == 2 and rig.jobs.specs == [] and not (rig.state_dir / "states").exists()


# ---- make: the job and the folder
def test_a_make_job_saves_to_out_with_shots_and_pulls_out(rig):
    code, text = rig.run("make", "booted-seeded")
    assert code == 0, text
    spec = rig.jobs.specs[0]
    argv = spec["argv"]
    assert argv[argv.index("--save-state") + 1] == "out/state" and "--shots-after-save" in argv and "--state" not in argv
    assert spec["pull"] == ["out/**"] and spec["copies"] == 1
    assert "wd/sys/Azahar/sdmc/3ds-mcp/testapp/kit-script.flag" in spec["cas"]
    assert argv[argv.index("--cap") + 1] == "450"


def test_a_state_without_the_seed_flag_puts_nothing_into_the_sd(rig):
    assert rig.run("make", "booted")[0] == 0
    assert not [n for n in rig.jobs.specs[0]["cas"] if n.startswith("wd/")]


def test_the_recipes_inputs_go_into_the_jobs_timeline(rig):
    assert rig.run("make", "booted-seeded")[0] == 0
    # the fake read the timeline from the spec's cas; the file is gone with the job folder, so check the call through a second fake
    seen = {}
    orig = rig.jobs

    def spy(argv, env, timeout):
        spec = json.loads(Path(argv[2]).read_text())
        seen.update(json.loads(Path(spec["cas"]["timeline.json"]).read_text()))
        return orig(argv, env, timeout)

    rig.jobs = spy  # type: ignore[assignment]
    assert rig.run("make", "booted-seeded")[0] == 0
    assert seen["frames"] == 450 and seen["inputs"] == [[10, "b", ["A"]], [12, "b", []]] and seen["shots"] == []


def test_a_make_writes_the_folder_with_row_json_last_and_the_empty_dirs(rig, monkeypatch):
    calls = []
    real = es.finish_folder

    def spy(tmp, row):
        calls.append((tmp.name, sorted(p.name for p in tmp.iterdir())))
        return real(tmp, row)

    monkeypatch.setattr(es, "finish_folder", spy)
    code, text = rig.run("make", "booted")
    assert code == 0, text
    name, present = calls[0]
    assert ".tmp-" in name and "row.json" not in present and {"state", "state.meta", "state.sd", "top.png", "bottom.png"} <= set(present)
    folder = rig.folder()
    row = es.read_row(folder)
    assert row is not None and es.parts_problem(folder, row) is None
    assert (folder / "state.sd" / "empty").is_dir() and row["folders"] == ["empty"]
    assert (row["n"], row["k"], row["frame_at_save"], row["core"], row["fp"]) == (450, 5, 455, "core-1.2", "f" * 16)
    assert row["made"] == "2026-12-09 14:30" and row["app_sha256"] == app_sha(rig.tmp / "app.3dsx")
    assert "booted" in text and "455" in text


def test_a_kill_before_the_swap_leaves_the_old_folder_whole(rig, monkeypatch):
    assert rig.run("make", "booted")[0] == 0
    before = tree(rig.folder())

    def kill(tmp, row):
        raise KeyboardInterrupt

    monkeypatch.setattr(es, "finish_folder", kill)
    rig.jobs.k = 9
    with pytest.raises(KeyboardInterrupt):
        rig.run("make", "booted")
    assert tree(rig.folder()) == before
    row = es.read_row(rig.folder())
    assert row is not None and es.parts_problem(rig.folder(), row) is None
    code, text = rig.run("check")  # the half-built folder is listed, and is never picked
    assert "partial" in text and ".tmp-" in text


def test_a_failed_make_removes_only_its_own_tmp_folder(rig, monkeypatch):  # EMU-STATES review N-4
    assert rig.run("make", "booted")[0] == 0
    before = tree(rig.folder())
    stranger = rig.states / "testapp" / f"booted-{app_sha(rig.tmp / 'app.3dsx')[:12]}.tmp-1"  # another process's half-built folder
    stranger.mkdir()

    def boom(tmp, row):
        raise OSError("disk full")

    monkeypatch.setattr(es, "finish_folder", boom)
    code, text = rig.run("make", "booted")
    assert code == 1 and "disk full" in text
    assert sorted(p.name for p in (rig.states / "testapp").glob("*tmp*")) == [stranger.name]  # its own .tmp-<pid> is gone, the other stays
    assert tree(rig.folder()) == before


def test_a_job_with_no_result_line_is_a_failed_make_not_a_crash(rig):  # EMU-STATES review N-10
    rig.jobs.no_line = True
    code, text = rig.run("make", "booted")
    assert code == 1 and "no result" in text and list(rig.states.iterdir()) == []


def test_make_stores_the_core_sha_beside_the_fp_when_the_wrapper_reports_it(rig):  # EMU-STATES review N-11
    rig.jobs.core_sha = "c" * 40
    assert rig.run("make", "booted")[0] == 0
    assert (rig.states / "pc-fp.txt").read_text() == "f" * 16 + "\n" + "core_sha=" + "c" * 40 + "\n"
    assert re.search(r"testapp/booted\b.*fresh", rig.run("check")[1])  # the second line does not disturb the fp compare
    rig.jobs.core_sha = ""
    assert rig.run("make", "booted")[0] == 0
    assert (rig.states / "pc-fp.txt").read_text() == "f" * 16 + "\n"


def test_a_remake_replaces_only_its_own_folder(rig):
    first = rig.set_build(b"app-one")
    assert rig.run("make", "booted")[0] == 0 and rig.run("make", "booted-seeded")[0] == 0
    other = rig.set_build(b"app-two")
    assert rig.run("make", "booted")[0] == 0
    kept = {n: tree(rig.folder(n, first)) for n in ("booted", "booted-seeded")}
    rig.set_build(b"app-one")
    rig.clock = datetime(2026, 12, 10, 8, 0)
    rig.jobs.k = 7
    assert rig.run("make", "booted")[0] == 0
    assert tree(rig.folder("booted-seeded", first)) == kept["booted-seeded"]
    assert es.read_row(rig.folder("booted", first))["k"] == 7 and es.read_row(rig.folder("booted", other))["k"] == 5
    assert sorted(p.name for p in (rig.states / "testapp").iterdir()) == sorted(
        [f"booted-{first[:12]}", f"booted-seeded-{first[:12]}", f"booted-{other[:12]}", "MAP.md"])


def test_a_drain_that_puts_the_save_at_560_keeps_nothing(rig):
    rig.jobs.k = 110
    code, text = rig.run("make", "booted")
    assert code == 1 and "drain ran 110 frames: state past the bound" in text
    assert list(rig.states.iterdir()) == []
    rig.jobs.k = 109
    assert rig.run("make", "booted")[0] == 0


def test_a_pulled_file_list_that_differs_from_the_jobs_is_refused(rig):
    rig.jobs.extra_file = "state.sd/lost.txt"
    code, text = rig.run("make", "booted")
    assert code == 1 and "differs" in text and "lost.txt" in text
    assert list(rig.states.iterdir()) == []


def test_a_wrapper_that_cannot_take_the_job_is_a_failed_make_and_writes_nothing(rig):
    rig.jobs.fallback = "pc paused"
    code, text = rig.run("make", "booted")
    assert code == 1 and "pc paused" in text and list(rig.states.iterdir()) == []


def test_a_failed_make_never_touches_a_good_state(rig):
    assert rig.run("make", "booted")[0] == 0
    before = tree(rig.folder())
    rig.jobs.k = 400
    assert rig.run("make", "booted")[0] == 1
    assert tree(rig.folder()) == before


def test_make_names_and_selectors(rig):
    assert rig.run("make", "nope")[0] == 2 and rig.run("make")[0] == 2 and rig.jobs.specs == []
    assert rig.run("make", "testapp/booted")[0] == 0 and len(rig.jobs.specs) == 1
    code, text = rig.run("make", "--stale")  # booted is fresh; only booted-seeded is made
    assert code == 0 and len(rig.jobs.specs) == 2 and rig.folder("booted-seeded").is_dir()
    assert rig.run("make", "--stale")[0] == 0 and len(rig.jobs.specs) == 2  # nothing stale: no job
    assert rig.run("make", "--all")[0] == 0 and len(rig.jobs.specs) == 4


# ---- the map
def test_make_writes_the_map_and_the_readme(rig):
    assert rig.run("make", "--all")[0] == 0
    rows = es.read_map(rig.states / "testapp" / "MAP.md")
    assert [r.name for r in rows] == ["booted", "booted-seeded"]
    first = rows[0]
    assert (first.kind, first.platform, first.core, first.fp12, first.frame, first.made) == ("own-build", "win", "core-1.2", "f" * 12, "450 + 5 = 455", "2026-12-09 14:30")
    assert first.app12 == app_sha(rig.tmp / "app.3dsx")[:12] and first.shows == "the app running" and len(first.state12) == 12 and len(first.recipe12) == 12
    readme = (rig.states / "README.md").read_text()
    assert "**testapp**" in readme and "2 states" in readme and "2026-12-09 14:30" in readme
    code, text = rig.run("list")
    assert code == 0 and "booted-seeded" in text and "the app running" in text


def test_a_remake_keeps_one_map_row_per_name_and_build(rig):
    assert rig.run("make", "booted")[0] == 0
    rig.clock = datetime(2026, 12, 10, 8, 0)
    assert rig.run("make", "booted")[0] == 0
    rows = es.read_map(rig.states / "testapp" / "MAP.md")
    assert len(rows) == 1 and rows[0].made == "2026-12-10 08:00"
    rig.set_build(b"app-two")
    assert rig.run("make", "booted")[0] == 0
    assert len(es.read_map(rig.states / "testapp" / "MAP.md")) == 2


def test_list_with_no_states_says_so(rig):
    code, text = rig.run("list")
    assert code == 0 and "no states" in text


# ---- check
def test_check_exit_codes_and_statuses(rig):
    code, text = rig.run("check")
    assert code == 1 and text.count("missing") == 2
    assert rig.run("make", "booted")[0] == 0
    code, text = rig.run("check")
    assert code == 1 and re.search(r"testapp/booted\b.*fresh", text) and re.search(r"testapp/booted-seeded.*missing", text)
    assert rig.run("make", "booted-seeded")[0] == 0
    code, text = rig.run("check")
    assert code == 0 and text.count("fresh") == 2


def test_check_lists_older_builds_as_kept_and_marks_a_new_build_stale(rig):
    assert rig.run("make", "--all")[0] == 0
    rig.set_build(b"app-two")
    code, text = rig.run("check")
    assert code == 1 and text.count("stale (app)") == 2 and text.count("old build (kept)") == 2


def test_check_lists_partial_folders_and_a_damaged_state(rig):
    assert rig.run("make", "--all")[0] == 0
    (rig.states / "testapp" / "booted-aaaaaaaaaaaa.tmp-99").mkdir()
    (rig.states / "testapp" / "other-bbbbbbbbbbbb").mkdir()  # no row.json
    (rig.folder("booted") / "state").write_bytes(b"changed")
    code, text = rig.run("check")
    assert code == 1
    assert re.search(r"testapp/booted\b.*partial", text) and "booted-aaaaaaaaaaaa.tmp-99" in text and "other-bbbbbbbbbbbb" in text
    assert re.search(r"testapp/booted-seeded.*fresh", text)


def test_check_marks_a_core_change_stale(rig):
    assert rig.run("make", "--all")[0] == 0
    assert rig.run("check")[0] == 0
    rig.jobs.fp = "9" * 16
    assert rig.run("make", "booted")[0] == 0  # the PC now reports another core; booted-seeded was made on the old one
    code, text = rig.run("check")
    assert code == 1 and re.search(r"testapp/booted-seeded.*stale \(core\)", text) and re.search(r"testapp/booted\b.*fresh", text)


def test_check_marks_a_changed_recipe_stale(rig):
    assert rig.run("make", "--all")[0] == 0
    rig.toml.write_text(TOML.replace('shows = "the app running"', 'shows = "the app running, edited"'))
    code, text = rig.run("check")
    assert code == 1 and re.search(r"testapp/booted\b.*stale \(recipe\)", text)


# ---- verify
def test_verify_says_same_for_an_unchanged_state(rig):
    assert rig.run("make", "booted")[0] == 0
    rig.jobs.shade = 40  # the verify job's shots equal the saved top shot; bottom was saved as 50 -> make them equal for this test
    saved = rig.folder()
    (saved / "bottom.png").write_bytes(png(40))
    (saved / "top.png").write_bytes(png(40))
    _rewrite_row(saved)
    code, text = rig.run("verify", "booted")
    assert code == 0 and "same" in text and "differs" not in text
    spec = rig.jobs.specs[-1]
    argv = spec["argv"]
    assert argv[argv.index("--state") + 1] == "{I}/st/state" and argv.count("--mkdir") == 1 and "--save-state" not in argv
    assert argv[argv.index("--cap") + 1] == "1" and {"st/state", "st/state.meta"} <= set(spec["cas"])


def _rewrite_row(folder: Path) -> None:
    row = es.read_row(folder)
    row["parts"] = {rel: es._sha_file(p) for rel, p in es._files_of(folder).items()}
    (folder / "row.json").write_text(json.dumps(row))


def test_verify_reports_differs_for_a_changed_shot(rig):
    assert rig.run("make", "booted")[0] == 0
    saved = rig.folder()
    (saved / "top.png").write_bytes(png(40))
    (saved / "bottom.png").write_bytes(png(40))
    _rewrite_row(saved)
    rig.jobs.shade = 200
    code, text = rig.run("verify", "booted")
    assert code == 1 and re.search(r"differs \(\d+ px\)", text) and "same" not in text
    n = int(re.search(r"differs \((\d+) px\)", text).group(1))
    assert n > 0


def test_verify_of_a_missing_state_is_a_failure_with_the_reason(rig):
    code, text = rig.run("verify", "booted")
    assert code == 1 and "no state of testapp/booted" in text and rig.jobs.specs == []


def test_verify_of_a_refused_job_reports_it_and_never_remakes(rig):
    assert rig.run("make", "booted")[0] == 0
    before = tree(rig.folder())
    rig.jobs.rc = 4
    code, text = rig.run("verify", "booted")
    assert code == 1 and "booted" in text and tree(rig.folder()) == before


def test_verify_does_not_make_or_change_any_state(rig):
    assert rig.run("make", "booted")[0] == 0
    before = tree(rig.folder())
    rig.run("verify", "booted")
    assert tree(rig.folder()) == before


# ---- no prune, no delete
def test_there_is_no_prune_subcommand(rig):
    assert rig.run("prune")[0] == 2
    assert rig.run("delete", "booted")[0] == 2
    assert not hasattr(rig.tool, "prune")


def test_the_tool_never_removes_anything_under_states(rig):
    text = TOOL.read_text()
    code = [ln for ln in text.splitlines() if not ln.lstrip().startswith("#")]
    for word in ("unlink", "rmtree", ".rmdir(", "os.remove"):
        hits = [ln for ln in code if word in ln]
        assert all("scratch" in ln or "job" in ln or "own-tmp" in ln for ln in hits), hits


def test_the_tool_runs_no_subprocess_of_its_own():
    assert "subprocess" not in TOOL.read_text().replace("subprocess_wrapper", "")


def test_the_tool_exists_and_is_a_script():
    assert TOOL.read_text().startswith("#!/usr/bin/env python3")


def _rgba_png(width: int, height: int, rows: list[bytes], filters: list[int]) -> bytes:
    import struct
    import zlib

    def chunk(tag: bytes, body: bytes) -> bytes:
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", zlib.crc32(tag + body))

    raw = b"".join(bytes([f]) + r for f, r in zip(filters, rows, strict=True))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)) + chunk(b"IDAT", zlib.compress(raw)) + chunk(b"IEND", b"")


def test_shot_pixels_reads_the_emulators_filtered_rgba_png():  # EMU-STATES-D live: the PC's shots are RGBA with row filters
    tool = load_tool()
    # 2x2: row 0 filter 0 (raw), row 1 filter 2 (up): adds the row above byte-wise
    row0 = bytes([10, 20, 30, 255, 40, 50, 60, 255])
    delta = bytes([1, 1, 1, 0, 2, 2, 2, 0])
    pix = tool.shot_pixels(_rgba_png(2, 2, [row0, delta], [0, 2]))
    assert (pix.width, pix.height) == (2, 2)
    assert pix.rgb == bytes([10, 20, 30, 40, 50, 60, 11, 21, 31, 42, 52, 62])
    with pytest.raises(Exception):  # noqa: B017, PT011  # a truncated stream is still refused
        tool.shot_pixels(_rgba_png(2, 2, [row0, delta], [0, 2])[:-30])


def test_verify_takes_no_noise_by_default_and_sees_one_changed_block():  # both live states verified at 0 px, so the ruling tightens verify to 0
    tool = load_tool()
    assert tool.VERIFY_NOISE == 0.0
    one_px = encode_png(Pixels(8, 8, bytes([10, 10, 10]) * 63 + bytes([250, 250, 250])))
    same, px = tool.compare_shots(png(10), one_px, tool.VERIFY_NOISE)
    assert (same, px) == (False, 1)
    assert tool.compare_shots(png(10), png(10), tool.VERIFY_NOISE) == (True, 0)
