"""FTP-F4 part a: mkdir, rename and delete over FTP on the loopback model of ftpd, with no tool and no gate (FTP-PLAN section 6:
T11 rows for the three changes, T19 cuts, T20, T27). The wiring through the gate is in ``tests/link/test_ftp_change_tool.py``."""

from __future__ import annotations

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.files.test_ftp_put import FILES, Env, never_ok, open_to
from threeds_mcp.files.ftpchange import CHANGE_MIN_LEFT_S, RM_TREE_MAX, ftp_mkdir, ftp_rename, ftp_rm, ftp_rm_tree
from threeds_mcp.files.ftpfence import change_fence
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, ResultClass

APP = Manifest(
    name="app", title_id="0004000000AABBCC", process_name="APP",
    saves=("sdmc:/3ds/app/save.dat",), logs=("sdmc:/3ds/app/log/",), optional_saves=("sdmc:/3ds/app/opt.bin",), backup=("sdmc:/3ds/app/bak/",),
)
WITH_APP = LinkFiles(None, Policy(lambda: [APP], lambda: [], lambda: []))  # type: ignore[arg-type]
CHANGING = ("MKD", "RMD", "DELE", "RNFR", "RNTO")


def run(fake: ModelFtpd, act, *args, env: Env | None = None, files: LinkFiles = FILES):
    env = env or Env(fake, fence=lambda op, one, other: change_fence(files, op, one, other))
    conn = open_to(fake)
    try:
        return act(conn, env.put_env, *args)
    finally:
        conn.close()


def sent(fake: ModelFtpd) -> list[str]:
    return [line for line in fake.commands if line.split(" ")[0] in CHANGING]


# ---- mkdir -------------------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("v321", [False, True])
def test_t19_a_new_folder_is_made(v321):
    with ModelFtpd({}, {"/3ds"}, v321=v321) as fake:
        env = Env(fake)
        result = run(fake, ftp_mkdir, "/3ds/new", env=env)
        assert result.cls is ResultClass.OK and result.data["created"] is True and result.data["route"] == "ftp", result.text
        assert "/3ds/new" in fake.dirs and sent(fake) == ["MKD /3ds/new"]
        assert env.marks == ["state_sent", "effect"]


def test_t19_a_folder_that_exists_is_failed_exists_and_no_mkd_is_sent():
    with ModelFtpd({"/3ds/there/a.txt": b"x"}) as fake:
        result = run(fake, ftp_mkdir, "/3ds/there")
        assert result.cls is ResultClass.FAILED and result.data["code"] == "exists", result.text
        assert sent(fake) == []


def test_a_missing_parent_is_ftpds_550_and_the_text_asks_about_the_parent():
    with ModelFtpd({}, {"/3ds"}) as fake:
        result = run(fake, ftp_mkdir, "/3ds/no/deeper")
        assert result.cls is ResultClass.FAILED and "parent folder" in result.text and result.data["code"] == 550, result.text


def test_a_file_at_the_name_is_exists_too():
    with ModelFtpd({"/3ds/f": b"x"}) as fake:
        assert run(fake, ftp_mkdir, "/3ds/f").data["code"] == "exists"


@pytest.mark.parametrize("when,words", [("before", "was not made"), ("after", "is there; only the answer was lost")])
def test_t19_cut_mkd_is_found_out_and_never_ok(when, words):
    with ModelFtpd({}, {"/3ds"}, cut_at=("MKD", when)) as fake:
        result = run(fake, ftp_mkdir, "/3ds/new")
        never_ok(result)
        assert result.cls is ResultClass.FAILED and words in result.text, result.text


def test_t19_cut_mkd_with_no_reconnect_is_unknown():
    with ModelFtpd({}, {"/3ds"}, cut_at=("MKD", "after"), refuse_reconnect=True) as fake:
        result = run(fake, ftp_mkdir, "/3ds/new")
        assert result.cls is ResultClass.UNKNOWN and result.reason is Reason.FTP_UNSETTLED, result.text


def test_no_change_begins_with_less_than_8_s_left():
    with ModelFtpd({}, {"/3ds"}) as fake:
        env = Env(fake, left=lambda: CHANGE_MIN_LEFT_S - 0.1)
        result = run(fake, ftp_mkdir, "/3ds/new", env=env)
        assert result.cls is ResultClass.FAILED and result.reason is Reason.DEADLINE
        assert fake.path_commands() == [] and env.marks == []


# ---- rename ------------------------------------------------------------------------------------------------------------------------
def test_t19_rename_moves_a_file():
    with ModelFtpd({"/3ds/a.txt": b"AAA"}) as fake:
        result = run(fake, ftp_rename, "/3ds/a.txt", "/3ds/b.txt")
        assert result.cls is ResultClass.OK and result.data["target"] == "/3ds/b.txt", result.text
        assert fake.files == {"/3ds/b.txt": b"AAA"} and sent(fake) == ["RNFR /3ds/a.txt", "RNTO /3ds/b.txt"]


def test_t19_rename_onto_an_existing_file_is_failed_exists_with_no_rnfr_and_the_target_bytes_stay():
    with ModelFtpd({"/3ds/a.txt": b"AAA", "/3ds/b.txt": b"BBB"}) as fake:
        for _ in range(2):  # twice: the second call finds the same state
            result = run(fake, ftp_rename, "/3ds/a.txt", "/3ds/b.txt")
            assert result.cls is ResultClass.FAILED and result.data["code"] == "exists", result.text
        assert sent(fake) == [] and fake.files == {"/3ds/a.txt": b"AAA", "/3ds/b.txt": b"BBB"}


def test_t19_a_case_only_rename_finds_itself_and_says_to_use_another_name():
    # the model compares exact letters and a real card does not: the card holds the file under both spellings here
    with ModelFtpd({"/3ds/a.txt": b"AAA", "/3ds/A.txt": b"AAA"}) as fake:
        result = run(fake, ftp_rename, "/3ds/a.txt", "/3ds/A.txt")
        assert result.cls is ResultClass.FAILED and result.data["code"] == "exists", result.text
        assert "rename it to another name first" in result.text and sent(fake) == []


def test_rename_of_a_missing_source_is_failed_not_found():
    with ModelFtpd({}, {"/3ds"}) as fake:
        result = run(fake, ftp_rename, "/3ds/a.txt", "/3ds/b.txt")
        assert result.cls is ResultClass.FAILED and result.data["code"] == "not_found" and sent(fake) == []


def test_rename_of_a_folder_says_that_sav_files_inside_were_not_looked_for():
    with ModelFtpd({"/3ds/d/a.txt": b"x"}) as fake:
        result = run(fake, ftp_rename, "/3ds/d", "/3ds/e")
        assert result.cls is ResultClass.OK and ".sav" in result.text and "/3ds/e/a.txt" in fake.files


def test_t19_rename_of_a_folder_that_holds_a_manifests_save_is_refused():
    with ModelFtpd({"/3ds/app/save.dat": b"s"}) as fake:
        result = run(fake, ftp_rename, "/3ds/app", "/3ds/app2", files=WITH_APP)
        assert result.cls is ResultClass.REFUSED and fake.path_commands() == [], result.text


@pytest.mark.parametrize("when,words", [("before", "was not renamed"), ("after", "was renamed to /3ds/b.txt; only the answer was lost")])
def test_t19_cut_rnto_is_found_out_with_both_names(when, words):
    with ModelFtpd({"/3ds/a.txt": b"AAA"}, cut_at=("RNTO", when)) as fake:
        result = run(fake, ftp_rename, "/3ds/a.txt", "/3ds/b.txt")
        never_ok(result)
        assert result.cls is ResultClass.FAILED and words in result.text, result.text


# ---- delete, one entry -------------------------------------------------------------------------------------------------------------
def test_t19_rm_of_a_file():
    with ModelFtpd({"/3ds/a.txt": b"AAA"}) as fake:
        result = run(fake, ftp_rm, "/3ds/a.txt")
        assert result.cls is ResultClass.OK and result.data["deleted"] is True and fake.files == {}
        assert sent(fake) == ["DELE /3ds/a.txt"]


def test_t19_rm_of_an_empty_folder_uses_rmd():
    with ModelFtpd({}, {"/3ds/e"}) as fake:
        result = run(fake, ftp_rm, "/3ds/e")
        assert result.cls is ResultClass.OK and "/3ds/e" not in fake.dirs and sent(fake) == ["RMD /3ds/e"]


def test_t19_rm_of_a_full_folder_is_failed_and_nothing_is_gone():
    with ModelFtpd({"/3ds/d/a.txt": b"x"}) as fake:
        result = run(fake, ftp_rm, "/3ds/d")
        assert result.cls is ResultClass.FAILED and "recursive=true" in result.text and result.data["code"] == 550, result.text
        assert fake.files == {"/3ds/d/a.txt": b"x"}


def test_t19_rm_of_a_missing_name_is_ok_already_gone():
    with ModelFtpd({}, {"/3ds"}) as fake:
        result = run(fake, ftp_rm, "/3ds/nope")
        assert result.cls is ResultClass.OK and result.data["deleted"] is False and "already gone" in result.text and sent(fake) == []


@pytest.mark.parametrize("when,words", [("before", "was not deleted"), ("after", "is gone; only the answer was lost")])
def test_t19_cut_dele_is_found_out_and_never_ok(when, words):
    with ModelFtpd({"/3ds/a.txt": b"AAA"}, cut_at=("DELE", when)) as fake:
        result = run(fake, ftp_rm, "/3ds/a.txt")
        never_ok(result)
        assert result.cls is ResultClass.FAILED and words in result.text, result.text


# ---- recursive delete ----------------------------------------------------------------------------------------------------------------
TREE = {"/3ds/t/a.txt": b"a", "/3ds/t/b.txt": b"b", "/3ds/t/s/c.txt": b"c", "/3ds/t/s/u/d.txt": b"d"}  # 4 files + t, s, u = 7 entries
SIX = {"/3ds/t/a.txt": b"a", "/3ds/t/b.txt": b"b", "/3ds/t/s/c.txt": b"c", "/3ds/t/s/d.txt": b"d"}  # t, s and 4 files = 6 entries


def test_t20_a_tree_of_six_entries_is_gone_with_the_true_count_and_children_first():
    with ModelFtpd(SIX) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t")
        assert result.cls is ResultClass.OK and result.data["entries"] == 6 and result.data["deleted"] is True, result.text
        assert fake.files == {} and "/3ds/t" not in fake.dirs and "/3ds/t/s" not in fake.dirs
        removals = [line for line in sent(fake)]
        assert removals[-1] == "RMD /3ds/t" and removals.index("RMD /3ds/t/s") < removals.index("RMD /3ds/t")
        assert all(removals.index(f"DELE {p}") < removals.index("RMD /3ds/t/s") for p in ("/3ds/t/s/c.txt", "/3ds/t/s/d.txt"))


def deleted_nothing(fake: ModelFtpd, before: dict[str, bytes]) -> None:
    assert not [line for line in sent(fake)] and fake.files == before


@pytest.mark.parametrize("name,files", [("evidence log", WITH_APP), ("save", WITH_APP), ("sav deep", FILES)])
def test_t20_a_protected_entry_anywhere_inside_refuses_the_whole_call(name, files):
    tree = {"/3ds/t/a.txt": b"a", "/3ds/t/s/u/c.txt": b"c"}
    tree[{"evidence log": "/3ds/t/s/boot.txt", "save": "/3ds/t/s/u/x.sav", "sav deep": "/3ds/t/s/u/x.SAV"}[name]] = b"z"
    with ModelFtpd(tree) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t", files=files)
        assert result.cls is ResultClass.REFUSED, (name, result.text)
        deleted_nothing(fake, tree)


def test_t20_a_name_with_a_control_character_refuses_the_whole_call_and_the_text_is_clean():
    tree = {"/3ds/t/a.txt": b"a", "/3ds/t/bad\x01name.txt": b"z"}
    with ModelFtpd(tree) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t")
        assert result.cls is ResultClass.REFUSED and "\x01" not in result.text and "badname.txt" in result.text, repr(result.text)
        deleted_nothing(fake, tree)


def test_t20_301_entries_are_refused_too_many_and_nothing_is_deleted():
    tree = {f"/3ds/t/f{i:03}": b"x" for i in range(RM_TREE_MAX + 1 - 1)}  # 300 files + the folder = 301 entries
    with ModelFtpd(tree) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t")
        assert result.cls is ResultClass.REFUSED and result.data["code"] == "too_many", result.text
        deleted_nothing(fake, tree)


def test_t20_300_entries_are_allowed():
    tree = {f"/3ds/t/f{i:03}": b"x" for i in range(RM_TREE_MAX - 1)}
    with ModelFtpd(tree) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t")
        assert result.cls is ResultClass.OK and result.data["entries"] == RM_TREE_MAX, result.text


def test_a_tree_of_a_file_or_a_missing_folder():
    with ModelFtpd({"/3ds/f": b"x"}, {"/3ds"}) as fake:
        assert run(fake, ftp_rm_tree, "/3ds/f").data["code"] == "not_a_folder"
        gone = run(fake, ftp_rm_tree, "/3ds/nope")
        assert gone.cls is ResultClass.OK and gone.data["deleted"] is False


@pytest.mark.parametrize("when", ["before", "after"])
def test_t20_a_cut_on_the_third_delete_stops_the_run_partial_with_the_count_and_goes_on_never(when):
    seen = {"n": 0}

    def third(arg: str) -> bool:
        seen["n"] += 1
        return seen["n"] == 3

    with ModelFtpd(SIX, cut_at=("DELE", when, third)) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t")
        assert result.cls is ResultClass.FAILED and result.data["code"] == "partial", result.text
        assert "of 6" in result.text and "call again" in result.text
        assert len(fake.files) == (2 if when == "before" else 1)  # the first two deletes went; the third went only when the answer alone was cut
        assert len([c for c in fake.commands if c.startswith("DELE")]) == 3  # nothing after the fault


def test_t20_a_cut_with_no_reconnect_is_unknown():
    seen = {"n": 0}

    def third(arg: str) -> bool:
        seen["n"] += 1
        return seen["n"] == 3

    with ModelFtpd(SIX, cut_at=("DELE", "after", third), refuse_reconnect=True) as fake:
        result = run(fake, ftp_rm_tree, "/3ds/t")
        assert result.cls is ResultClass.UNKNOWN and result.reason is Reason.FTP_UNSETTLED, result.text


def test_t20_each_delete_wants_8_s_left_else_partial():
    ticks = iter([30.0, 30.0, 30.0, 30.0] + [CHANGE_MIN_LEFT_S - 1] * 100)
    with ModelFtpd(SIX) as fake:
        env = Env(fake, left=lambda: next(ticks), fence=lambda op, one, other: change_fence(FILES, op, one, other))
        result = run(fake, ftp_rm_tree, "/3ds/t", env=env)
        assert result.cls is ResultClass.FAILED and result.data["code"] == "partial" and "call again" in result.text, result.text


def test_one_effect_mark_per_victim_names_it():
    with ModelFtpd(SIX) as fake:
        texts: list[str] = []
        env = Env(fake, fence=lambda op, one, other: change_fence(FILES, op, one, other))
        env.put_env = env.put_env.__class__(**{**env.put_env.__dict__, "effect": texts.append})
        run(fake, ftp_rm_tree, "/3ds/t", env=env)
        assert len(texts) == 6 and "/3ds/t/s/d.txt" in " ".join(texts)


# ---- T27: the image-rename rule and the half-way repair -----------------------------------------------------------------------------------
def test_t27_a_game_image_is_never_renamed_to_a_plain_name():
    with ModelFtpd({"/3ds/x.gba": b"rom"}) as fake:
        result = run(fake, ftp_rename, "/3ds/x.gba", "/3ds/x.bin")
        assert result.cls is ResultClass.REFUSED and fake.path_commands() == []


def test_t27_a_3dsx_may_be_renamed_and_the_half_way_put_is_repaired():
    with ModelFtpd({"/3ds/x.3dsx": b"app", "/3ds/y.gba.mcp-ftp-old": b"old"}) as fake:
        assert run(fake, ftp_rename, "/3ds/x.3dsx", "/3ds/y.3dsx").cls is ResultClass.OK
        repair = run(fake, ftp_rename, "/3ds/y.gba.mcp-ftp-old", "/3ds/y.gba")
        assert repair.cls is ResultClass.OK and fake.files == {"/3ds/y.3dsx": b"app", "/3ds/y.gba": b"old"}, repair.text


# ---- T11: the fenced places, all three changes --------------------------------------------------------------------------------------------
FENCED = ["/luma/mcp/x", "/3ds-mcp/probe/x", "/3ds-mcp/kit/req-1.txt", "/roms/new", "/3ds/boot.txt", "/3ds/app/log/x", "/3ds/boot.3dsx",
          "/boot.3dsx", "/rootfile", "/3ds/app/save.dat", "/3ds/app/bak/x"]


@pytest.mark.parametrize("path", FENCED)
def test_t11_every_fenced_place_is_refused_by_mkdir_rename_and_rm_with_no_path_command(path):
    with ModelFtpd({"/3ds/plain.txt": b"p"}, {"/3ds"}) as fake:
        for result in (run(fake, ftp_mkdir, path, files=WITH_APP), run(fake, ftp_rename, "/3ds/plain.txt", path, files=WITH_APP),
                       run(fake, ftp_rename, path, "/3ds/other", files=WITH_APP), run(fake, ftp_rm, path, files=WITH_APP),
                       run(fake, ftp_rm_tree, path, files=WITH_APP)):
            assert result.cls is ResultClass.REFUSED, (path, result.text)
        assert fake.path_commands() == []


def test_t11_the_card_root_a_folder_holding_a_log_and_a_folder_holding_a_save_are_refused():
    with ModelFtpd({"/3ds/app/log/boot.txt": b"l", "/3ds/app/save.dat": b"s"}) as fake:
        for path in ("/", "/3ds/app/log", "/3ds/app"):
            for act in (ftp_rm, ftp_rm_tree):
                assert run(fake, act, path, files=WITH_APP).cls is ResultClass.REFUSED, (path, act)
        assert run(fake, ftp_rename, "/3ds/app", "/3ds/other", files=WITH_APP).cls is ResultClass.REFUSED
        assert run(fake, ftp_rename, "/3ds/plain", "/3ds/app/save.dat", files=WITH_APP).cls is ResultClass.REFUSED  # onto a save path
        assert fake.path_commands() == []
