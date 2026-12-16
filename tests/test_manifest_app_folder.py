"""HF-AF (C1-HANDSFREE-REV3 section 2): a manifest may name its app's own top-level folder (``app_folder``), for reads only.

One test per AF row of the plan's table; fake names only (title id from ``tools/r14_fake_ids.txt``)."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeLister, FakeVFileStub, build_sdfiles, open_run
from tests.fakes.guard import FakeGuard
from tests.fakes.manifests import FakeManifests
from threeds_mcp.manifests import ManifestError, ManifestRegistry, parse_manifest, to_facade
from threeds_mcp.manifests import accept as accept_module
from threeds_mcp.manifests.accept import QUESTION_TOO_LARGE, question_for
from threeds_mcp.manifests.schema import WIDENING_FIELDS
from threeds_mcp.files.policy import Policy, wall_allows
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

HEAD = 'title_id = "000400000F3DE701"\nprocess_name = "MYAPP"\nsave_copy_kib = 8\n'
OLD_BASE = HEAD + 'saves = ["sdmc:/3ds/myapp/s.sav"]\nlogs = ["sdmc:/3ds-mcp/myapp/log.txt"]\n'
# The widening digest the code BEFORE HF-AF (main fb9a71b4) gives OLD_BASE (computed from a git archive of that commit).
OLD_BASE_WIDENING_DIGEST = "c370bc578e6016f9b4f9a50c6180b459e1ed5a2801c94588226d93ad554da3dd"
FOLDER = 'app_folder = "sdmc:/MyApp"\n'


def text(extra: str = "", head: str = HEAD) -> str:
    return head + extra


def parse(extra: str, name: str = "myapp", head: str = HEAD):
    return parse_manifest(name, text(extra, head))


def refused(extra: str, match: str, head: str = HEAD) -> None:
    with pytest.raises(ManifestError, match=match):
        parse(extra, head=head)


# ------------------------------------------------------------------------------------------------ AF-1 .. AF-4c
@pytest.mark.parametrize("value", ["sdmc:/a/b", "sdmc:/", "sdmc:/MyApp/sub", "sdmc:/MyApp/", ""])
def test_af_1_one_segment(value: str) -> None:
    refused(f'app_folder = "{value}"\n', "app_folder")


@pytest.mark.parametrize("value", ["sdmc:/luma", "sdmc:/NINTENDO 3DS", "sdmc:/gm9", "sdmc:/boot9strap", "sdmc:/x.firm", "sdmc:/boot.3dsx",
                                   "sdmc:/MYAPP~1", "sdmc:/MyApp."])  # fmt: skip
def test_af_2_the_wall_refuses_system_folders(value: str) -> None:
    refused(f'app_folder = "{value}"\n', "app_folder")


@pytest.mark.parametrize("value", ["luma", "NINTENDO 3DS", "gm9", "boot9strap", "x.firm", "boot.3dsx"])
def test_af_2_the_wall_text_is_the_refusal_for_the_real_system_folders(value: str) -> None:
    refused(f'app_folder = "sdmc:/{value}"\n', "system folder the console wall refuses")


@pytest.mark.parametrize("value", ["sdmc:/3DS", "sdmc:/3ds", "sdmc:/3ds-mcp", "sdmc:/3DS-MCP"])
def test_af_3_not_a_writable_root(value: str) -> None:
    refused(f'app_folder = "{value}"\n', "writable root")


@pytest.mark.parametrize("name", ["DCIM", "private", "Nintendo DSiWare"])  # AF-4, AF-4b, AF-4c
def test_af_4_the_never_set_names(name: str) -> None:
    refused(f'app_folder = "sdmc:/{name}"\n', "never an app's own folder")


# ------------------------------------------------------------------------------------------------ AF-5, AF-6
def test_af_5_whole_segment_and_case_folded() -> None:
    refused(FOLDER + 'saves = ["sdmc:/MyAppX/s.sav"]\n', "must be sdmc:/3ds-mcp")
    model = parse(FOLDER + 'saves = ["sdmc:/MYAPP/s.sav"]\n')
    assert model.saves == ("sdmc:/MYAPP/s.sav",) and model.app_folder == "sdmc:/MyApp"


def test_af_5_the_branch_serves_saves_optional_saves_and_backup() -> None:
    model = parse(FOLDER + 'saves = ["sdmc:/MyApp/a.sav"]\noptional_saves = ["sdmc:/MyApp/b.sav"]\nbackup = ["sdmc:/MyApp/c.sav"]\n')
    assert (model.saves, model.optional_saves, model.backup) == (("sdmc:/MyApp/a.sav",), ("sdmc:/MyApp/b.sav",), ("sdmc:/MyApp/c.sav",))


def test_a_path_below_the_folder_without_an_app_folder_is_refused_as_before() -> None:
    refused('saves = ["sdmc:/MyApp/s.sav"]\n', "must be sdmc:/3ds-mcp")


def test_af_6_strictly_below_and_transient_may_equal() -> None:
    for key in ("saves", "optional_saves", "backup"):
        refused(FOLDER + f'{key} = ["sdmc:/MyApp"]\n', "must be sdmc:/3ds-mcp")
        refused(FOLDER + f'{key} = ["sdmc:/MyApp/"]\n', "must be sdmc:/3ds-mcp")
    assert parse(FOLDER + 'transient = ["sdmc:/MyApp/"]\n').transient == ("sdmc:/MyApp/",)
    assert parse(FOLDER + 'transient = ["sdmc:/MyApp/tmp/"]\n').transient == ("sdmc:/MyApp/tmp/",)


def test_the_refusal_text_names_app_folder_and_the_granted_clause_only_when_granted() -> None:
    with pytest.raises(ManifestError) as plain:
        parse('saves = ["sdmc:/Other/s.sav"]\n')
    assert "also below the manifest's app_folder" in str(plain.value) and "granted folder" not in str(plain.value)
    with pytest.raises(ManifestError) as granted:
        parse_manifest("myapp", text('saves = ["sdmc:/Other/s.sav"]\n'), granted=("/elsewhere",))
    assert "granted folder" in str(granted.value)


# ------------------------------------------------------------------------------------------------ AF-7, AF-8
def test_af_7_app_folder_is_widening_and_a_change_is_in_the_snapshot() -> None:
    assert "app_folder" in WIDENING_FIELDS
    one, two = parse(FOLDER), parse('app_folder = "sdmc:/OtherApp"\n')
    assert one.widening["app_folder"] == "sdmc:/MyApp" and one.widening_digest != two.widening_digest
    assert parse("").widening_digest != one.widening_digest


async def test_af_7_a_changed_folder_re_pends_and_the_question_shows_old_and_new(tmp_path: Path) -> None:
    reg = _registry(tmp_path, FOLDER)
    assert (await reg.accept("myapp", FakeGuard())).accepted
    _write(tmp_path, 'app_folder = "sdmc:/OtherApp"\n')
    reg.reload()
    assert reg.get("myapp") is None and [e.name for e in reg.pending()] == ["myapp"]
    guard = FakeGuard()
    assert (await reg.accept("myapp", guard)).accepted
    assert "- app_folder: " in guard.confirms[0][0] and '"sdmc:/MyApp"  ->  "sdmc:/OtherApp"' in guard.confirms[0][0]


def test_af_8_a_manifest_without_the_key_keeps_its_old_digest() -> None:
    model = parse_manifest("myapp", OLD_BASE)
    assert model.widening_digest == OLD_BASE_WIDENING_DIGEST
    assert "app_folder" not in model.widening and model.app_folder == ""


# ------------------------------------------------------------------------------------------------ AF-9
def test_af_9_another_manifests_tree_is_refused(tmp_path: Path) -> None:
    folder = tmp_path / "state" / "manifests"
    folder.mkdir(parents=True)
    (folder / "myapp.toml").write_text(text(FOLDER))
    (folder / "other.toml").write_text(
        text('app_folder = "sdmc:/MYAPP"\n', head='title_id = "000400000F3DE7E0"\nprocess_name = "OTHERAPP"\nsave_copy_kib = 8\n')
    )
    entries = {e.name: e for e in ManifestRegistry(tmp_path / "state").report()}
    assert all(e.status == "refused" and e.reason.startswith("ambiguous: app_folder shared with") for e in entries.values())
    assert "other" in entries["myapp"].reason and "myapp" in entries["other"].reason


def test_af_9_a_manifest_alone_with_a_folder_is_not_a_clash(tmp_path: Path) -> None:
    folder = tmp_path / "state" / "manifests"
    folder.mkdir(parents=True)
    (folder / "myapp.toml").write_text(text(FOLDER))
    (folder / "other.toml").write_text(text("", head='title_id = "000400000F3DE7E0"\nprocess_name = "OTHERAPP"\n'))
    assert {e.status for e in ManifestRegistry(tmp_path / "state").report()} == {"pending"}


# ------------------------------------------------------------------------------------------------ AF-11
def _write(tmp_path: Path, extra: str) -> None:
    (tmp_path / "state" / "manifests" / "myapp.toml").write_text(text(extra))


def _registry(tmp_path: Path, extra: str) -> ManifestRegistry:
    (tmp_path / "state" / "manifests").mkdir(parents=True, exist_ok=True)
    _write(tmp_path, extra)
    return ManifestRegistry(tmp_path / "state")


LINE = 'READS OUTSIDE /3ds: "sdmc:/MyApp/"'


async def test_af_11_first_sight_shows_the_line_first(tmp_path: Path) -> None:
    guard = FakeGuard()
    await _registry(tmp_path, FOLDER + 'saves = ["sdmc:/MyApp/s.sav"]\n').accept("myapp", guard)
    question = guard.confirms[0][0]
    assert LINE in question and question.index(LINE) < question.index("- app_folder:")
    assert "this app's own folder; the saves listed there become readable" in question


async def test_af_11_an_added_save_below_an_accepted_folder_shows_the_line_again(tmp_path: Path) -> None:
    reg = _registry(tmp_path, FOLDER + 'saves = ["sdmc:/MyApp/s.sav"]\n')
    await reg.accept("myapp", FakeGuard())
    _write(tmp_path, FOLDER + 'saves = ["sdmc:/MyApp/s.sav", "sdmc:/MyApp/t.sav"]\n')
    reg.reload()
    guard = FakeGuard()
    assert (await reg.accept("myapp", guard)).accepted
    assert LINE in guard.confirms[0][0] and "- app_folder:" not in guard.confirms[0][0]  # the folder itself did not change


async def test_af_11_no_line_when_the_change_is_outside_the_folder_or_there_is_no_folder(tmp_path: Path) -> None:
    reg = _registry(tmp_path, FOLDER + 'saves = ["sdmc:/MyApp/s.sav"]\n')
    await reg.accept("myapp", FakeGuard())
    _write(tmp_path, FOLDER + 'saves = ["sdmc:/MyApp/s.sav"]\nlogs = ["sdmc:/3ds-mcp/myapp/log.txt"]\n')
    reg.reload()
    guard = FakeGuard()
    await reg.accept("myapp", guard)
    assert "READS OUTSIDE" not in guard.confirms[0][0]
    plain = parse(OLD_BASE.replace(HEAD, ""))
    assert "READS OUTSIDE" not in question_for(plain, None)


# ------------------------------------------------------------------------------------------------ AF-13, AF-14
def test_af_13_writable_never_takes_the_branch() -> None:
    refused(FOLDER + 'writable = ["sdmc:/MyApp/"]\n', "writable never takes app_folder")
    refused(FOLDER + 'writable = ["sdmc:/MyApp/sub/"]\n', "writable never takes app_folder")


@pytest.mark.parametrize(("extra", "parses"), [
    (FOLDER + 'saves = ["sdmc:/MyApp/x.sav"]\n', True),
    (FOLDER + 'saves = ["sdmc:/MyApp/sub/x.sav"]\nwritable = ["sdmc:/MyApp/sub/"]\n', False),
])  # fmt: skip
async def test_af_14_the_stock_route_refuses_a_put_below_the_folder(tmp_path: Path, extra: str, parses: bool) -> None:
    """With an accepted manifest the stock ``SdFiles.put`` into the app folder is REFUSED ``path_policy``: the manifest either
    does not parse (writable: it must raise) or reads only (saves: it must parse, and the put is then refused)."""
    target = "sdmc:/MyApp/sub/x.sav" if "sub/x.sav" in extra else "sdmc:/MyApp/x.sav"
    if not parses:
        refused(extra, "writable never takes app_folder")
        return
    model = parse(extra)
    stub = FakeVFileStub({})
    try:
        rig = make_rig(loaded(tmp_path / "cal", ""))
        rig.manifests = FakeManifests(Manifest(**to_facade(model)))
        open_run(rig, tmp_path / "run")
        sd = build_sdfiles(rig, stub, lister=FakeLister())
        with pytest.raises(Refused) as caught:
            await sd.put(target, b"data")
        assert caught.value.reason == Reason.PATH_POLICY and stub.log == []
    finally:
        stub.close()


# ------------------------------------------------------------------------------------------------ AF-15 .. AF-17
def test_m3_the_real_policy_reads_only_the_listed_save_and_the_wall_adds_no_write() -> None:
    model = parse(FOLDER + 'saves = ["sdmc:/MyApp/s.sav"]\ntransient = ["sdmc:/MyApp/"]\n')
    policy = Policy(lambda: [Manifest(**to_facade(model))], lambda: [], lambda: [])
    assert policy.can_read("sdmc:/MyApp/s.sav")
    assert not policy.can_read("sdmc:/MyApp/other.sav")
    assert not policy.can_list("sdmc:/MyApp/other.sav") and not policy.can_list("sdmc:/MyApp")
    assert not wall_allows("write", "/MyApp/x.sav", ())


def test_m1_the_reads_outside_line_shows_the_folder_json_quoted() -> None:
    model = parse('app_folder = "sdmc:/My App (x)"\nsaves = ["sdmc:/My App (x)/s.sav"]\n')
    assert 'READS OUTSIDE /3ds: "sdmc:/My App (x)/" (' in question_for(model, None)


def test_n1_the_wall_cannot_tell_a_root_file_from_a_folder_by_name() -> None:
    """``is_file`` is a fact about the card, not the name (a folder may be called ``a.dat``), so a dotted root name parses; below
    it nothing can exist, and ``transient`` equal to it gives existence only."""
    assert parse('app_folder = "sdmc:/Thing.dat"\n').app_folder == "sdmc:/Thing.dat"


def test_af_15_a_host_manifest_refuses_the_key() -> None:
    head = 'kind = "hbldr_host"\ntitle_id = "000400000F3DE7E0"\nprocess_name = "HOSTAPP"\n'
    refused(FOLDER, "app_folder", head=head)


async def test_af_16_the_question_size_check_still_holds(tmp_path: Path, monkeypatch) -> None:
    saves = ", ".join(f'"sdmc:/MyApp/save{i:02d}.sav"' for i in range(32))
    extra = FOLDER + f"saves = [{saves}]\n"
    guard = FakeGuard()
    out = await _registry(tmp_path / "a", extra).accept("myapp", guard)
    if guard.confirms:  # it fits the guard window: asked in full, never cut
        assert out.accepted and all(f"save{i:02d}.sav" in guard.confirms[0][0] for i in range(32))
    else:
        assert out.reason == QUESTION_TOO_LARGE
    monkeypatch.setattr(accept_module, "GUARD_QUESTION_MAX", 300)  # forced: the line plus 32 saves cannot fit
    tight = FakeGuard()
    out = await _registry(tmp_path / "b", extra).accept("myapp", tight)
    assert not out.accepted and out.reason == QUESTION_TOO_LARGE and tight.confirms == []


def test_af_17_the_facade_key_set_is_unchanged() -> None:
    names = {f.name for f in dataclasses.fields(Manifest)}
    facade = to_facade(parse(FOLDER + 'saves = ["sdmc:/MyApp/s.sav"]\n'))
    assert "app_folder" not in facade and set(facade) <= names
    assert set(facade) == set(to_facade(parse_manifest("myapp", OLD_BASE)))
