"""EMU-STATES Part A: the state store's recipe file, folder layout, map and ``pick``. Fakes only: no emulator, no PC."""

from __future__ import annotations

import hashlib
import json
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

from threeds_mcp.recipes import emu_states as es

ROOT = Path(__file__).resolve().parents[1]
SHA = "ab" * 32
OTHER = SHA[:12] + "cd" * 26  # same first 12 hex, different build

GOOD = """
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
inputs = [[10, "b", ["A"]], [12, "b", []], [20, "t", 100, 50], [22, "u"]]
"""


@dataclass
class Build:
    sha: str = SHA


def rows_of(text: str = GOOD) -> tuple[es.StateRow, ...]:
    return es.parse_states(text)


def recipe_of(set_: str, name: str, text: str = GOOD) -> str:
    """The recipe sha of a row of ``text`` (what ``make`` stores)."""
    return es.recipe_sha(next(r for r in rows_of(text) if (r.set, r.name) == (set_, name)))


def make_folder(root: Path, name: str = "booted", sha: str = SHA, *, seed_flag: bool = False, at_save: int = 460,
                set_: str = "testapp", rows_text: str = GOOD) -> Path:
    """A finished state folder as ``make`` leaves it: parts first, ``row.json`` last."""
    tmp = es.begin_folder(root, set_, name, sha[:12])
    (tmp / "state").write_bytes(b"S" * 40)
    (tmp / "state.meta").write_bytes(b"M" * 10)
    (tmp / "state.sd").mkdir()
    (tmp / "state.sd" / "a.txt").write_bytes(b"sd")
    (tmp / "top.png").write_bytes(b"png")
    row = es.new_row(tmp, app_sha=sha, n=450, k=at_save - 450, core="1.0", fp="f" * 12, seed_flag=seed_flag,
                     recipe_sha=recipe_of(set_, name, rows_text), made="2026-12-09 10:00", folders=["3ds-mcp", "3ds-mcp/testapp"])
    return es.finish_folder(tmp, row)


def pick(root, recipe_start="testapp/booted", arg=None, *, build=None, needs=False, host="pc", dest=None, rows=None):
    return es.pick(recipe_start, arg, build or Build(), needs, host, root, dest=dest, rows=rows or rows_of())


# ---- states.toml
def test_states_toml_parses():
    rows = rows_of()
    assert [(r.set, r.name, r.frames, r.seed_flag) for r in rows] == [("testapp", "booted", 450, False), ("testapp", "booted-seeded", 450, True)]
    assert rows[1].inputs[0] == (10, "b", ("A",)) and rows[1].inputs[2] == (20, "t", 100, 50) and rows[1].inputs[3] == (22, "u")


@pytest.mark.parametrize("edit,word", [
    (("frames = 450", "frames = 560"), "560"),
    (("frames = 450", "frames = 450\nbogus = 1"), "bogus"),
    (("name = \"booted-seeded\"", "name = \"booted\""), "duplicate"),
    (("[10, \"b\", [\"A\"]]", "[10, \"b\", [\"ZL\", \"ZR\"]]"), "chord"),
    (("[10, \"b\", [\"A\"]]", "[10, \"b\", [\"START\", \"SELECT\"]]"), "exit"),
    (("[10, \"b\", [\"A\"]]", "[10, \"b\", [\"Q\"]]"), "button"),
])
def test_states_toml_refuses(edit, word):
    with pytest.raises(es.StatesError, match=word):
        es.parse_states(GOOD.replace(*edit))


def test_a_chord_split_over_two_rows_is_still_refused():  # ZL held by one row, ZR by the next: no release between
    bad = GOOD.replace('[10, "b", ["A"]], [12, "b", []]', '[10, "b", ["ZL"]], [11, "b", ["ZL", "ZR"]]')
    with pytest.raises(es.StatesError, match="chord"):
        es.parse_states(bad)


def test_the_shipped_states_toml_loads():
    rows = es.load_states(ROOT / "recipes" / "testapp" / "states.toml")
    assert {(r.set, r.name) for r in rows} == {("testapp", "booted"), ("testapp", "booted-seeded")}
    assert {r.name: r.seed_flag for r in rows} == {"booted": False, "booted-seeded": True}


# ---- pick: every walk rule
def test_no_name_walks(tmp_path):
    p = pick(tmp_path, recipe_start=None)
    assert not p.from_state and p.why == "no start state named"


def test_walk_asked_for(tmp_path):
    make_folder(tmp_path)
    p = pick(tmp_path, arg="walk")
    assert not p.from_state and p.why == "walk asked for"


def test_a_state_made_from_an_older_recipe_row_walks(tmp_path):  # EMU-STATES review S-1
    make_folder(tmp_path)
    edited = GOOD.replace("frames = 450\ninputs = []", "frames = 451\ninputs = []")
    p = pick(tmp_path, rows=rows_of(edited))
    assert not p.from_state and "stale recipe" in p.why and p.row is not None
    assert pick(tmp_path).from_state  # the row it was made from still loads


def test_a_name_not_in_states_toml_is_an_error_not_a_walk(tmp_path):  # EMU-STATES review S-2
    with pytest.raises(es.StatesError, match="testapp/typo"):
        pick(tmp_path, recipe_start="testapp/typo")


def test_an_unreadable_states_toml_is_an_error_not_a_walk(tmp_path, monkeypatch):  # EMU-STATES review S-2
    bad = tmp_path / "bad.toml"
    bad.write_text("[[state\n", encoding="utf-8")
    monkeypatch.setattr(es, "default_states_path", lambda: bad)
    with pytest.raises(es.StatesError, match="testapp/booted"):
        es.pick("testapp/booted", None, Build(), False, "pc", tmp_path)


def test_every_tracked_recipe_emu_start_is_in_the_shipped_states_toml():  # EMU-STATES review S-2 guard
    import tomllib  # noqa: PLC0415
    shipped = {f"{r.set}/{r.name}" for r in es.load_states(ROOT / "recipes" / "testapp" / "states.toml")}
    named = {}
    for path in sorted((ROOT / "recipes").rglob("*.toml")):
        doc = tomllib.loads(path.read_text(encoding="utf-8"))
        if isinstance(doc.get("emu_start"), str):
            named[path.name] = doc["emu_start"]
    assert named, "no recipe names a start state: the guard looks at nothing"
    assert all(v in shipped for v in named.values()), named


def test_a_bogus_arg_is_an_error(tmp_path):
    with pytest.raises(es.StatesError, match="emu_start"):
        pick(tmp_path, arg="bogus")


def test_mac_walks_even_with_a_fresh_state(tmp_path):
    make_folder(tmp_path)
    p = pick(tmp_path, host="mac")
    assert not p.from_state and "do not load on the Mac" in p.why


@pytest.mark.parametrize("flag,needs", [(False, True), (True, False)])
def test_seed_flag_mismatch_walks_both_ways(tmp_path, flag, needs):
    make_folder(tmp_path, "booted" if not flag else "booted-seeded", seed_flag=flag)
    p = pick(tmp_path, "testapp/booted" if not flag else "testapp/booted-seeded", needs=needs)
    assert not p.from_state and "seed_flag" in p.why


def test_a_script_recipe_always_walks_even_with_a_good_seeded_state(tmp_path):  # Part D ring check 2026-12-10
    make_folder(tmp_path, "booted-seeded", seed_flag=True)
    p = pick(tmp_path, "testapp/booted-seeded", needs=True, dest=tmp_path / "job")
    assert not p.from_state and "script recipe walks" in p.why and "opens no new file" in p.why


def test_verify_still_loads_a_seeded_state(tmp_path):  # tools/emu_states.py verify loads the state itself, not a recipe start
    make_folder(tmp_path, "booted-seeded", seed_flag=True)
    assert es.pick("testapp/booted-seeded", None, Build(), True, "pc", tmp_path, dest=tmp_path / "job", rows=rows_of(), verify=True).from_state


def test_a_different_build_with_the_same_first_12_walks(tmp_path):
    make_folder(tmp_path)
    p = pick(tmp_path, build=Build(OTHER))
    assert not p.from_state and "run tools/emu_states.py make --stale" in p.why and SHA[:12] in p.why


@pytest.mark.parametrize("gone", ["state.meta", "row.json"])
def test_a_missing_part_walks(tmp_path, gone):
    folder = make_folder(tmp_path)
    (folder / gone).unlink()
    assert not pick(tmp_path).from_state


def test_a_missing_sd_folder_walks(tmp_path):  # F4: libazahar refuses a load without state.sd/
    import shutil
    folder = make_folder(tmp_path)
    shutil.rmtree(folder / "state.sd")
    assert not pick(tmp_path).from_state


def test_a_changed_part_walks(tmp_path):
    folder = make_folder(tmp_path)
    (folder / "state").write_bytes(b"T" * 40)
    p = pick(tmp_path)
    assert not p.from_state and "state" in p.why


def test_a_changed_sd_file_walks(tmp_path):
    folder = make_folder(tmp_path)
    (folder / "state.sd" / "a.txt").write_bytes(b"xx")
    assert not pick(tmp_path).from_state


def test_frame_at_save_560_walks_and_559_picks(tmp_path):
    make_folder(tmp_path, at_save=560)
    assert not pick(tmp_path).from_state
    make_folder(tmp_path, at_save=559)
    assert pick(tmp_path).from_state


def test_no_states_folder_walks():
    p = pick(None)
    assert not p.from_state and "no states folder" in p.why


def test_an_unknown_state_name_is_refused(tmp_path):  # EMU-STATES review S-2 (was: a silent walk)
    with pytest.raises(es.StatesError, match="nope"):
        pick(tmp_path, "testapp/nope")


def test_a_malformed_name_is_an_error(tmp_path):
    with pytest.raises(es.StatesError):
        pick(tmp_path, "booted")


# ---- pick: the state
def test_a_fresh_row_picks_the_state_and_copies_the_parts(tmp_path):
    root, dest = tmp_path / "states", tmp_path / "job"
    folder = make_folder(root)
    p = pick(root, dest=dest)
    assert p.from_state and p.why == "" and p.state is not None
    s = p.state
    assert (s.set, s.name, s.app_sha12, s.frame_at_save, s.seed_flag) == ("testapp", "booted", SHA[:12], 460, False)
    assert s.folders == ("3ds-mcp", "3ds-mcp/testapp") and s.made == "2026-12-09 10:00"
    assert (dest / "state").read_bytes() == b"S" * 40 and (dest / "state.meta").read_bytes() == b"M" * 10
    assert (dest / "state.sd" / "a.txt").read_bytes() == b"sd"
    assert not (dest / "row.json").exists() and not (dest / "top.png").exists()  # only the load's three parts go up
    (folder / "state").write_bytes(b"remade")  # a later remake cannot change what was copied
    assert (dest / "state").read_bytes() == b"S" * 40
    assert s.state_sha12 == hashlib.sha256(b"S" * 40).hexdigest()[:12]


def test_pick_without_dest_still_picks(tmp_path):
    make_folder(tmp_path)
    assert pick(tmp_path).from_state


def test_too_many_files_or_bytes_walks(tmp_path):
    folder = make_folder(tmp_path)
    big_row = es.StateRow("big", "testapp", "x", False, 450, ())
    big = es.begin_folder(tmp_path, "testapp", "big", SHA[:12])
    (big / "state").write_bytes(b"S")
    (big / "state.meta").write_bytes(b"M")
    (big / "state.sd").mkdir()
    for i in range(es.MAX_FILES):
        (big / "state.sd" / f"f{i}").write_bytes(b"x")
    es.finish_folder(big, es.new_row(big, app_sha=SHA, n=450, k=10, core="1", fp="f", seed_flag=False, recipe_sha=es.recipe_sha(big_row), made="t", folders=[]))
    p = pick(tmp_path, "testapp/big", dest=tmp_path / "job1", rows=(*rows_of(), big_row))
    assert not p.from_state and "64" in p.why
    huge_row = es.StateRow("huge", "testapp", "x", False, 450, ())
    huge = es.begin_folder(tmp_path, "testapp", "huge", SHA[:12])
    (huge / "state").write_bytes(b"S" * (es.MAX_BYTES + 1))
    (huge / "state.meta").write_bytes(b"M")
    (huge / "state.sd").mkdir()
    es.finish_folder(huge, es.new_row(huge, app_sha=SHA, n=450, k=10, core="1", fp="f", seed_flag=False, recipe_sha=es.recipe_sha(huge_row), made="t", folders=[]))
    extra = rows_of() + (huge_row,)
    p = pick(tmp_path, "testapp/huge", dest=tmp_path / "job2", rows=extra)
    assert not p.from_state and "MB" in p.why
    assert folder.exists()


def test_tmp_and_old_folders_are_never_picked(tmp_path):
    folder = make_folder(tmp_path)
    for tag in (".tmp-1", ".old-1"):
        folder.rename(folder.with_name(folder.name + tag))
        p = pick(tmp_path)
        assert not p.from_state
        folder = folder.with_name(folder.name + tag)
        folder.rename(folder.with_name(folder.name[: -len(tag)]))
        folder = folder.with_name(folder.name[: -len(tag)])
    assert pick(tmp_path).from_state


def test_a_tmp_folder_with_a_row_json_is_listed_partial_not_picked(tmp_path):
    folder = make_folder(tmp_path)
    folder.rename(folder.with_name(folder.name + ".tmp-9"))
    assert [p.name for p in es.partial_folders(tmp_path)] == [folder.name + ".tmp-9"]


def test_a_folder_without_row_json_is_partial(tmp_path):
    folder = make_folder(tmp_path)
    (folder / "row.json").unlink()
    assert es.partial_folders(tmp_path) == [folder]


# ---- layout and swap
def test_row_json_is_written_last_and_holds_the_facts(tmp_path):
    folder = make_folder(tmp_path)
    row = json.loads((folder / "row.json").read_text())
    assert row["app_sha256"] == SHA and row["n"] == 450 and row["k"] == 10 and row["frame_at_save"] == 460
    assert row["folders"] == ["3ds-mcp", "3ds-mcp/testapp"] and row["core"] == "1.0" and row["made"] == "2026-12-09 10:00"
    assert set(row["parts"]) == {"state", "state.meta", "state.sd/a.txt", "top.png"}
    assert row["parts"]["state"] == hashlib.sha256(b"S" * 40).hexdigest()
    assert folder.name == f"booted-{SHA[:12]}" and folder.parent == tmp_path / "testapp"


def test_a_row_is_refused_before_its_parts_exist(tmp_path):
    tmp = es.begin_folder(tmp_path, "testapp", "booted", SHA[:12])
    with pytest.raises(es.StatesError, match="state"):
        es.new_row(tmp, app_sha=SHA, n=1, k=1, core="c", fp="f", seed_flag=False, recipe_sha="r", made="t", folders=[])


def test_a_remake_replaces_only_its_own_folder(tmp_path):
    other = make_folder(tmp_path, "booted-seeded", seed_flag=True)
    first = make_folder(tmp_path)
    tmp = es.begin_folder(tmp_path, "testapp", "booted", SHA[:12])
    (tmp / "state").write_bytes(b"NEW")
    (tmp / "state.meta").write_bytes(b"m")
    (tmp / "state.sd").mkdir()
    final = es.finish_folder(tmp, es.new_row(tmp, app_sha=SHA, n=450, k=5, core="1", fp="f", seed_flag=False, recipe_sha="r", made="t", folders=[]))
    assert final == first and (first / "state").read_bytes() == b"NEW"
    assert sorted(p.name for p in (tmp_path / "testapp").iterdir()) == sorted([first.name, other.name])  # no .tmp, no .old left


def test_a_kill_before_the_swap_leaves_the_old_folder_whole(tmp_path):
    first = make_folder(tmp_path)
    tmp = es.begin_folder(tmp_path, "testapp", "booted", SHA[:12])
    (tmp / "state").write_bytes(b"NEW")  # killed here: row.json never written
    assert (first / "state").read_bytes() == b"S" * 40 and pick(tmp_path).from_state
    assert tmp in es.partial_folders(tmp_path)


def test_two_builds_sit_side_by_side(tmp_path):
    a = make_folder(tmp_path)
    b = make_folder(tmp_path, sha="12" * 32)
    assert a != b and a.exists() and b.exists()
    assert pick(tmp_path, build=Build("12" * 32)).from_state and pick(tmp_path).from_state


# ---- the map
def test_the_map_round_trips_a_row(tmp_path):
    row = es.MapRow("booted", "the app running", "own-build", SHA[:12], "win", "1.0", "f" * 12, "recipe", "r" * 12, "s" * 12, "450 + 10", "2026-12-09 10:00")
    path = tmp_path / "testapp" / "MAP.md"
    es.write_map(path, [row])
    assert es.read_map(path) == [row]
    other = es.MapRow("zed", "a | pipe", "own-build", SHA[:12], "win", "1.0", "f" * 12, "recipe", "r" * 12, "s" * 12, "450 + 1", "t")
    es.write_map(path, [row, other])
    assert es.read_map(path) == [row, other]


def test_the_readme_has_one_line_per_set(tmp_path):
    es.write_readme(tmp_path / "README.md", [("testapp", "testapp/MAP.md", 2, "2026-12-09 10:00"), ("other", "other/MAP.md", 1, "t")])
    lines = [ln for ln in (tmp_path / "README.md").read_text().splitlines() if ln.startswith("- ")]
    assert len(lines) == 2 and "testapp/MAP.md" in lines[0] and "2 states" in lines[0]


# ---- where the folder lives
def test_env_wins(tmp_path, monkeypatch):
    (tmp_path / "x").mkdir()
    assert es.states_root({"MCP_EMU_STATES": str(tmp_path / "x")}, ROOT) == tmp_path / "x"


def test_a_main_checkout_uses_its_own_folder(tmp_path):
    proj = tmp_path / "proj"
    (proj / ".git").mkdir(parents=True)
    (proj / "states").mkdir()
    assert es.states_root({}, proj) == proj / "states"


def test_a_worktree_reads_its_git_file_up_to_the_main_checkout(tmp_path):
    main = tmp_path / "main"
    (main / ".git" / "worktrees" / "lane").mkdir(parents=True)
    (main / "states").mkdir()
    wt = main / ".claude" / "worktrees" / "lane"
    wt.mkdir(parents=True)
    (wt / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'lane'}\n")
    assert es.states_root({}, wt) == main / "states"


def test_a_relative_gitdir_and_a_commondir_file(tmp_path):
    main = tmp_path / "main"
    gd = main / ".git" / "worktrees" / "lane"
    gd.mkdir(parents=True)
    (gd / "commondir").write_text("../..\n")
    (main / "states").mkdir()
    wt = tmp_path / "wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {Path('../main/.git/worktrees/lane')}\n")
    assert es.states_root({}, wt) == main / "states"


def test_nothing_found_gives_none(tmp_path):
    proj = tmp_path / "proj"
    proj.mkdir()
    assert es.states_root({}, proj) is None
    (proj / ".git").mkdir()
    assert es.states_root({}, proj) is None  # a main checkout whose states/ does not exist yet
    assert es.states_root({"MCP_EMU_STATES": str(tmp_path / "missing")}, proj) is None


def test_the_folder_is_never_the_private_state_dir_or_under_it(tmp_path, monkeypatch):
    priv = tmp_path / "private"
    (priv / "inner").mkdir(parents=True)
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(priv))
    assert es.states_root({"MCP_EMU_STATES": str(priv)}, ROOT) is None
    assert es.states_root({"MCP_EMU_STATES": str(priv / "inner")}, ROOT) is None
    assert es.states_root({"MCP_EMU_STATES": str(tmp_path)}, ROOT) == tmp_path  # a parent of it is not "under"


# ---- git guards
def test_states_is_git_ignored_apart_from_state():
    out = subprocess.run(["git", "check-ignore", "states/x/state"], cwd=ROOT, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, "states/ must be in .gitignore"
    lines = (ROOT / ".gitignore").read_text().splitlines()
    assert "states/" in lines and "state/" in lines and lines.index("states/") != lines.index("state/") + 0
    assert not any(ln.startswith("states/") and ln != "states/" for ln in lines)
