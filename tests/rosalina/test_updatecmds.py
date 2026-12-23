"""AU4b: `3ds-mcp rosalina update --record-running` and `--clear-stop`. A scripted console answers one STATUS; every state folder is temporary."""

import hashlib
import io
import json
import struct

import pytest

from tests.link.scripted import ScriptedConsole, status_payload
from tests.link.waitclock import WaitClock
from tests.rosalina.test_cxi import make_file
from tests.rosalina.test_install import pinned_cap  # noqa: F401 - autouse: pins.env with the test cap
from threeds_mcp import config
from threeds_mcp.cli import main
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.frames import TrialState as S
from threeds_mcp.rosalina import install, updatecmds
from threeds_mcp.rosalina import ledger as L
from threeds_mcp.rosalina.ledger import LedgerStore
from threeds_mcp.server.machinelock import MachineLock

KEY = bytes(range(60, 92))
FROZEN = "ab" * 32
SET = "auto-pack"
NUMBER = 266
CAPS = 3 | 1 << 16


def make_build(directory, number=NUMBER, frozen=FROZEN):
    data = bytearray(make_file())
    data[0x800] = number & 0xFF
    data = bytes(data)
    cxi_name, manifest_name = install.set_files(SET)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / cxi_name).write_bytes(data)
    manifest = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data), "size_cap": install.pinned_cap(), "debug_set": SET,
                "build_number": number, "pack": {"saved": 1}, "frozen_key": frozen, "frozen_missing": []}
    (directory / manifest_name).write_text(json.dumps(manifest), encoding="utf-8")
    return directory, manifest["sha256"]


class Console:
    """Answers STATUS with a 154-byte payload for ``state`` running ``sha4`` as build ``build``."""

    def __init__(self, sha4, build=NUMBER, state=S.NONE):
        payload = bytearray(status_payload(trial={"trial_state": int(state), "running_sha4": sha4}))
        struct.pack_into("<H", payload, 0, build)
        self.payload = bytes(payload)
        self.console = ScriptedConsole(KEY, lambda conn: conn.serve({frames.T_STATUS: lambda c, _f: c.ok(self.payload)}), caps=CAPS)

    def target(self):
        return link.LinkTarget("127.0.0.1", KEY, self.console.port)


@pytest.fixture
def consoles():
    made = []

    def build(sha, **kw):
        c = Console(bytes.fromhex(sha[:8]), **kw)
        made.append(c)
        return c

    yield build
    for c in made:
        c.console.stop()


def factory(t):
    return link.Link(t, clock=WaitClock(20.0), io_timeout=5.0)


def record(console, build_dir, *, typed, tty=True, console_id=None, set_name=SET):
    out, err = io.StringIO(), io.StringIO()
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return typed

    code = updatecmds.run_record_running(out, err, target=console.target() if console else None, set_name=set_name, build_dir=build_dir,
                                         console_id=console_id, ask=ask, is_tty=tty, link_factory=factory, now=lambda: 1_700_000_000.0)
    return code, out.getvalue(), err.getvalue(), asked


def store(console_id=None):
    return LedgerStore(config.console_state_dir(console_id or config.ONE_CONSOLE_ID))


# b6
def test_record_running_writes_the_build_row_after_the_digits_are_typed(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b")
    code, out, err, asked = record(consoles(sha), build_dir, typed=sha[:8])
    assert code == 0, err
    ledger = store().read()
    expected = L.BuildRow(NUMBER, sha, FROZEN, SET, 1_700_000_000.0)
    assert ledger.running == expected and ledger.builds == (expected,)
    assert "not a lock" in out and sha[:8] in asked[0] and FROZEN not in out + err
    assert not (config.state_dir() / L.LEDGER_FILE).with_suffix(".tmp").exists()


@pytest.mark.parametrize("what", ["other sha", "other number", "state pending", "wrong digits", "digits in capitals ok"])
def test_record_running_refuses_unless_the_console_runs_this_build_and_the_digits_match(tmp_path, consoles, what):
    build_dir, sha = make_build(tmp_path / "b")
    kw, typed = {}, sha[:8]
    if what == "other number":
        kw["build"] = NUMBER + 1
    if what == "state pending":
        kw["state"] = S.PENDING
    if what == "wrong digits":
        typed = "00000000"
    console = consoles("deadbeef" if what == "other sha" else sha, **kw)
    if what == "digits in capitals ok":
        code, *_ = record(console, build_dir, typed=sha[:8].upper())
        assert code == 0
        return
    code, out, err, asked = record(console, build_dir, typed=typed)
    assert code == 2 and "nothing was changed" in err.lower() and not out, err
    assert store().read() == L.Ledger() and not (config.state_dir() / L.LEDGER_FILE).exists()
    assert (what == "wrong digits") == bool(asked)  # the person is asked only after the console is checked


def test_record_running_without_a_terminal_asks_nothing_and_connects_to_nothing(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b")
    console = consoles(sha)
    code, out, err, asked = record(console, build_dir, typed=sha[:8], tty=False)
    assert code == 2 and "needs a person at a Terminal; nothing was changed" in err and not asked
    assert console.console.connections == [] and not (config.state_dir() / L.LEDGER_FILE).exists()


def test_record_running_needs_the_set_name_and_a_usable_frozen_key(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b", frozen="00" * 32)
    code, _out, err, _ = record(consoles(sha), build_dir, typed=sha[:8])
    assert code == 2 and "frozen key" in err and not (config.state_dir() / L.LEDGER_FILE).exists()
    code, _out, err, _ = record(consoles(sha), build_dir, typed=sha[:8], set_name=None)
    assert code == 2 and "--set" in err


def test_record_running_refuses_a_damaged_ledger_and_leaves_it(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b")
    config.state_dir().mkdir(parents=True, exist_ok=True)
    (config.state_dir() / L.LEDGER_FILE).write_text("{cut", encoding="utf-8")
    code, _out, err, _ = record(consoles(sha), build_dir, typed=sha[:8])
    assert code == 2 and "cannot be read" in err and (config.state_dir() / L.LEDGER_FILE).read_text(encoding="utf-8") == "{cut"


# b7
def clear(typed, *, tty=True, console_id=None):
    out, err, asked = io.StringIO(), io.StringIO(), []
    code = updatecmds.run_clear_stop(out, err, console_id=console_id, ask=lambda p: asked.append(p) or typed, is_tty=tty)
    return code, out.getvalue(), err.getvalue(), asked


def test_clear_stop_clears_after_clear_is_typed_and_keeps_the_flag_after_anything_else():
    store().record_stuck("the console could not go back", 100.0)
    code, out, err, _ = clear("y")
    assert code == 2 and store().read().stop is not None and "the console could not go back" in out and "kept" in err
    code, out, err, _ = clear("clear")
    assert code == 0 and store().read().stop is None and "cleared" in out


def test_clear_stop_without_a_flag_or_a_terminal():
    code, out, _err, asked = clear("clear")
    assert code == 0 and "nothing to clear" in out and not asked
    store().record_stuck("x", 1.0)
    code, _out, err, asked = clear("clear", tty=False)
    assert code == 2 and "needs a person at a Terminal; nothing was changed" in err and not asked and store().read().stop is not None


# b8
def test_the_lock_of_the_consoles_own_folder_is_the_one_taken(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b")
    store("n2").record_stuck("x", 1.0)  # n2's own folder exists
    holder = MachineLock(config.console_state_dir("n2"))
    assert holder.acquire() is None
    try:
        code, _out, err, asked = clear("clear", console_id="n2")
        assert code == 2 and "another session holds the console" in err and "n3ds_release" in err and not asked
        assert store("n2").read().stop is not None
        code, _out, err, _ = record(consoles(sha), build_dir, typed=sha[:8], console_id="n2")
        assert code == 2 and "another session holds the console" in err and store("n2").read().builds == ()
    finally:
        holder.release()
    first = MachineLock(config.console_state_dir("n1"))  # the first console's folder is held: n2 goes on
    assert first.acquire() is None
    try:
        code, _out, _err, _ = clear("clear", console_id="n2")
        assert code == 0 and store("n2").read().stop is None
        code, _out, err, _ = record(consoles(sha), build_dir, typed=sha[:8], console_id="n2")
        assert code == 0, err
        assert store("n2").read().running is not None and not (config.state_dir() / L.LEDGER_FILE).exists()
    finally:
        first.release()


def test_the_lock_is_released_when_the_command_ends(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b")
    record(consoles(sha), build_dir, typed="nope")
    clear("clear")
    probe = MachineLock(config.console_state_dir("n1"))
    assert probe.acquire() is None
    probe.release()


# the command line
def test_the_two_commands_are_one_group_and_the_stage_stays_the_default(monkeypatch):
    calls = {}
    monkeypatch.setattr("threeds_mcp.rosalina.update.run_update", lambda *a, **k: calls.setdefault("stage", 0))
    monkeypatch.setattr("threeds_mcp.rosalina.updatecmds.run_clear_stop", lambda *a, **k: calls.setdefault("clear", k) and 0)
    assert main(["rosalina", "update"]) == 0 and "stage" in calls
    assert main(["rosalina", "update", "--clear-stop"]) == 0 and calls["clear"]["console_id"] is None
    with pytest.raises(SystemExit) as caught:
        main(["rosalina", "update", "--record-running", "--clear-stop"])
    assert caught.value.code == 2


def test_the_real_command_line_needs_a_terminal(capsys):
    assert main(["rosalina", "update", "--clear-stop"]) == 2  # pytest's stdin is no Terminal
    assert "needs a person at a Terminal" in capsys.readouterr().err
    assert main(["rosalina", "update", "--record-running"]) == 2


# AU4FIX M2: the command closes an open update (the repair road after a third build)
def _open_update_to(build_row):
    store().open_update(new=build_row, old=L.BuildRow(NUMBER - 5, "99" * 32, "88" * 32, SET, 1.0), old_sha4="99999999", now=2.0, step="apply",
                        sitting=False, boot_count=3, result_file=None)


def test_record_running_a_third_build_closes_open_says_so_and_the_guard_no_longer_says_ledger_open(tmp_path, consoles):
    from threeds_mcp.rosalina import guards

    build_dir, sha = make_build(tmp_path / "b")
    _open_update_to(L.BuildRow(NUMBER + 1, "77" * 32, FROZEN, SET, 2.0))  # an update to some other build that went wrong
    assert guards.check_ledger(store().read(), {"frozen_key": FROZEN}, 1_700_000_000.0, False).code == "ledger_open"
    code, out, err, _ = record(consoles(sha), build_dir, typed=sha[:8])
    assert code == 0, err
    ledger = store().read()
    assert f"the open update to build {NUMBER + 1} was closed" in out and ledger.open is None
    assert [(r.build, r.cause) for r in ledger.rollbacks] == [(NUMBER + 1, "unknown")]
    refusal = guards.check_ledger(ledger, {"frozen_key": FROZEN}, 1_700_000_000.0, False)
    assert refusal is None or refusal.code != "ledger_open"


def test_record_running_of_the_open_updates_own_build_closes_it_without_a_row(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b")
    _open_update_to(L.BuildRow(NUMBER, sha, FROZEN, SET, 2.0))
    code, _out, err, _ = record(consoles(sha), build_dir, typed=sha[:8])
    assert code == 0, err
    assert store().read().open is None and store().read().rollbacks == ()


def test_record_running_with_wrong_digits_leaves_open(tmp_path, consoles):
    build_dir, sha = make_build(tmp_path / "b")
    _open_update_to(L.BuildRow(NUMBER + 1, "77" * 32, FROZEN, SET, 2.0))
    code, *_ = record(consoles(sha), build_dir, typed="00000000")
    assert code == 2 and store().read().open is not None and store().read().rollbacks == ()


# m9: a manifest that says a frozen file is missing
@pytest.mark.parametrize("missing", [["boot.c"], None], ids=["named", "field absent"])
def test_record_running_refuses_a_build_whose_frozen_key_is_incomplete(tmp_path, consoles, missing):
    build_dir, sha = make_build(tmp_path / "b")
    _cxi, manifest_name = install.set_files(SET)
    data = json.loads((build_dir / manifest_name).read_text(encoding="utf-8"))
    if missing is None:
        del data["frozen_missing"]
    else:
        data["frozen_missing"] = missing
    (build_dir / manifest_name).write_text(json.dumps(data), encoding="utf-8")
    code, _out, err, asked = record(consoles(sha), build_dir, typed=sha[:8])
    assert code == 2 and "frozen key is incomplete" in err and not asked and store().read() == L.Ledger()
