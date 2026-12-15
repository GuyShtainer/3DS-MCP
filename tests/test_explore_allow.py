"""``explore.allow.check_app`` (B2 plan section 0 night decision, section 5): v1 admits the test app only."""

from __future__ import annotations

import pytest

from tests.recipe_rf_support import make_manifest, shipped_manifest
from threeds_mcp.explore.allow import HOME_MENU, check_app
from threeds_mcp.screens.image import Pixels, Region
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.server.results import Reason, Refused

FAKE_ID = "000400000F3DE7E0"  # tools/r14_fake_ids.txt: a made-up id


def store_with_home_menu(tmp_path):
    store = TemplateStore(tmp_path / "templates")
    store.save(HOME_MENU, "top", Region(0, 0, 4, 4), Pixels(4, 4, bytes(4 * 4 * 3)))
    return store


def refusal(**kw):
    with pytest.raises(Refused) as info:
        check_app(**kw)
    assert info.value.reason is Reason.BAD_ARGUMENT
    return info.value.text


def test_the_test_app_is_admitted(tmp_path):
    manifest = shipped_manifest()
    assert manifest.save_size == 0 and manifest.kill_safe  # the shipped manifest is what the rule reads
    check_app(manifest, store_with_home_menu(tmp_path), console=True)
    check_app(manifest, TemplateStore(tmp_path / "none"), console=False)


def test_a_save_or_not_kill_safe_manifest_is_refused(tmp_path):
    store = store_with_home_menu(tmp_path)
    with_save = make_manifest(kill_safe=True, save_size=131072)
    assert "save" in refusal(manifest=with_save, store=store, console=True)
    not_safe = make_manifest(kill_safe=False)
    assert "kill_safe" in refusal(manifest=not_safe, store=store, console=False)
    other = make_manifest(title_id=FAKE_ID, kill_safe=True)  # same flags, another title: not the test app
    assert "test app" in refusal(manifest=other, store=store, console=True)


def test_a_system_category_id_is_refused(tmp_path):
    store = store_with_home_menu(tmp_path)
    for category in (0x0010, 0x0030, 0x0130, 0x8000):  # system, applet, module and DSiWare category words
        title_id = format((0x0004 << 48) | (category << 32) | 0x00020000, "016X")  # built, never spelled out
        text = refusal(manifest=make_manifest(title_id=title_id, kill_safe=True), store=store, console=True)
        assert "category" in text


def test_console_refused_without_home_menu_template(tmp_path):
    text = refusal(manifest=make_manifest(kill_safe=True), store=TemplateStore(tmp_path / "empty"), console=True)
    assert HOME_MENU in text


def test_emulator_needs_no_template(tmp_path):
    check_app(make_manifest(kill_safe=True), TemplateStore(tmp_path / "empty"), console=False)
