import pytest

from threeds_mcp import config


def test_paths_follow_the_environment(isolated_env):
    assert config.config_dir() == isolated_env / "cfg"
    assert config.state_dir() == isolated_env / "st"
    assert config.guard_socket_path() == isolated_env / "st" / "g.sock"


def test_defaults_when_unset(monkeypatch, isolated_env):
    for name in (config.ENV_CONFIG_DIR, config.ENV_STATE_DIR, config.ENV_GUARD_SOCK):
        monkeypatch.delenv(name)
    home = isolated_env / "home"
    assert config.config_dir() == home / ".config" / "3ds-mcp"
    assert config.state_dir() == home / ".local" / "state" / "3ds-mcp"
    assert config.guard_socket_path() == home / ".local" / "state" / "3ds-mcp" / "guard.sock"


def test_console_toml_round_trip():
    cfg = config.ConsoleConfig("127.0.0.1", 'L+"Y"', "deny\\list.txt")
    path = config.write_console_config(cfg)
    assert config.read_console_config(path) == cfg
    assert config.resolve_host(None) == "127.0.0.1"
    assert config.resolve_host("127.0.0.1") == "127.0.0.1"


def test_bad_config():
    with pytest.raises(config.ConfigError):
        config.read_console_config()  # missing
    with pytest.raises(config.ConfigError):
        config.write_console_config(config.ConsoleConfig("not-an-ip"))
    path = config.console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("host = [", encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.read_console_config()
    path.write_text('combo = "L+Y"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.read_console_config()


def test_ir_port(monkeypatch):
    assert config.ir_port() == 4950
    monkeypatch.setenv(config.ENV_IR_PORT, "5000")
    assert config.ir_port("127.0.0.1") == 5000
    monkeypatch.setenv(config.ENV_IR_PORT, "x")
    with pytest.raises(config.ConfigError):
        config.ir_port("127.0.0.1")


def test_ftp_login_from_env_then_console_toml_then_none(monkeypatch):
    assert config.read_ftp_login() is None
    config.console_toml_path().write_text('[ftp]\nuser = "u"\npassword = "p"\n', encoding="utf-8")
    assert config.read_ftp_login() == ("u", "p")
    monkeypatch.setenv(config.ENV_FTP_USER, "eu")
    monkeypatch.setenv(config.ENV_FTP_PASS, "ep")
    assert config.read_ftp_login() == ("eu", "ep")


def test_ftp_login_half_env_or_bad_table_is_a_config_error_without_the_secret(monkeypatch):
    monkeypatch.setenv(config.ENV_FTP_USER, "eu")
    with pytest.raises(config.ConfigError, match="both"):
        config.read_ftp_login()
    monkeypatch.delenv(config.ENV_FTP_USER)
    config.console_toml_path().write_text('[ftp]\nuser = "u"\npassword = 5\n', encoding="utf-8")
    with pytest.raises(config.ConfigError) as caught:
        config.read_ftp_login()
    assert "5" not in str(caught.value).replace("[ftp]", "")


FTP_FILE = (
    '# my console\nhost = "127.0.0.1"\nfavourite = 7\nnote = "keep"\n\n'
    '[ftp]\nuser = "guy"\npassword = "s3cret-pw"\n\n[extra]\nflag = true\nnames = ["a", "b"]\n'
)


def _seed(text: str):
    path = config.console_toml_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_setup_host_keeps_the_ftp_table():
    from threeds_mcp.cli import main

    path = _seed(FTP_FILE)
    assert main(["setup", "--host", "127.0.0.2"]) == 0
    import tomllib
    data = tomllib.loads(path.read_text(encoding="utf-8"))
    assert data["ftp"] == {"user": "guy", "password": "s3cret-pw"}
    assert data["extra"] == {"flag": True, "names": ["a", "b"]}
    assert data["host"] == "127.0.0.2"
    assert config.read_ftp_login(path) == ("guy", "s3cret-pw")
    assert path.stat().st_mode & 0o777 == 0o600


def test_unknown_keys_and_comments_survive():
    from threeds_mcp.cli import main

    path = _seed(FTP_FILE)
    assert main(["setup", "--tools", "all"]) == 0
    text = path.read_text(encoding="utf-8")
    assert "# my console\n" in text and "favourite = 7\n" in text and 'note = "keep"\n' in text
    assert text.index('tools = "all"') < text.index("[ftp]")  # new managed key lands in the top-level region
    assert text.endswith('[extra]\nflag = true\nnames = ["a", "b"]\n')


def test_fresh_file_is_0600():
    path = config.write_console_config(config.ConsoleConfig("127.0.0.1"))
    assert path.stat().st_mode & 0o777 == 0o600


def test_ftp_table_forces_0600():
    path = _seed(FTP_FILE)
    path.chmod(0o644)
    config.write_console_config(config.ConsoleConfig("127.0.0.2"))
    assert path.stat().st_mode & 0o777 == 0o600


def test_failed_write_leaves_old_file_intact(monkeypatch):
    path = _seed(FTP_FILE)

    def boom(*args, **kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(config.os, "replace", boom)
    with pytest.raises(OSError):
        config.write_console_config(config.ConsoleConfig("127.0.0.2"))
    assert path.read_text(encoding="utf-8") == FTP_FILE
    assert [p.name for p in path.parent.iterdir()] == ["console.toml"]  # no temp file left


def test_error_path_names_no_secret():
    path = _seed('host = [\n[ftp]\nuser = "guy"\npassword = "s3cret-pw"\n')
    before = path.read_text(encoding="utf-8")
    with pytest.raises(config.ConfigError) as info:
        config.write_console_config(config.ConsoleConfig("127.0.0.2"))
    assert "s3cret-pw" not in str(info.value) and "guy" not in str(info.value)
    assert path.read_text(encoding="utf-8") == before


def test_recipe_dirs_round_trip_type_check_and_dumps():
    cfg = config.ConsoleConfig("127.0.0.1", recipe_dirs=("/srv/a b", 'q"x'))
    assert "recipe_dirs = [" in config.dumps(cfg)
    path = config.write_console_config(cfg)
    assert config.read_console_config(path).recipe_dirs == ("/srv/a b", 'q"x')
    assert "recipe_dirs" not in config.dumps(config.ConsoleConfig("127.0.0.1"))
    path.write_text('host = "127.0.0.1"\nrecipe_dirs = "x"\n', encoding="utf-8")
    with pytest.raises(config.ConfigError):
        config.read_console_config(path)


# ---- CLOSE-SWITCH part B: the ``app_close`` key (off unless ``true``; never raises; no path and no value in a note) ----
@pytest.mark.parametrize(
    ("text", "want"),
    [
        (None, (False, "")),
        ('host = "127.0.0.1"\n', (False, "")),
        ("app_close = true\n", (True, "")),
        ("app_close = false\n", (False, "")),
        ("app_close = 1\n", (False, config.APP_CLOSE_NOT_BOOL_NOTE)),
        ('app_close = "yes"\n', (False, config.APP_CLOSE_NOT_BOOL_NOTE)),
        ("app_close = [\n", (False, config.APP_CLOSE_UNREADABLE_NOTE)),
    ],
)
def test_read_app_close_gives_the_value_or_off_with_a_note(isolated_env, text, want):
    if text is not None:
        _seed(text)
    assert config.read_app_close() == want
    assert str(isolated_env) not in want[1] and "yes" not in want[1]  # the note names neither the path nor the value


def test_read_app_close_of_an_unreadable_file_is_off_with_a_note(isolated_env):
    path = _seed("app_close = true\n")
    path.write_bytes(b"app_close = \xff\xfe\n")  # not UTF-8: the file cannot be read as text
    assert config.read_app_close() == (False, config.APP_CLOSE_UNREADABLE_NOTE)


def test_setup_host_keeps_an_app_close_line_and_no_writer_manages_the_key():
    from threeds_mcp.cli import main

    path = _seed('host = "127.0.0.1"\napp_close = true\n')
    assert main(["setup", "--host", "127.0.0.2"]) == 0
    text = path.read_text(encoding="utf-8")
    assert "app_close = true\n" in text and 'host = "127.0.0.2"' in text
    assert config.read_app_close() == (True, "")
    assert "app_close" not in config.MANAGED_KEYS and not hasattr(config.ConsoleConfig("127.0.0.1"), "app_close")
