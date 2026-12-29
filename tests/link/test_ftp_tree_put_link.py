"""``n3ds_tree_put`` over the link with the words it got from FULL-FTP-PLAN 4.2 and 4.8: one file, ``replace`` (default ``no``), a
refused folder that names the FTP road; and the one caller that must go on replacing over the link."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.link.test_m6c import rig_for, wait_for_job  # noqa: F401 - rig_for is the fixture of test_m6c's rig
from threeds_mcp.files import treejob
from threeds_mcp.link.client import ResultKind

pytestmark = pytest.mark.anyio


@pytest.fixture(autouse=True)
def fit(monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])  # the C fake console reports no battery and no arming


def on_card(t, path: str, data: bytes | None = None) -> bool:
    """True when ``path`` holds ``data`` (None: is not there)."""
    ops = t.ops()
    try:
        found = ops.stat(path)
        if data is None:
            return found.code == "not_found"
        return found.kind is ResultKind.OK and found.value.size == len(data)
    finally:
        ops.link.close()


async def test_one_file_goes_over_the_link_and_replace_is_no_until_said(rig_for, tmp_path):
    t = rig_for()
    source = tmp_path / "one.bin"
    source.write_bytes(b"1" * 40)
    text = await t.text("n3ds_tree_put", local=str(source), path="/3ds-mcp/one")
    assert text.startswith("OK") and '"route": "link"' in text, text
    wait_for_job(t.jobs.get(None))
    assert on_card(t, "/3ds-mcp/one/one.bin", b"1" * 40)
    source.write_bytes(b"2" * 50)
    refused = await t.text("n3ds_tree_put", local=str(source), path="/3ds-mcp/one")
    assert refused.startswith("REFUSED bad_argument") and "exists" in refused and on_card(t, "/3ds-mcp/one/one.bin", b"1" * 40), refused
    text = await t.text("n3ds_tree_put", local=str(source), path="/3ds-mcp/one", replace="yes")
    assert text.startswith("OK"), text
    wait_for_job(t.jobs.get(None))
    assert on_card(t, "/3ds-mcp/one/one.bin", b"2" * 50)


async def test_a_low_battery_on_the_link_road_is_named_as_such(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: ["battery_low: 30 % and not charging (needs 50 % or the charger)"])
    t = rig_for()
    source = tmp_path / "one.bin"
    source.write_bytes(b"1")
    text = await t.text("n3ds_tree_put", local=str(source), path="/3ds-mcp/one")
    assert text.startswith("REFUSED battery_low") and t.jobs.get(None) is None, text


async def test_a_folder_the_link_refuses_for_want_of_a_grant_names_the_ftp_road(rig_for, tmp_path):
    t = rig_for()
    source = tmp_path / "one.bin"
    source.write_bytes(b"1")
    text = await t.text("n3ds_tree_put", local=str(source), path="/roms/new")
    assert text.startswith("REFUSED") and "not_granted" in text and 'route="ftp"' in text, text


async def test_reset_to_copies_over_the_link_and_replaces() -> None:
    from threeds_mcp.server.wiring import _reset_deps

    seen: list[tuple] = []

    async def tree_put(session, local, path, **words):
        seen.append((local, path, words))

    grants = SimpleNamespace(folders=())
    spec = SimpleNamespace(name="n3ds_tree_put", fn=tree_put)
    deps = _reset_deps([spec], SimpleNamespace(), SimpleNamespace(), grants, SimpleNamespace(), SimpleNamespace())  # type: ignore[arg-type]
    await deps.tree_put(None, "/mac/folder", "/3ds/demo")
    assert seen == [("/mac/folder", "/3ds/demo", {"route": "link", "replace": "yes"})]
