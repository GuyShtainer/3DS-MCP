"""MC-1a: the CLI's `--console` and the `--host` rule (MULTI-CONSOLE 2.1, 2.3 S9, N4, N5, R2-S1). Made-up hosts (192.0.2.x) and
keys; no packet leaves the machine (`send_neutral` is replaced where a host is not loopback)."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from threeds_mcp import cli, config, guardclient
from threeds_mcp.cli import main
from threeds_mcp.ir import NEUTRAL_PACKET
from threeds_mcp.run.unknowns import UnknownLedger

KEY = {"n1": b"1" * 32, "n2": b"2" * 32, "o1": b"3" * 32}
HOST = {"n1": "192.0.2.11", "n2": "192.0.2.12", "o1": "192.0.2.21"}


def make(console_id: str, with_key: bool = True, extra: str = "") -> None:
    path = config.console_toml_path(console_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f'host = "{HOST[console_id]}"\n{extra}', encoding="utf-8")
    if with_key:
        config.store_rosalina_key(KEY[console_id], console_id)


@pytest.fixture
def sent(monkeypatch):
    """Replace the UDP send: a list of the hosts that got packets, in call order."""
    calls: list[str] = []

    def fake(host, port, repeats=cli.NEUTRAL_REPEATS):
        calls.append(host)
        return repeats

    monkeypatch.setattr(cli, "send_neutral", fake)
    return calls


@pytest.fixture
def aborts(monkeypatch):
    calls: list[int] = []
    monkeypatch.setattr(guardclient, "abort", lambda *a, **k: calls.append(1) or {"ok": False})
    return calls


# ---------------------------------------------------------------------------------------------- one console: unchanged
def test_one_console_neutral_and_stop_print_exactly_what_they_always_did(monkeypatch, udp_receiver, capsys):
    monkeypatch.setenv("THREEDS_MCP_IR_PORT", str(udp_receiver.port))
    config.write_console_config(config.ConsoleConfig("127.0.0.1"))
    assert main(["neutral"]) == 0
    assert capsys.readouterr().out == f"sent 3 neutral packets to 127.0.0.1:{udp_receiver.port}\n"
    assert udp_receiver.drain(0.5) == [NEUTRAL_PACKET] * 3
    assert main(["--host", "127.0.0.1", "stop"]) == 0
    assert capsys.readouterr().out == (f"guard not reachable; sending neutral directly\n"
                                       f"sent 3 neutral packets to 127.0.0.1:{udp_receiver.port}\n")


def test_one_console_accepts_host_and_n1_files_are_where_they_were(sent, isolated_env):
    make("n1")
    assert main(["--host", "192.0.2.50", "neutral"]) == 0 and sent == ["192.0.2.50"]
    assert main(["setup", "--host", "192.0.2.13"]) == 0
    assert (isolated_env / "cfg" / "console.toml").is_file() and not (isolated_env / "cfg" / "consoles").exists()


# ---------------------------------------------------------------------------------------------- --console
def test_console_picks_that_ids_host_and_prints_the_id_not_the_address(sent, aborts, capsys):
    make("n1")
    make("n2")
    assert main(["neutral", "--console", "n2"]) == 0
    assert sent == [HOST["n2"]] and capsys.readouterr().out == "n2: sent 3 neutral packets\n"
    assert main(["stop", "--console", "n1"]) == 0
    assert sent[-1] == HOST["n1"] and aborts == [1]
    assert "192.0.2" not in capsys.readouterr().out


def test_a_bad_id_is_exit_2_and_not_echoed(sent, capsys):
    assert main(["neutral", "--console", "Living-Room"]) == 2
    assert "Living" not in capsys.readouterr().err and sent == []


def test_an_id_with_no_config_is_exit_2(sent, capsys):
    make("n1")
    assert main(["neutral", "--console", "o1"]) == 2 and sent == []


def test_no_console_reaches_every_configured_console_with_a_host_enabled_or_not(sent, aborts, capsys):
    make("n1")
    make("n2", with_key=False)  # configured, not enabled: still reached (S9)
    make("o1", extra="enabled = false\n")
    assert main(["stop"]) == 0
    out = capsys.readouterr().out
    assert sorted(sent) == sorted(HOST.values()) and aborts == [1]
    assert [line for line in out.splitlines() if ": sent" in line] == [f"{i}: sent 3 neutral packets" for i in ("n1", "n2", "o1")]
    assert "192.0.2" not in out
    sent.clear()
    assert main(["neutral"]) == 0 and len(sent) == 3 and aborts == [1]  # neutral does not abort the guard


def test_an_unreadable_console_file_is_named_and_the_others_still_get_packets(sent, capsys):
    make("n1")
    make("n2")
    config.console_toml_path("n2").write_text('host = "192.0.2.12"\nbroken = [', encoding="utf-8")
    assert main(["neutral"]) == 1
    out = capsys.readouterr().out
    assert sent == [HOST["n1"]] and "n1: sent 3 neutral packets" in out and out.count("n2: nothing sent") == 1


# ---------------------------------------------------------------------------------------------- the --host rule
def test_host_is_refused_when_two_consoles_are_configured_with_the_fix_line(sent, capsys):
    make("n1")
    make("n2")
    for command in ("neutral", "stop"):
        assert main(["--host", "192.0.2.99", command]) == 2
        assert "use --console" in capsys.readouterr().err
    assert sent == []


def test_host_and_console_do_not_go_together(sent, capsys):
    make("n1")
    assert main(["--host", "192.0.2.99", "neutral", "--console", "n1"]) == 2
    assert "do not go together" in capsys.readouterr().err and sent == []


# ---------------------------------------------------------------------------------------------- unknowns
def add_unknown(console_id):
    UnknownLedger(config.console_state_dir(console_id)).add("n3ds_x", "run1", 1.0)


def test_unknowns_with_two_consoles_lists_each_and_refuses_a_clear_without_an_id(capsys):
    make("n1")
    make("n2")
    add_unknown("n2")
    assert main(["unknowns"]) == 0
    out = capsys.readouterr().out
    assert out.index("== n1 ==") < out.index("unresolved UNKNOWN calls: 0") < out.index("== n2 ==") < out.rindex("calls: 1")
    assert main(["unknowns", "--clear"]) == 2
    assert "--console" in capsys.readouterr().err
    assert UnknownLedger(config.console_state_dir("n2")).state().count == 1


def test_unknowns_console_reads_that_ids_own_ledger(capsys):
    make("n1")
    make("n2")
    add_unknown("n2")
    assert main(["unknowns", "--console", "n2"]) == 0
    assert "calls: 1" in capsys.readouterr().out
    assert main(["unknowns", "--console", "n1"]) == 0
    assert "calls: 0" in capsys.readouterr().out


def test_one_console_unknowns_reads_the_old_ledger_path(capsys):
    make("n1")
    UnknownLedger(config.state_dir()).add("n3ds_x", "r", 1.0)
    assert main(["unknowns"]) == 0 and "calls: 1" in capsys.readouterr().out


# ---------------------------------------------------------------------------------------------- grants and remove
@pytest.fixture
def grants_spy(monkeypatch):
    seen = {}

    def fake(action, folder, *, all_folders=False, target=None, factory=None, log=None):
        seen.update(action=action, target=target, log=log)
        return seen.get("code", 0), "done"

    monkeypatch.setattr("threeds_mcp.files.grants.cli_grants", fake)
    return seen


def test_grants_revoke_needs_an_id_with_two_consoles_and_uses_that_ids_key_and_log(grants_spy, capsys):
    make("n1")
    make("n2")
    assert main(["grants", "revoke", "/data/x"]) == 2 and "give --console" in capsys.readouterr().err
    assert main(["grants", "--console", "n2", "revoke", "/data/x"]) == 0
    assert (grants_spy["target"].host, grants_spy["target"].key) == (HOST["n2"], KEY["n2"])
    assert grants_spy["log"].path == config.console_config_dir("n2") / "grants.log"


def test_one_console_grants_passes_no_target_so_nothing_changes(grants_spy):
    make("n1")
    assert main(["grants", "list"]) == 0 and grants_spy["target"] is None and grants_spy["log"] is None


def test_an_unsettled_revoke_latches_that_ids_state_folder_only(grants_spy):
    make("n1")
    make("n2")
    grants_spy["code"] = 3
    assert main(["grants", "--console", "n2", "revoke", "--all"]) == 3
    assert (config.console_state_dir("n2") / "latch-pending.json").is_file()
    assert not (config.state_dir() / "latch-pending.json").exists()


def test_rosalina_remove_uses_the_ids_key_and_host_and_latches_its_folder(monkeypatch):
    make("n1")
    make("n2")
    seen = {}

    def fake(out, err, *, target, assume_yes, is_tty, latch_dir=None, **kw):
        seen.update(target=target, latch_dir=latch_dir)
        return 0

    monkeypatch.setattr("threeds_mcp.rosalina.remove.run_remove", fake)
    assert main(["rosalina", "remove", "--yes"]) == 2 and not seen  # two consoles, no id
    assert main(["rosalina", "remove", "--yes", "--console", "n2"]) == 0
    assert (seen["target"].host, seen["target"].key) == (HOST["n2"], KEY["n2"])
    assert seen["latch_dir"] == config.console_state_dir("n2")


def test_remove_unknown_writes_the_latch_into_the_given_folder(tmp_path):
    import io

    from threeds_mcp.rosalina import remove

    class Lost:
        def __init__(self, target): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read_only(self, role, call):  # run_remove reads STATUS first (AU4a): an idle console
            from threeds_mcp.link.client import ResultKind, Settled
            return Settled(ResultKind.OK, "ok", "console_reply", value=SimpleNamespace(trial_state=None))

        def self_remove(self):
            from threeds_mcp.link.client import ResultKind, Settled
            return Settled(ResultKind.UNKNOWN, "lost", "x")

    target = SimpleNamespace(host="192.0.2.12", key=b"k" * 32)
    code = remove.run_remove(io.StringIO(), io.StringIO(), target=target, assume_yes=True, link_factory=Lost, latch_dir=tmp_path)
    assert code == 1 and (tmp_path / "latch-pending.json").is_file()


def test_rosalina_update_passes_the_ids_folder_and_id(monkeypatch):
    make("n1")
    make("n2")
    seen = {}

    def fake(out, err, *, target, latch_dir=None, console_id=None, **kw):
        seen.update(target=target, latch_dir=latch_dir, console_id=console_id)
        return 0

    monkeypatch.setattr("threeds_mcp.rosalina.update.run_update", fake)
    assert main(["rosalina", "update"]) == 2 and not seen  # two consoles, no id
    assert main(["rosalina", "update", "--console", "n2"]) == 0
    assert (seen["target"].host, seen["target"].key) == (HOST["n2"], KEY["n2"])
    assert seen["latch_dir"] == config.console_state_dir("n2") and seen["console_id"] == "n2"


def test_update_console_n2_going_unknown_latches_n2_not_n1(monkeypatch):
    """B1: an UNKNOWN from `rosalina update --console n2` writes n2's own latch file and leaves the root file alone."""
    import io
    from functools import partial

    from threeds_mcp.link.client import ResultKind, Settled
    from threeds_mcp.rosalina import update

    make("n1")
    make("n2")
    build = SimpleNamespace(sha256="ab" * 32, build_number=1, data=b"x", manifest=None)
    monkeypatch.setattr(update.install, "load_build", lambda *a, **k: build)
    monkeypatch.setattr(update, "FsOps", lambda lk: SimpleNamespace(status=lambda: Settled(ResultKind.UNKNOWN, "lost", "x"), self_update=lambda data, number: Settled(ResultKind.UNKNOWN, "lost", "x")))

    class Lost:
        def __init__(self, target): pass
        def __enter__(self): return self
        def __exit__(self, *a): return False

    real = update.run_update
    monkeypatch.setattr("threeds_mcp.rosalina.update.run_update", partial(real, link_factory=Lost))
    assert main(["rosalina", "update", "--console", "n2"]) == 1
    n2 = config.console_state_dir("n2") / "latch-pending.json"
    assert n2.is_file() and not (config.state_dir() / "latch-pending.json").exists()
    assert '"n2"' in n2.read_text(encoding="utf-8")  # the entry's source id is n2 too


# ---------------------------------------------------------------------------------------------- pair and setup
@pytest.fixture
def pair_spy(monkeypatch):
    seen = {}

    def fake(host, code, out, err, **kw):
        seen.update(host=host, **kw)
        return 0

    monkeypatch.setattr("threeds_mcp.link.pairing.run_pair", fake)
    return seen


def test_pair_console_stores_the_key_and_address_under_the_id(pair_spy, isolated_env):
    make("n1")
    assert main(["pair", "192.0.2.12", "ABCD2345", "--console", "n2"]) == 0
    assert pair_spy["read_key"]() is None
    pair_spy["store_key"](KEY["n2"])
    pair_spy["save_host"]("192.0.2.12")
    assert config.read_rosalina_key("n2") == KEY["n2"] and config.read_console_config(console_id="n2").host == "192.0.2.12"
    assert config.read_console_config().host == HOST["n1"] and config.read_rosalina_key() == KEY["n1"]


def test_pair_console_refuses_a_key_another_id_holds_at_store_and_at_replace(pair_spy):
    make("n1")
    assert main(["pair", "192.0.2.12", "ABCD2345", "--console", "n2"]) == 0
    with pytest.raises(config.KeyShared):
        pair_spy["store_key"](KEY["n1"])
    with pytest.raises(config.KeyShared):
        pair_spy["replace_key"](KEY["n1"])
    assert config.read_rosalina_key("n2") is None


def test_pair_console_refuses_a_taken_address_before_pairing_starts(pair_spy, capsys):
    make("n1")
    assert main(["pair", HOST["n1"], "ABCD2345", "--console", "n2"]) == 2
    err = capsys.readouterr().err
    assert "n1" in err and HOST["n1"] not in err and pair_spy == {}


def test_pair_without_console_and_two_configured_is_refused(pair_spy, capsys):
    make("n1")
    make("n2")
    assert main(["pair", "192.0.2.77", "ABCD2345"]) == 2 and pair_spy == {}


def test_pair_without_console_is_todays_call(pair_spy):
    assert main(["pair", "192.0.2.11", "ABCD2345"]) == 0
    pair_spy["store_key"](KEY["n1"])
    pair_spy["save_host"]("192.0.2.11")
    assert config.read_rosalina_key() == KEY["n1"] and config.read_console_config().host == "192.0.2.11"


def test_setup_console_writes_that_ids_file_and_refuses_a_taken_address(capsys, isolated_env):
    make("n1")
    assert main(["setup", "--console", "n2", "--host", "192.0.2.12"]) == 0
    assert (isolated_env / "cfg" / "consoles" / "n2" / "console.toml").is_file()
    assert config.read_console_config().host == HOST["n1"]
    assert main(["setup", "--console", "o1", "--host", HOST["n2"]]) == 2
    err = capsys.readouterr().err
    assert "n2" in err and HOST["n2"] not in err and not config.console_toml_path("o1").exists()
    assert main(["setup", "--console", "n2", "--tools", "core"]) == 0  # host kept
    assert config.read_console_config(console_id="n2").host == HOST["n2"]


# ---------------------------------------------------------------------------------------------- install through the CLI
def test_install_args_reach_run_install_and_two_consoles_need_an_id(monkeypatch, capsys, tmp_path):
    seen = {}
    monkeypatch.setattr("threeds_mcp.rosalina.install.run_install",
                        lambda args, out, err, **kw: seen.update(args=args, **kw) or 0)
    make("n1")
    assert main(["rosalina", "install", "--sd", str(tmp_path), "--console", "n2", "--new-key", "--replace"]) == 0
    assert (seen["args"].console, seen["args"].new_key, seen["args"].replace) == ("n2", True, True)
    seen.clear()
    make("n2")
    assert main(["rosalina", "install", "--sd", str(tmp_path)]) == 2 and not seen
    assert "give --console" in capsys.readouterr().err
    assert main(["rosalina", "install", "--sd", str(tmp_path), "--drill"]) == 0  # a drill writes no key
    assert json.dumps(sorted(config.key_ids_with_folders())) == '["n1", "n2"]'
