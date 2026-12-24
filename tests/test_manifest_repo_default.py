"""C1-A2 (bug 7): the test app's build is found from the server's own checkout when its manifest names no ``repo``."""

from __future__ import annotations

import hashlib
import json
import tomllib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.cia import sd_title
from tests.kit6_support import BUILD_ID, fake_git, kit_elf
from threeds_mcp.gdb.debugview import DebugSource
from threeds_mcp.manifests.registry import CrashSymbols
from threeds_mcp.server.results import Reason, Refused, Unknown
from threeds_mcp.testapp import TEST_APP_TITLE_ID, source_folder

pytestmark = pytest.mark.anyio


def source(root: Path, title_id: str, *, record: bool = True, checkout: bool = True) -> DebugSource:
    elf = kit_elf()
    (root / "app.elf").write_bytes(elf)
    if record:
        doc = {"commit": "abc1234def", "dirty": False, "build_id": BUILD_ID, "sha256": "0" * 64, "elf": "app.elf",
               "elf_sha256": hashlib.sha256(elf).hexdigest()}
        (root / "build-record.json").write_text(json.dumps(doc), encoding="utf-8")
    symbols = CrashSymbols("0MCPTEST", "g_build_id", BUILD_ID, lambda: elf)
    return DebugSource(lambda _n: SimpleNamespace(title_id=title_id), lambda _t: symbols, lambda: root / "config", git=fake_git,
                       checkout=(lambda: root) if checkout else None)


async def test_the_test_app_with_no_repo_is_vetted_from_the_checkout(tmp_path: Path) -> None:
    assert (await source(tmp_path, TEST_APP_TITLE_ID).vetted("0MCPTEST")).build_id == BUILD_ID


async def test_another_title_with_no_repo_is_c10(tmp_path: Path) -> None:
    with pytest.raises(Refused) as caught:
        await source(tmp_path, TEST_APP_TITLE_ID[:-3] + "abc").vetted("x")
    assert caught.value.reason is Reason.C10_UNTRACKED


async def test_no_record_at_the_checkout_is_c10(tmp_path: Path) -> None:
    with pytest.raises(Refused) as caught:
        await source(tmp_path, TEST_APP_TITLE_ID, record=False).vetted("0MCPTEST")
    assert caught.value.reason is Reason.C10_UNTRACKED


async def test_no_default_checkout_keeps_the_refusal(tmp_path: Path) -> None:
    with pytest.raises(Refused) as caught:
        await source(tmp_path, TEST_APP_TITLE_ID, checkout=False).vetted("0MCPTEST")
    assert caught.value.reason is Reason.C10_UNTRACKED


def test_the_shipped_test_app_recipe_has_no_repo_key() -> None:
    doc = tomllib.loads((Path(__file__).parents[1] / "recipes" / "testapp" / "app.toml").read_text(encoding="utf-8"))
    assert "repo" not in doc and "repo" not in doc.get("break_at", {})


async def test_an_unknown_from_the_boot_read_is_never_turned_into_a_refusal(tmp_path: Path) -> None:
    """C1-E 7: ``Unknown`` keeps its latch meaning; only the other errors of the boot read become elf_mismatch."""

    async def boom(_name: str) -> None:
        raise Unknown(Reason.INTERNAL, "the boot read is of unknown outcome")

    view = DebugSource(lambda _n: SimpleNamespace(title_id=TEST_APP_TITLE_ID), lambda _t: None, lambda: tmp_path / "config", load_boot=boom)
    with pytest.raises(Unknown):
        await view.vetted("0MCPTEST")


@pytest.mark.parametrize("empty", ["", None])
def test_r1_the_source_folder_of_the_test_app_is_the_checkout_unless_it_names_one(tmp_path: Path, empty: str | None) -> None:
    """UN-FC2 R1. Red when the title id is not compared (another title would get the checkout)."""
    here = lambda: tmp_path  # noqa: E731
    assert source_folder(TEST_APP_TITLE_ID, empty, checkout=here) == str(tmp_path)
    assert source_folder(TEST_APP_TITLE_ID, "/made/up", checkout=here) == "/made/up"
    assert source_folder(f"{sd_title(1):016X}", empty, checkout=here) == empty
