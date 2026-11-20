"""SZ-1: per-sitting debug sets on the Mac side: `install --set`, `check --set`, and the side-by-side manifests."""

import hashlib
import io
import json
from pathlib import Path

import pytest

from tests.rosalina.test_check import healthy_card, module
from tests.rosalina.test_cxi import CAP, make_file
from tests.rosalina.test_install import pinned_cap  # noqa: F401  (autouse fixture)
from threeds_mcp import cli
from threeds_mcp.rosalina import check, install


def put_set(folder: Path, name: str, data: bytes, number: int, **extra) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    module_name, manifest_name = install.set_files(name)
    (folder / module_name).write_bytes(data)
    body = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": CAP, "build_number": number,
            "mode": "release" if name == "release" else "debug", "debug_set": name, **extra}
    (folder / manifest_name).write_text(json.dumps(body), encoding="utf-8")


def variant(tag: int) -> bytes:
    data = bytearray(make_file())
    data[-1] ^= tag  # same length, other bytes
    return bytes(data)


def install_set(card: Path, build: Path, name: str | None, drill: bool = False):
    out = io.StringIO()
    try:
        install.install(install.FolderTarget(card), build, (), drill, out, False, name)
    except install.InstallError as exc:
        return str(exc), out.getvalue()
    return None, out.getvalue()


@pytest.fixture
def card(tmp_path):
    root = tmp_path / "card"
    root.mkdir()
    return root


def test_manifest_names_lists_the_fixed_three_then_sorted_set_manifests(tmp_path):
    for name in ("h1c", "full", "h1b"):
        put_set(tmp_path, name, variant(1), 1)
    names = install.manifest_names(tmp_path)
    assert names[:3] == ["MANIFEST.json", "MANIFEST-release.json", "MANIFEST-debug.json"]
    assert names[3:] == ["MANIFEST-debug-full.json", "MANIFEST-debug-h1b.json", "MANIFEST-debug-h1c.json"]


def test_sets_side_by_side_install_each_its_own_build(tmp_path, card):
    build = tmp_path / "build"
    put_set(build, "h1c", variant(1), 11)
    put_set(build, "h1b", variant(2), 12)
    err, _ = install_set(card, build, "h1b")
    assert err is None
    assert install.FolderTarget(card).read("/luma/sysmodules/rosalina.cxi") == variant(2)
    err, _ = install_set(card, build, "h1c")
    assert err is None
    assert install.FolderTarget(card).read("/luma/sysmodules/rosalina.cxi") == variant(1)


def test_b2_h1b_and_h1b_sense_are_told_apart(tmp_path, card):
    build = tmp_path / "build"
    put_set(build, "h1b", variant(1), 21)
    put_set(build, "h1b-sense", variant(2), 22)
    assert install_set(card, build, "h1b-sense")[0] is None
    held = check._card_set(build, hashlib.sha256(variant(2)).hexdigest())
    assert held == "h1b-sense"
    out = io.StringIO()
    ok = check.card_report(install.FolderTarget(card), out, build, "h1b")
    assert not ok and "DIFFERS from set h1b" in out.getvalue()
    assert "the card holds set h1b-sense" in out.getvalue() and "the sitting wants h1b" in out.getvalue()


def test_install_refuses_a_manifest_for_another_set(tmp_path, card):
    build = tmp_path / "build"
    put_set(build, "h1c", variant(1), 1)
    (build / "MANIFEST-debug-h1c.json").write_text(
        (build / "MANIFEST-debug-h1c.json").read_text().replace('"h1c"', '"h1b"'), encoding="utf-8")
    err, _ = install_set(card, build, "h1c")
    assert err == "this build is set h1b, the sitting wants h1c"
    assert list(card.rglob("*.cxi*")) == []


def test_install_refuses_a_missing_set(tmp_path, card):
    build = tmp_path / "build"
    put_set(build, "h1c", variant(1), 1)
    err, _ = install_set(card, build, "full")
    assert err is not None and err.startswith("no build for set full in build/")
    assert list(card.rglob("*.cxi*")) == []


def test_install_without_set_refuses_a_debug_manifest(tmp_path, card):
    from tests.rosalina.test_install import write_build

    build = write_build(tmp_path / "build")
    manifest = json.loads((build / "MANIFEST.json").read_text())
    (build / "MANIFEST.json").write_text(json.dumps({**manifest, "mode": "debug", "debug_set": "h1c"}))
    assert install_set(card, build, None)[0] == "this is debug set h1c: name it with --set h1c"
    (build / "MANIFEST.json").write_text(json.dumps({**manifest, "mode": "debug"}))
    assert install_set(card, build, None)[0] == "a debug build from before SZ-1: build it again"
    (build / "MANIFEST.json").write_text(json.dumps({**manifest, "mode": "release", "debug_set": "release"}))
    assert install_set(card, build, None)[0] is None


def test_install_set_with_drill_and_measure_only_are_refused(tmp_path, card):
    build = tmp_path / "build"
    put_set(build, "h1c", variant(1), 1)
    err, _ = install_set(card, build, "h1c", drill=True)
    assert err is not None and "--set and --drill" in err
    put_set(build, "full", variant(2), 2, measure_only=True)
    err, _ = install_set(card, build, "full")
    assert err is not None and "measure-only build; it is not installed" in err
    assert list(card.rglob("*.cxi*")) == []


def test_old_release_manifest_counts_as_set_release(tmp_path, card):
    build = tmp_path / "build"
    put_set(build, "release", variant(1), 3)
    manifest = json.loads((build / "MANIFEST-release.json").read_text())
    del manifest["debug_set"]
    (build / "MANIFEST-release.json").write_text(json.dumps(manifest))
    assert install_set(card, build, "release")[0] is None


def test_check_set_matches_differs_and_missing(tmp_path):
    build = tmp_path / "build"
    put_set(build, "h1c", variant(1), 5)
    card = healthy_card(tmp_path, variant(1))
    out = io.StringIO()
    assert check.card_report(install.FolderTarget(card), out, build, "h1c")
    assert "card matches set h1c (build 5)" in out.getvalue() and "the card holds set h1c" in out.getvalue()
    assert "the sitting wants" not in out.getvalue()
    module(card).write_bytes(variant(2))
    out = io.StringIO()
    assert not check.card_report(install.FolderTarget(card), out, build, "h1c")
    assert "DIFFERS from set h1c" in out.getvalue() and "the card's module matches no manifest" in out.getvalue()
    out = io.StringIO()
    assert not check.card_report(install.FolderTarget(card), out, build, "full")
    assert "no build for set full" in out.getvalue()


def test_check_without_set_keeps_the_old_wording_and_names_the_set(tmp_path):
    from tests.rosalina.test_install import write_build

    build = write_build(tmp_path / "build")
    card = healthy_card(tmp_path)
    out = io.StringIO()
    assert check.card_report(install.FolderTarget(card), out, build)
    assert "matches MANIFEST.json" in out.getvalue()


def test_cli_check_set_needs_a_card(capsys):
    assert cli.main(["rosalina", "check", "--set", "h1c"]) == 2
    assert "--set needs a card" in capsys.readouterr().err
