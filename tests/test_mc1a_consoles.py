"""MC-1a (MULTI-CONSOLE 2.1): console ids, per-id files, keys, FTP login, grant log, the set's audit, the union denylist and
stray state. Hosts are 192.0.2.x (documentation range); keys are made-up bytes."""

from __future__ import annotations

import json
import os
import stat

import pytest

from threeds_mcp import config, consoles
from threeds_mcp.files.grants import GrantLog
from threeds_mcp.server.fixlines import MC_FIX_LINES, with_fix_line
from threeds_mcp.server.results import Reason, ResultClass, failed

KEY_A = bytes(range(32))
KEY_B = bytes(range(1, 33))


def make_console(console_id: str, host: str, key: bytes | None = KEY_A, extra: str = "") -> None:
    path = config.console_toml_path(console_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'host = "{host}"\n{extra}', encoding="utf-8")
    if key is not None:
        config.store_rosalina_key(key, console_id)


# ------------------------------------------------------------------------------------------------ ids and paths
def _message() -> config.ConfigError:
    with pytest.raises(config.ConfigError) as caught:
        config.validate_console_id("!")
    return caught.value


@pytest.mark.parametrize("bad", ["", "N1", "1n", "n", "n123456789", "my-3ds", "n1/../x", "n 1", "ä1"])
def test_a_bad_id_is_refused_without_echoing_it(bad):
    with pytest.raises(config.ConfigError) as caught:
        config.validate_console_id(bad)
    assert str(caught.value) == str(_message())  # one fixed message: the value is never echoed


@pytest.mark.parametrize("good", ["n1", "n2", "o1", "o4", "ab", "a1234567"])
def test_a_good_id_passes(good):
    assert config.validate_console_id(good) == good


def test_n1_keeps_todays_paths_byte_for_byte(isolated_env):
    assert config.console_toml_path() == isolated_env / "cfg" / "console.toml"
    assert config.console_toml_path("n1") == isolated_env / "cfg" / "console.toml"
    assert config.rosalina_key_path() == isolated_env / "cfg" / "rosalina-key.bin"
    assert config.console_state_dir("n1") == isolated_env / "st"
    assert config.console_config_dir() == config.config_dir()


def test_another_id_gets_its_own_folders(isolated_env):
    assert config.console_toml_path("n2") == isolated_env / "cfg" / "consoles" / "n2" / "console.toml"
    assert config.rosalina_key_path("n2") == isolated_env / "cfg" / "consoles" / "n2" / "rosalina-key.bin"
    assert config.console_state_dir("n2") == isolated_env / "st" / "consoles" / "n2"


def test_each_id_keeps_its_own_host_and_key():
    make_console("n1", "192.0.2.11", KEY_A)
    make_console("n2", "192.0.2.12", KEY_B)
    assert config.read_console_config().host == "192.0.2.11"
    assert config.read_console_config(console_id="n2").host == "192.0.2.12"
    assert config.resolve_host(None, "n2") == "192.0.2.12"
    assert config.read_rosalina_key() == KEY_A
    assert config.read_rosalina_key("n2") == KEY_B
    path = config.rosalina_key_path("n2")
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_a_stored_key_is_not_replaced_unless_asked():
    make_console("n2", "192.0.2.12", KEY_A)
    with pytest.raises(config.ConfigError, match="never replaced"):
        config.store_rosalina_key(KEY_B, "n2")
    config.store_rosalina_key(KEY_B, "n2", replace=True)
    assert config.read_rosalina_key("n2") == KEY_B


def test_the_ftp_login_is_per_id(monkeypatch):
    make_console("n1", "192.0.2.11", extra='[ftp]\nuser = "one"\npassword = "pw1"\n')
    make_console("n2", "192.0.2.12", KEY_B, extra='[ftp]\nuser = "two"\npassword = "pw2"\n')
    make_console("n3", "192.0.2.13", config_key := bytes(range(2, 34)))
    assert config.read_ftp_login() == ("one", "pw1")
    assert config.read_ftp_login(console_id="n2") == ("two", "pw2")
    assert config.read_ftp_login(console_id="n3") is None
    assert config_key
    monkeypatch.setenv(config.ENV_FTP_USER, "env")
    monkeypatch.setenv(config.ENV_FTP_PASS, "envpw")
    assert config.read_ftp_login() == ("env", "envpw")  # today's n1 behaviour
    assert config.read_ftp_login(console_id="n2") == ("two", "pw2")  # a global login never reaches another console


def test_the_grant_log_is_per_id(isolated_env):
    GrantLog.for_console("n1").append("grant", "/a", "words", "ok")
    GrantLog.for_console("n2").append("grant", "/b", "words", "ok")
    assert (isolated_env / "cfg" / "grants.log").exists()
    second = isolated_env / "cfg" / "consoles" / "n2" / "grants.log"
    assert json.loads(second.read_text())["folder"] == "/b"
    assert "/b" not in (isolated_env / "cfg" / "grants.log").read_text()
    assert stat.S_IMODE(second.stat().st_mode) == 0o600
    with pytest.raises(config.ConfigError):
        GrantLog.for_console("../x")


# ------------------------------------------------------------------------------------------------ the set
def test_one_console_is_enabled_only_with_host_and_key():
    make_console("n1", "192.0.2.11", None)
    assert consoles.configured_ids() == ["n1"] and consoles.enabled_ids() == []
    config.store_rosalina_key(KEY_A, "n1")
    assert consoles.enabled_ids() == ["n1"]
    make_console("n2", "192.0.2.12", KEY_B, extra="enabled = false\n")
    assert consoles.configured_ids() == ["n1", "n2"] and consoles.enabled_ids() == ["n1"]


def test_a_shared_key_is_refused_at_store_naming_both_ids():
    make_console("n1", "192.0.2.11", KEY_A)
    with pytest.raises(config.KeyShared) as caught:
        config.store_rosalina_key(KEY_A, "n2")
    assert caught.value.ids == ("n2", "n1") and KEY_A.hex() not in str(caught.value)
    assert not config.rosalina_key_path("n2").exists()


def test_key_shared_at_start_leaves_both_ids_without_a_slot():
    make_console("n1", "192.0.2.11", KEY_A)
    make_console("n2", "192.0.2.12", KEY_B)
    make_console("n3", "192.0.2.13", bytes(range(5, 37)))
    config.rosalina_key_path("n2").write_bytes(KEY_A)  # a hand edit slipped past the store
    result = consoles.audit()
    assert result.slots == ("n3",)
    assert [(p.reason, p.ids) for p in result.problems] == [(Reason.KEY_SHARED, ("n1", "n2"))]
    assert KEY_A.hex() not in repr(result)


def test_two_enabled_ids_on_one_host_get_no_slot_and_the_text_has_no_host():
    make_console("n1", "192.0.2.11", KEY_A)
    make_console("n2", "192.0.2.11", KEY_B)
    make_console("o1", "192.0.2.21", bytes(range(7, 39)))
    result = consoles.audit()
    assert result.slots == ("o1",)
    assert [(p.reason, p.ids) for p in result.problems] == [(Reason.CONSOLE_HOST_DUPLICATE, ("n1", "n2"))]
    assert "192.0.2" not in " ".join(p.text for p in result.problems)


def test_a_disabled_duplicate_is_not_a_problem():
    make_console("n1", "192.0.2.11", KEY_A)
    make_console("n2", "192.0.2.11", KEY_B, extra="enabled = false\n")
    assert consoles.audit() == consoles.Audit(("n1",), ())


def test_saving_a_taken_host_is_refused_naming_the_other_id():
    make_console("n1", "192.0.2.11", KEY_A)
    with pytest.raises(config.ConfigError, match="n1") as caught:
        consoles.check_host_free("n2", "192.0.2.11")
    assert "192.0.2.11" not in str(caught.value)
    consoles.check_host_free("n1", "192.0.2.11")  # its own address is fine
    consoles.check_host_free("n2", "192.0.2.99")


def test_the_new_reasons_exist_with_fix_lines_for_failed_only():
    assert Reason.KEY_SHARED.value == "key_shared" and Reason.CONSOLE_HOST_DUPLICATE.value == "console_host_duplicate"
    for reason in (Reason.KEY_SHARED, Reason.CONSOLE_HOST_DUPLICATE):
        line, kinds = MC_FIX_LINES[reason]
        assert kinds == {ResultClass.FAILED} and len(line) <= 160
        assert failed(reason, "x").text.endswith(line)
        assert with_fix_line(reason, "x", ResultClass.UNKNOWN) == "x"


# ------------------------------------------------------------------------------------------------ the union denylist
def test_the_denylist_is_the_union_with_n1_first_and_never_narrower():
    make_console("n1", "192.0.2.11", KEY_A, extra='denylist = "alpha, beta"\n')
    make_console("n2", "192.0.2.12", KEY_B, extra='denylist = "beta gamma"\n')
    make_console("n3", "192.0.2.13", bytes(range(9, 41)), extra='denylist = ""\n')
    assert consoles.union_denylist() == "alpha,beta,gamma"
    make_console("n2", "192.0.2.12", KEY_B, extra='denylist = ""\n')  # n2 widening nothing, narrowing nothing
    assert set(consoles.union_denylist().split(",")) >= {"alpha", "beta"}


def test_an_unreadable_console_file_adds_nothing_to_the_union():
    make_console("n1", "192.0.2.11", KEY_A, extra='denylist = "alpha"\n')
    make_console("n2", "192.0.2.12", KEY_B)
    config.console_toml_path("n2").write_text("host = [", encoding="utf-8")
    assert consoles.union_denylist() == "alpha"


# ------------------------------------------------------------------------------------------------ stray folders
def put_state(console_id: str, name: str, text: str) -> None:
    folder = config.console_state_dir(console_id)
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text, encoding="utf-8")


def test_a_radio_off_record_of_an_unknown_id_is_a_stray_latch_that_blocks_enabling():
    make_console("n1", "192.0.2.11", KEY_A)
    put_state("o3", "radio-off.json", json.dumps({"until": 1.0}))
    strays = consoles.stray_latches()
    assert [(r.console_id, r.name) for r in strays] == [("o3", "radio-off.json")]
    assert consoles.enable_blocked_by("o3") and not consoles.enable_blocked_by("n1")


@pytest.mark.parametrize("name", ["latch.json", "latch-pending.json", "release-pending.json", "radio-off.json.bad"])
def test_every_record_kind_is_read_for_a_disabled_id(name):
    make_console("n2", "192.0.2.12", KEY_B, extra="enabled = false\n")
    put_state("n2", name, json.dumps({"reason": "was left"}))
    found = consoles.stray_latches()
    assert [(r.console_id, r.name, r.reason) for r in found] == [("n2", name, "was left")]


def test_an_empty_ledger_is_not_a_latch_but_a_counted_one_is():
    put_state("o2", "unknown-pending.json", json.dumps({"count": 0}))
    assert consoles.stray_latches() == []
    put_state("o2", "unknown-pending.json", json.dumps({"count": 2}))
    assert [r.reason for r in consoles.stray_latches()] == ["2 unresolved UNKNOWN call(s)"]


def test_a_file_that_does_not_parse_fails_closed():
    put_state("o2", "radio-off.json", "{not json")
    put_state("o2", "unknown-pending.json", '{"count": "many"}')
    assert {(r.name, r.reason) for r in consoles.stray_latches()} == {
        ("radio-off.json", consoles.UNREADABLE), ("unknown-pending.json", consoles.UNREADABLE)}


def test_an_enabled_ids_records_are_read_but_are_not_strays():
    make_console("n2", "192.0.2.12", KEY_B)
    put_state("n2", "latch.json", json.dumps({"reason": "x"}))
    assert [r.console_id for r in consoles.scan_state()] == ["n2"]
    assert consoles.stray_latches() == []


def test_group_files_are_read_and_a_bad_one_is_latched():
    groups = config.state_dir() / "groups"
    groups.mkdir()
    (groups / "g1.json").write_text("not json", encoding="utf-8")
    (groups / "g2.json").write_text(json.dumps({"reason": "open"}), encoding="utf-8")
    found = {r.name: (r.console_id, r.latched, r.reason) for r in consoles.scan_state()}
    assert found == {"g1.json": (None, True, consoles.UNREADABLE), "g2.json": (None, True, "open")}


def test_state_folders_that_are_not_ids_are_ignored(isolated_env):
    (isolated_env / "st" / "consoles" / "My Console").mkdir(parents=True)
    ((isolated_env / "st" / "consoles" / "My Console") / "latch.json").write_text("{}")
    assert consoles.scan_state() == [] and os.listdir(isolated_env / "st" / "consoles")
