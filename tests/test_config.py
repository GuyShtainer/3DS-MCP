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
