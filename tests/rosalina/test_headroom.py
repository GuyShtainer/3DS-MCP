"""PLAN 3.5 / M1c-1: the headroom lookup in `n3ds_status` (route describe) and in `rosalina check`'s card report."""

import hashlib
import io
import json
import struct

from tests.link.scripted import status_payload
from tests.link.test_routing import det
from tests.rosalina.test_cxi import make_file
from threeds_mcp.link import frames
from threeds_mcp.rosalina import check, install
from threeds_mcp.server.routing import RouteTable

CAP = 100_000


def manifest_dir(tmp_path, *, data=None, number=7, name="out"):
    directory = tmp_path / name
    directory.mkdir()
    data = make_file() if data is None else data
    manifest = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": CAP}
    if number is not None:
        manifest["build_number"] = number
    (directory / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf-8")
    return directory, CAP - len(data)


def described(build_dir, build):
    payload = bytearray(status_payload())
    struct.pack_into("<H", payload, 0, build)
    table = RouteTable(lambda: det(), lambda: 0.0, build_dir)
    table.refresh()
    table.note_status(frames.decode_status(bytes(payload)))
    return table.describe()


def test_status_headroom_when_build_number_matches_byte_0(tmp_path):
    directory, room = manifest_dir(tmp_path, number=7)
    assert str(room) in described(directory, 7)["module_headroom"]


def test_status_headroom_not_known_when_build_differs(tmp_path):
    directory, _ = manifest_dir(tmp_path, number=7)
    assert described(directory, 8)["module_headroom"] == "not known"
    assert described(directory, 1)["module_headroom"] == "not known"  # a host build never matches


def test_status_headroom_not_known_without_build_number_or_manifest(tmp_path):
    directory, _ = manifest_dir(tmp_path, number=None)
    assert described(directory, 0)["module_headroom"] == "not known"
    assert described(directory, 7)["module_headroom"] == "not known"
    assert described(tmp_path / "missing", 7)["module_headroom"] == "not known"
    (directory / "MANIFEST.json").write_text("{not json", encoding="utf-8")
    assert described(directory, 7)["module_headroom"] == "not known"


def card_with(tmp_path, data):
    from tests.rosalina.test_install import module

    tmp_path.mkdir(exist_ok=True)
    card = tmp_path / "card"
    (card / "luma" / "sysmodules").mkdir(parents=True)
    module(card).write_bytes(data)
    return install.FolderTarget(card)


def report(target, build_dir):
    out = io.StringIO()
    check.card_report(target, out, build_dir)
    return out.getvalue()


def test_card_headroom_when_the_card_file_matches_the_manifest(tmp_path):
    directory, room = manifest_dir(tmp_path)
    text = report(card_with(tmp_path, make_file()), directory)
    assert "headroom of the build on the card" in text and str(room) in text and "reboot" in text


def test_card_headroom_not_known_for_another_file_no_build_number_or_no_manifest(tmp_path):
    directory, _ = manifest_dir(tmp_path)
    text = report(card_with(tmp_path, make_file() + b"\0" * 512), directory)
    assert "headroom: not known" in text and "of the build on the card" not in text
    bare, _ = manifest_dir(tmp_path, number=None, name="bare")
    target = card_with(tmp_path / "second", make_file())
    assert "headroom: not known" in report(target, bare)
    assert "headroom: not known" in report(target, tmp_path / "missing")


def put(directory, name, data, number, cap=CAP):
    manifest = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": cap}
    if number is not None:
        manifest["build_number"] = number
    (directory / name).write_text(json.dumps(manifest), encoding="utf-8")


def test_build_release_install_build_debug_still_shows_the_releases_headroom(tmp_path):
    """The debug build deleted MANIFEST.json (do_pc); the installed release is still under its own name."""
    directory = tmp_path / "out"
    directory.mkdir()
    release, debug = make_file(), make_file() + b"\0" * 512
    put(directory, "MANIFEST-release.json", release, 7)
    put(directory, "MANIFEST-debug.json", debug, 8)
    assert str(CAP - len(release)) in described(directory, 7)["module_headroom"]
    assert str(CAP - len(debug)) in described(directory, 8)["module_headroom"]
    text = report(card_with(tmp_path, release), directory)
    assert str(CAP - len(release)) in text and "MANIFEST-release.json" in text
    assert "not compared" in text  # MANIFEST.json is missing: said, and the lookup still works


def test_a_failed_run_with_only_the_release_manifest_left(tmp_path):
    directory = tmp_path / "out"
    directory.mkdir()
    put(directory, "MANIFEST-release.json", make_file(), 7)
    (directory / "MANIFEST-debug.json").write_text("{broken", encoding="utf-8")
    assert "under the size cap" in described(directory, 7)["module_headroom"]
    assert described(directory, 9)["module_headroom"] == "not known"


def test_two_manifests_with_one_number_and_different_sha_say_not_known(tmp_path):
    directory = tmp_path / "out"
    directory.mkdir()
    put(directory, "MANIFEST-release.json", make_file(), 7)
    put(directory, "MANIFEST-debug.json", make_file() + b"\0" * 512, 7)
    assert described(directory, 7)["module_headroom"] == "not known"


def test_two_manifests_with_one_number_and_the_same_sha_are_one_build(tmp_path):
    directory = tmp_path / "out"
    directory.mkdir()
    put(directory, "MANIFEST.json", make_file(), 7)
    put(directory, "MANIFEST-release.json", make_file(), 7)  # the pair is a copy of the release manifest
    assert "under the size cap" in described(directory, 7)["module_headroom"]


def test_the_card_report_names_the_first_manifest_with_the_cards_sha(tmp_path):
    directory = tmp_path / "out"
    directory.mkdir()
    put(directory, "MANIFEST.json", make_file(), 7)
    put(directory, "MANIFEST-release.json", make_file(), 7)
    assert "(MANIFEST.json)" in report(card_with(tmp_path, make_file()), directory)


def test_the_packed_releases_headroom_is_found_from_its_own_manifest(tmp_path):
    """AU4a2: `build.sh --pack` leaves only MANIFEST-release-pack.json; the glob of the debug manifests never found it."""
    directory = tmp_path / "out"
    directory.mkdir()
    packed = make_file()
    put(directory, "MANIFEST-release-pack.json", packed, 9)
    assert install.manifest_names(directory)[:4] == ["MANIFEST.json", "MANIFEST-release.json", "MANIFEST-debug.json", "MANIFEST-release-pack.json"]
    assert str(CAP - len(packed)) in described(directory, 9)["module_headroom"]
    assert str(CAP - len(packed)) in report(card_with(tmp_path, packed), directory)
