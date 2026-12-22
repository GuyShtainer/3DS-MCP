"""MC-1a: `rosalina install --console <id> [--new-key [--replace]]` (MULTI-CONSOLE 2.1: one key per console, the wrong-card
ask, the crash-safe write order of R2-N7). Folder cards only; keys are made-up bytes; no console."""

from __future__ import annotations

import io
import os
import stat
from types import SimpleNamespace

import pytest

from tests.rosalina.test_install import card, module, pinned_cap, write_build  # noqa: F401  (fixtures)
from threeds_mcp import config
from threeds_mcp.rosalina import install

KEY_N1 = b"1" * 32
KEY_N2 = b"2" * 32
CARD_KEY = "luma/mcp/key.bin"


@pytest.fixture
def build(tmp_path):
    return write_build(tmp_path / "build")


class Asker:
    """A scripted terminal: records the prompts, answers from a list."""

    def __init__(self, *answers):
        self.answers, self.prompts = list(answers), []

    def __call__(self, prompt):
        self.prompts.append(prompt)
        return self.answers.pop(0)


def put_card_key(card, key):
    (card / "luma" / "mcp").mkdir(parents=True, exist_ok=True)
    (card / "luma" / "mcp" / "key.bin").write_bytes(key)


def card_key(card):
    return (card / "luma" / "mcp" / "key.bin").read_bytes()


def run_new(target, build_dir, console_id="n2", *, replace=False, ask=None, tty=True, new_key=True):
    out, err = io.StringIO(), io.StringIO()
    try:
        install.install(target, build_dir, (), False, out, console_id=console_id, new_key=new_key, replace=replace,
                        ask=ask or Asker(), is_tty=tty)
        code = 0
    except install.InstallError as exc:
        err.write(str(exc))
        code = 1
    return code, out.getvalue(), err.getvalue()


# ---------------------------------------------------------------------------------------------- per-id keys
def test_install_for_n2_stores_the_key_under_n2_and_leaves_n1_alone(card, build):
    config.store_rosalina_key(KEY_N1)
    code, out, err = run_new(install.FolderTarget(card), build, new_key=False)
    assert (code, err) == (0, "")
    assert card_key(card) == config.read_rosalina_key("n2") and card_key(card) != KEY_N1
    assert config.read_rosalina_key() == KEY_N1
    assert stat.S_IMODE(config.rosalina_key_path("n2").stat().st_mode) == 0o600
    assert card_key(card).hex() not in out


def test_without_new_key_a_card_key_with_no_mac_key_is_an_error_for_that_id(card, build):
    put_card_key(card, b"K" * 32)
    code, _, err = run_new(install.FolderTarget(card), build, new_key=False)
    assert code == 1 and "n2" not in err and "Mac holds no key" in err and card_key(card) == b"K" * 32


def test_without_new_key_a_stored_key_is_never_replaced(card, build):
    config.store_rosalina_key(KEY_N2, "n2")
    put_card_key(card, b"K" * 32)
    code, out, _ = run_new(install.FolderTarget(card), build, new_key=False)
    assert code == 0 and card_key(card) == b"K" * 32 and config.read_rosalina_key("n2") == KEY_N2 and "never read" in out


def test_with_no_console_the_install_still_uses_n1_files_only(card, build, isolated_env):
    out, err = io.StringIO(), io.StringIO()
    install.install(install.FolderTarget(card), build, (), False, out)
    assert config.read_rosalina_key() == card_key(card)
    assert (isolated_env / "cfg" / "rosalina-key.bin").is_file()
    assert not (isolated_env / "cfg" / "consoles").exists()


# ---------------------------------------------------------------------------------------------- --new-key
def test_new_key_replaces_the_cards_key_and_stores_it_under_the_id(card, build):
    put_card_key(card, b"K" * 32)  # a card key nobody on this Mac holds
    code, out, err = run_new(install.FolderTarget(card), build)
    assert (code, err) == (0, "")
    assert card_key(card) != b"K" * 32 and card_key(card) == config.read_rosalina_key("n2")
    assert not (card / "luma" / "mcp" / "key.bin.new").exists()
    assert card_key(card).hex() not in out and "not shown" in out
    assert module(card).exists()


def test_the_card_holding_another_ids_key_asks_and_only_the_exact_id_goes_on(card, build):
    config.store_rosalina_key(KEY_N1)
    put_card_key(card, KEY_N1)
    ask = Asker("n2")
    code, _, err = run_new(install.FolderTarget(card), build, ask=ask)
    assert (code, err) == (0, "")
    assert ask.prompts == ["this card holds n1's key; type n2 to re-key it for n2: "]
    assert card_key(card) != KEY_N1 and config.read_rosalina_key() == KEY_N1 and config.read_rosalina_key("n2") == card_key(card)


@pytest.mark.parametrize("answer", ["", "n1", "N2", "yes", "n2 "[:-1] + "x"])
def test_a_wrong_answer_stops_with_nothing_changed(card, build, answer):
    config.store_rosalina_key(KEY_N1)
    put_card_key(card, KEY_N1)
    code, _, err = run_new(install.FolderTarget(card), build, ask=Asker(answer))
    assert code == 1 and "nothing was changed" in err
    assert card_key(card) == KEY_N1 and config.read_rosalina_key("n2") is None
    assert not module(card).exists()  # the card was not touched at all


def test_without_a_terminal_the_wrong_card_is_refused(card, build):
    config.store_rosalina_key(KEY_N1)
    put_card_key(card, KEY_N1)
    ask = Asker()
    code, _, err = run_new(install.FolderTarget(card), build, ask=ask, tty=False)
    assert code == 1 and "needs a terminal" in err and ask.prompts == []
    assert card_key(card) == KEY_N1 and config.read_rosalina_key("n2") is None and not module(card).exists()


def test_an_id_that_holds_a_key_needs_replace(card, build):
    config.store_rosalina_key(KEY_N2, "n2")
    code, _, err = run_new(install.FolderTarget(card), build)
    assert code == 1 and "--replace" in err and config.read_rosalina_key("n2") == KEY_N2 and not module(card).exists()


def test_replace_re_keys_after_a_typed_confirm_of_the_id(card, build):
    config.store_rosalina_key(KEY_N2, "n2")
    put_card_key(card, KEY_N2)
    ask = Asker("n2")
    code, _, err = run_new(install.FolderTarget(card), build, replace=True, ask=ask)
    assert (code, err) == (0, "")
    assert len(ask.prompts) == 1  # one ask, not two
    assert config.read_rosalina_key("n2") == card_key(card) != KEY_N2


def test_replace_without_a_terminal_or_with_a_wrong_word_changes_nothing(card, build):
    config.store_rosalina_key(KEY_N2, "n2")
    put_card_key(card, KEY_N2)
    assert run_new(install.FolderTarget(card), build, replace=True, tty=False)[0] == 1
    assert run_new(install.FolderTarget(card), build, replace=True, ask=Asker("n9"))[0] == 1
    assert card_key(card) == KEY_N2 and config.read_rosalina_key("n2") == KEY_N2


def test_replace_with_no_stored_key_is_refused(card, build):
    code, _, err = run_new(install.FolderTarget(card), build, replace=True)
    assert code == 1 and "nothing to replace" in err


def test_new_key_over_a_non_folder_target_is_refused(build):
    class Fake:
        def size(self, path):
            return None

        def listdir(self, path):
            return ["luma"]

    code, _, err = run_new(Fake(), build)
    assert code == 1 and "--sd" in err


def test_new_key_and_drill_do_not_go_together(card, build):
    out = io.StringIO()
    with pytest.raises(install.InstallError, match="drill"):
        install.install(install.FolderTarget(card), build, (), True, out, console_id="n2", new_key=True)


# ---------------------------------------------------------------------------------------------- the write order (R2-N7)
class Watch(install.FolderTarget):
    """Records the order of the card's steps and what the Mac held at the last one."""

    def __init__(self, root, console_id):
        super().__init__(root)
        self.log, self.console_id, self.mac_at_replace, self.fail_replace = [], console_id, None, False

    def write(self, path, data):
        if path.endswith("key.bin.new"):
            self.log.append("write-temp")
        super().write(path, data)

    def read(self, path):
        if path.endswith("key.bin.new"):
            self.log.append("read-temp")
        return super().read(path)

    def replace(self, source, destination):
        self.log.append("replace")
        self.mac_at_replace = config.read_rosalina_key(self.console_id)
        if self.fail_replace:
            raise install.TargetError("power cut")
        super().replace(source, destination)


def test_the_write_order_is_temp_then_read_back_then_mac_then_rename(card, build):
    target = Watch(card, "n2")
    put_card_key(card, b"K" * 32)
    assert run_new(target, build)[0] == 0
    assert target.log == ["write-temp", "read-temp", "replace"]
    assert target.mac_at_replace == card_key(card)  # the Mac already held the new key when the card swapped


def test_a_cut_before_the_swap_leaves_the_old_key_on_the_card_and_the_mac_as_it_was(card, build):
    config.store_rosalina_key(KEY_N2, "n2")
    put_card_key(card, KEY_N2)
    target = Watch(card, "n2")
    target.fail_replace = True
    code, _, err = run_new(target, build, replace=True, ask=Asker("n2"))
    assert code == 1 and "power cut" in err
    assert card_key(card) == KEY_N2 and config.read_rosalina_key("n2") == KEY_N2  # never neither, and the two still match
    assert (card / "luma" / "mcp" / "key.bin.new").exists()  # the leftover that the next run removes


def test_a_cut_on_a_first_key_removes_the_macs_new_key_again(card, build):
    put_card_key(card, b"K" * 32)
    target = Watch(card, "n2")
    target.fail_replace = True
    assert run_new(target, build)[0] == 1
    assert card_key(card) == b"K" * 32 and config.read_rosalina_key("n2") is None


def test_the_next_run_deletes_a_leftover_temp_file(card, build):
    put_card_key(card, b"K" * 32)
    (card / "luma" / "mcp" / "key.bin.new").write_bytes(b"old leftover")
    assert run_new(install.FolderTarget(card), build)[0] == 0
    assert not (card / "luma" / "mcp" / "key.bin.new").exists()


def test_a_failed_mac_store_leaves_the_card_key_and_removes_the_temp(card, build, monkeypatch):
    put_card_key(card, b"K" * 32)

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(config, "store_rosalina_key", broken)
    code, _, err = run_new(install.FolderTarget(card), build)
    assert code == 1 and "card's key is unchanged" in err
    assert card_key(card) == b"K" * 32 and not (card / "luma" / "mcp" / "key.bin.new").exists()


def test_a_fresh_key_equal_to_another_ids_key_is_refused_naming_both_ids(card, build, monkeypatch):
    config.store_rosalina_key(KEY_N1)
    put_card_key(card, b"K" * 32)
    monkeypatch.setattr(os, "urandom", lambda size: KEY_N1[:size])
    code, _, err = run_new(install.FolderTarget(card), build)
    assert code == 1 and "n2 and n1" in err and KEY_N1.decode() not in err
    assert card_key(card) == b"K" * 32 and config.read_rosalina_key("n2") is None


# ---------------------------------------------------------------------------------------------- the CLI entry
def args(**given):
    base = dict(sd=None, ftp=None, keep=[], drill=False, key_over_ftp=False, set_name=None, build_dir=None,
                console=None, new_key=False, replace=False)
    base.update(given)
    return SimpleNamespace(**base)


def test_run_install_needs_a_console_for_new_key_and_replace(card, build):
    for bad in (dict(new_key=True), dict(replace=True, new_key=True), dict(console="n2", replace=True)):
        out, err = io.StringIO(), io.StringIO()
        assert install.run_install(args(sd=str(card), build_dir=build, **bad), out, err) == 1, bad
        assert err.getvalue().startswith("3ds-mcp: rosalina install:")
    assert not (card / "luma" / "mcp").exists()


def test_run_install_refuses_new_key_over_ftp(build):
    err = io.StringIO()
    assert install.run_install(args(ftp="192.0.2.7:5000", console="n2", new_key=True, build_dir=build), io.StringIO(), err) == 1
    assert "--sd" in err.getvalue()


def test_run_install_refuses_a_bad_console_id_without_echoing_it(card, build):
    err = io.StringIO()
    assert install.run_install(args(sd=str(card), console="My3DS-hostname", build_dir=build), io.StringIO(), err) == 1
    assert "hostname" not in err.getvalue()


def test_the_ftp_login_comes_from_the_ids_own_console_toml(monkeypatch):
    config.console_toml_path("n2").parent.mkdir(parents=True)
    config.console_toml_path("n2").write_text('host = "192.0.2.12"\n[ftp]\nuser = "two"\npassword = "pw2"\n', encoding="utf-8")
    logins = []

    class FakeFtp:
        def connect(self, host, port, timeout):
            pass

        def login(self, *login):
            logins.append(login)

        def voidcmd(self, text):
            pass

    monkeypatch.setattr(install.ftplib, "FTP", FakeFtp)
    install._connect_ftp("192.0.2.12", 5000, "n2")
    install._connect_ftp("192.0.2.11", 5000)  # n1 has none: anonymous, as today
    assert logins == [("two", "pw2"), ()]
