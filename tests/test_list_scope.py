"""HF-L1: what ``ls`` may list. Scope ``read`` / ``roots`` / ``all``; the never-list set always wins; ``can_read`` is unchanged."""

from __future__ import annotations

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeVFileStub, build_sdfiles, open_run
from tests.link.test_m6b_fix import COMMANDS, Tools, console_with
from tests.link.test_routing import anyio_backend, det, make  # noqa: F401 - fixtures
from threeds_mcp.config import DEFAULT_LIST_ROOTS, dumps, read_console_config, write_console_config, ConsoleConfig, console_toml_path
from threeds_mcp.files.paths import PathError, canonical
from threeds_mcp.files.service import _default_list_settings
from threeds_mcp.files.policy import KIT_INBOX, KIT_STATE, PROBE_ROOT, ListSettings, Policy
from threeds_mcp.server.facade import Manifest


def policy(scope: str, roots=DEFAULT_LIST_ROOTS, manifests=()) -> Policy:
    return Policy(lambda: list(manifests), lambda: [], lambda: [], list_settings=lambda: ListSettings(scope, tuple(roots)))


def test_roots_scope_lists_the_roots():  # T1
    p = policy("roots")
    assert all(p.can_list(x) for x in ("sdmc:/3ds", "sdmc:/cias", "sdmc:/3ds/app", "sdmc:/3ds-mcp"))
    assert not p.can_list("sdmc:/other")


@pytest.mark.parametrize("raw", [
    "sdmc:/LUMA/MCP", "sdmc:/luma//mcp", "sdmc:/luma/mcp/", "sdmc:/Luma/Titles", "sdmc:/Nintendo 3DS",
    "sdmc:/3ds/x/saves", "sdmc:/3ds/x/Extdata/y", KIT_INBOX, KIT_STATE, f"{PROBE_ROOT}/a", "sdmc:/3ds/game.3dsx", "sdmc:/cias/game.cia",
])
@pytest.mark.parametrize("scope", ["roots", "all"])
def test_the_never_list_wins_on_every_spelling(scope, raw):  # T2
    assert not policy(scope).can_list(raw)
    try:
        assert not policy(scope).can_list(canonical(raw, allow_trailing_slash=True))
    except PathError:
        pass  # a spelling the path layer refuses never reaches can_list


def test_scope_read_is_todays_rule():  # T3
    manifest = Manifest("demo", "000400000F3DE7AA", "demo", saves=("sdmc:/3ds/myapp/saves/",))
    p = Policy(lambda: [manifest], lambda: [], lambda: [])
    assert p.can_list("sdmc:/3ds/myapp/saves") and not p.can_list("sdmc:/3ds")
    assert not policy("read", manifests=[manifest]).can_list("sdmc:/3ds")


def test_an_app_folders_saves_are_readable_not_listable():  # T4 (REV3 item 8)
    manifest = Manifest("demo", "000400000F3DE7AA", "demo", backup=("sdmc:/MyApp/saves/",))
    p = policy("read", manifests=[manifest])
    assert not p.can_list("sdmc:/MyApp/saves")
    assert p.can_read("sdmc:/MyApp/saves/a.sav")


def test_all_lists_the_card_root_never_luma():  # T5
    p = policy("all")
    assert p.can_list("sdmc:/") and p.can_list("sdmc:/anything") and not p.can_list("sdmc:/luma")
    assert not policy("roots").can_list("sdmc:/")


def test_a_card_root_or_never_list_root_is_ignored_with_a_note():
    p = policy("roots", roots=("sdmc:/", "sdmc:/luma", "sdmc:/3ds"))
    assert p.can_list("sdmc:/3ds/a") and not p.can_list("sdmc:/luma/x") and not p.can_list("sdmc:/other")
    assert any("list_roots" in n for n in p.ignored)


def _write(text: str) -> None:
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.mark.parametrize(("line", "key"), [('list_scope = "rots"', "list_scope"), ('list_roots = "sdmc:/3ds"', "list_roots"),
                                           ("list_roots = [1]", "list_roots"), ("list_scope = 3", "list_scope")])
def test_a_typo_in_either_key_never_raises_and_falls_back_to_read(isolated_env, line, key):  # T6
    _write(f'host = "127.0.0.1"\n{line}\n')
    config = read_console_config()
    assert config.list_scope == "read" and key in config.list_note


def test_defaults_and_good_values(isolated_env):
    _write('host = "127.0.0.1"\n')
    config = read_console_config()
    assert (config.list_scope, config.list_roots, config.list_note) == ("roots", DEFAULT_LIST_ROOTS, "")
    _write('host = "127.0.0.1"\nlist_scope = "all"\nlist_roots = ["sdmc:/x"]\n')
    config = read_console_config()
    assert (config.list_scope, config.list_roots, config.list_note) == ("all", ("sdmc:/x",), "")


@pytest.mark.anyio
async def test_the_settings_reach_the_stock_and_link_list(isolated_env, tmp_path, make):  # T7
    rig = make_rig(loaded(tmp_path / "cal", ""))
    open_run(rig, tmp_path / "run")
    stub = FakeVFileStub({})
    try:
        sd = build_sdfiles(rig, stub, list_settings=lambda: ListSettings("roots", DEFAULT_LIST_ROOTS))
        assert sd.policy.can_list("sdmc:/cias") and not sd.policy.can_list("sdmc:/luma/mcp")
        seen: list[int] = []
        t = Tools(console_with(make, [], seen), isolated_env, tmp_path, policy=sd.policy)
        text = await t.text("n3ds_ls", path="/LUMA/MCP")
        assert text.startswith("REFUSED") and "path_policy" in text, text
        assert not seen
    finally:
        stub.close()


def test_dumps_writes_no_list_key_and_setup_keeps_a_written_one(isolated_env):  # T8
    assert "list_" not in dumps(ConsoleConfig("127.0.0.1"))
    _write('host = "127.0.0.1"\nlist_scope = "all"   # mine\n')
    write_console_config(ConsoleConfig("127.0.0.2"))
    assert 'list_scope = "all"   # mine' in console_toml_path().read_text()


@pytest.mark.parametrize("write", [lambda p: p.write_bytes(b'host = "x"\nlist_scope = "all"\n\xff\xfe'), lambda p: p.mkdir()])
def test_a_config_that_is_not_utf8_or_cannot_be_read_falls_back(isolated_env, write):  # review L1
    from threeds_mcp.files.service import _default_read_paths  # noqa: PLC0415
    path = console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    write(path)
    assert _default_list_settings() == ListSettings("read", ()) and tuple(_default_read_paths()) == ()
