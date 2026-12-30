"""The latch record: class, serial, history file and the machine's clear by serial (brief UN-U3a-1; UNATTENDED-PLAN 3.7, R7).

Each test names the change that must turn it red.
"""

import io
import json
import os
import socket
import stat

import pytest

from threeds_mcp import config, consoles
from threeds_mcp.config import guard_socket_path
from threeds_mcp.guard import GuardEngine, GuardServer, KeyHandler
from threeds_mcp.hostdigest import host_digest
from threeds_mcp.script import press
from threeds_mcp.run.unknowns import LedgerError, UnknownLedger, run_unknowns
from threeds_mcp.server import latchfiles
from threeds_mcp.server.latchfiles import read_entries, read_latch, write_pending
from threeds_mcp.server.latchlog import HISTORY_FILE, HistoryUnreadable, append_event, read_history
from threeds_mcp.unattended.rules import Peer
from tests.test_guard_engine import FakeClock, type_keys

HOSTS = {"n1": "192.0.2.1", "o3": "192.0.2.3"}
EVIDENCE = {"neutral": "confirmed", "boot_count": [4, 5]}


class Rules:
    """A keeper's rules that admit everything (the clear only asks whether there are any)."""

    def admit(self, peer, name):
        return ""

    def judge(self, console_id, host, *, play=False):
        return ""

    def check_script(self, console_id, steps):
        return ""


class Consoles:
    """``n1`` and ``o3`` on one guard, each with its own latch folder."""

    def __init__(self, tmp_path, rules=None):
        self.engine = GuardEngine([].append, FakeClock(), lambda: 5000.0, host=HOSTS["n1"], state=tmp_path / "n1",
                                  console_id="n1", pid_alive=lambda pid: True, sleep=lambda s: None, rules=rules)  # fmt: skip
        self.o3 = self.engine.add_console("o3", [].append, HOSTS["o3"], tmp_path / "o3")


@pytest.fixture
def guard(tmp_path):
    return Consoles(tmp_path)


@pytest.fixture
def keeper(tmp_path):
    return Consoles(tmp_path, Rules())


def record(engine):
    return json.loads((engine.state / "latch.json").read_text(encoding="utf-8"))


def pending(engine):
    return read_entries(engine.state / "latch-pending.json") or []


def lines(engine, event="latch"):
    return [e for e in read_history(engine.state) if e["event"] == event]


def serials(engine):
    own = read_entries(engine.state / "latch.json") or []
    return {e.serial for e in own + pending(engine)}


def block_history(directory):
    """A history that cannot be written: its path is a folder."""
    (directory / HISTORY_FILE).mkdir(parents=True)


def on_disk(engine):
    return {p.name: p.read_bytes() for p in engine.state.glob("latch*.json")}


def press_c_y(engine):
    """``c``, the first latched console's number, ``y``, each prompt seen for a second."""
    handler = KeyHandler(engine)
    type_keys(handler, "c1\r")
    handler.asked().drawn_at = handler._clock() - 1.0  # noqa: SLF001
    handler.handle("y")
    assert handler.mode == ""


def _ask(path, payload):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        sock.connect(str(path))
        sock.sendall(json.dumps(payload).encode() + b"\n")
        return json.loads(sock.recv(65536))


# ---- L1 to L5: latching --------------------------------------------------------------


def test_l1_the_socket_latch_carries_class_and_serial_into_its_own_folder(guard):
    """Red when the class is dropped, or a line goes to the wrong folder."""
    server = GuardServer(guard.engine, guard_socket_path(), peer_of=lambda conn: Peer(os.getpid(), os.getuid(), "/"))
    server.start()
    try:
        assert _ask(server.path, {"op": "latch", "id": "n1", "reason": "A", "class": "install"})["persisted"] is True
        assert _ask(server.path, {"op": "latch", "id": "o3", "reason": "B", "class": "banana"})["persisted"] is True
    finally:
        server.close()
    assert record(guard.engine)["class"] == "install" and record(guard.o3)["class"] == "other"
    for engine, console_id, text in ((guard.engine, "n1", "A"), (guard.o3, "o3", "B")):
        (line,) = lines(engine)
        assert (line["console"], line["text"], line["serial"], line["class"]) == (console_id, text, record(engine)["serial"],
                                                                                 record(engine)["class"])
        assert len(line["serial"]) == 16 and line["t"] > 0


def test_l2_the_same_text_is_a_new_event(guard):
    """Red when the equal text returns early."""
    guard.engine.set_latch("A", "input")
    first = record(guard.engine)["serial"]
    guard.engine.set_latch("A", "input")
    second = record(guard.engine)["serial"]
    assert first != second and pending(guard.engine) == []
    assert [line["serial"] for line in lines(guard.engine)] == [first, second]


def test_l3_the_same_text_in_the_pending_file_is_replaced_in_place(tmp_path):
    """Red when the early return stays, or the list grows."""
    write_pending("A", tmp_path, console_id="n1", cls="input")
    write_pending("B", tmp_path, console_id="n1")
    first = read_entries(tmp_path / "latch-pending.json")
    write_pending("A", tmp_path, console_id="n1", cls="input")
    second = read_entries(tmp_path / "latch-pending.json")
    assert [e.text for e in second] == ["A", "B"] and second[1] == first[1]
    assert second[0].serial != first[0].serial and second[0].cls == "input"
    assert [line["serial"] for line in read_history(tmp_path)] == [first[0].serial, first[1].serial, second[0].serial]


def test_l4_a_status_is_not_an_event(guard):
    """Red when ``load_latch`` makes a serial or writes a line."""
    write_pending("left by the server", guard.engine.state, console_id="n1", cls="link_write")
    entry = pending(guard.engine)[0]
    for _ in range(3):
        assert guard.engine.latch_state() == (True, "left by the server")
    assert (record(guard.engine)["serial"], record(guard.engine)["class"]) == (entry.serial, "link_write")
    assert len(lines(guard.engine)) == 1  # the server's own write


def test_a_record_of_before_gives_an_empty_serial_and_other(tmp_path):
    state = tmp_path / "n1"
    state.mkdir()
    (state / "latch.json").write_text('{"reason": "old", "wall": 1.0, "pid": 1}', encoding="utf-8")
    engine = Consoles(tmp_path).engine
    engine.set_latch("another")  # persists the guard's own record again
    assert (record(engine)["serial"], record(engine)["class"]) == ("", "other")


def test_l5_a_latch_never_waits_for_the_history(guard):
    """Red when the history's error comes through."""
    block_history(guard.engine.state)
    assert guard.engine.set_latch("A") is True
    write_pending("B", guard.engine.state, console_id="n1")
    assert record(guard.engine)["reason"] == "A" and [e.text for e in pending(guard.engine)] == ["B"]


def test_an_unreadable_pending_record_is_left_and_still_leaves_a_line(tmp_path):
    (tmp_path / "latch-pending.json").write_text("{torn", encoding="utf-8")
    write_pending("A", tmp_path, console_id="n1", cls="input")
    assert (tmp_path / "latch-pending.json").read_text(encoding="utf-8") == "{torn"
    (line,) = read_history(tmp_path)
    assert (line["serial"], line["class"], line["text"]) == ("", "input", "A")


@pytest.mark.parametrize(("first", "second", "kept"), [
    ("catch_lost_stopped", "input", "catch_lost_stopped"), ("input", "catch_lost_stopped", "catch_lost_stopped"),
    ("wireless", "input", "other"), ("other", "input", "other"), ("install", "install", "install"),
])  # fmt: skip
def test_one_record_for_two_events_never_gets_a_lighter_check(guard, tmp_path, first, second, kept):
    """Red when the newer class simply wins."""
    guard.engine.set_latch("A", first)
    guard.engine.set_latch("A", second)
    assert record(guard.engine)["class"] == kept
    write_pending("A", tmp_path / "p", console_id="n1", cls=first)
    write_pending("A", tmp_path / "p", console_id="n1", cls=second)
    assert [e.cls for e in read_entries(tmp_path / "p" / "latch-pending.json")] == [kept]


def test_an_old_record_latched_again_stays_without_a_serial(tmp_path):
    """Red when the same text again makes a person's record a machine's."""
    state = tmp_path / "n1"
    state.mkdir()
    (state / "latch.json").write_text('{"reason": "old"}', encoding="utf-8")
    (state / "latch-pending.json").write_text('{"reason": "p", "reasons": [{"id": "n1", "gid": null, "text": "p", "time": 1.0}]}',
                                              encoding="utf-8")
    keeper = Consoles(tmp_path, Rules()).engine
    keeper.set_latch("old", "input")
    write_pending("p", state, console_id="n1", cls="input")
    assert serials(keeper) == {""} and keeper.clear_checked({""}, EVIDENCE) is False


# ---- P1, P2: a person's clear --------------------------------------------------------


def test_p1_a_persons_clear_leaves_one_line(guard):
    """Red when there is no line."""
    guard.engine.set_latch("A", "input")
    guard.engine.set_latch("B", "install")
    taken = [record(guard.engine)["serial"], pending(guard.engine)[0].serial]
    press_c_y(guard.engine)
    assert guard.engine.latch_state() == (False, "")
    (line,) = lines(guard.engine, "clear")
    assert (line["by"], line["serials"], line["classes"], line["texts"]) == ("person", taken, ["input", "install"], ["A", "B"])


def test_p2_a_history_that_cannot_be_written_does_not_stop_a_person(guard):
    """Red when the clear stops."""
    block_history(guard.engine.state)
    guard.engine.set_latch("A")
    press_c_y(guard.engine)
    assert guard.engine.latch_state() == (False, "")
    assert sum("clear not written" in action for action in guard.engine.actions) == 1


def test_a_pending_entry_replaced_after_the_list_asks_again(guard):
    guard.engine.set_latch("A")
    guard.engine.set_latch("B")
    shown = guard.engine.latch_snapshot()
    write_pending("B", guard.engine.state, console_id="n1")
    cleared, fresh = guard.engine.clear_if_unchanged(shown)
    assert cleared is False and fresh == guard.engine.latch_snapshot() and fresh != shown


@pytest.mark.parametrize("way", ["c_key", "card"])
def test_a_persons_clear_of_a_power_latch_removes_the_power_off_record(guard, way):
    """Red: a console whose link is broken after a power off stays refused for good."""
    kept = [guard.engine.state / name for name in ("power-off.json", "power-off.json.bad")]
    guard.engine.state.mkdir(parents=True, exist_ok=True)
    for path in kept:
        path.write_text("{}")
    guard.engine.set_latch("A", "power")
    if way == "c_key":
        press_c_y(guard.engine)
    else:
        assert guard.engine.clear_if_unchanged(guard.engine.latch_snapshot())[0] is True
    assert guard.engine.latch_state() == (False, "") and not any(path.exists() for path in kept)


def test_the_clear_of_another_latch_keeps_the_power_off_record(guard):
    record_file = guard.engine.state / "power-off.json"
    record_file.parent.mkdir(parents=True, exist_ok=True)
    record_file.write_text("{}")
    guard.engine.set_latch("A", "input")
    guard.engine.clear_latch()
    assert guard.engine.latch_state() == (False, "") and record_file.exists()


# ---- R7, M1 to M4: the machine's clear -----------------------------------------------


def latch_two(engine):
    engine.set_latch("A", "input")
    engine.set_latch("B", "link_write")
    return serials(engine)


@pytest.mark.parametrize("evidence", [EVIDENCE, {}, {"value": object()}])
def test_r7_no_evidence_no_clear(keeper, evidence):
    """Red when anything is removed before the evidence is on disk."""
    checked = latch_two(keeper.engine)
    if evidence is EVIDENCE:
        (keeper.engine.state / HISTORY_FILE).unlink()
        block_history(keeper.engine.state)
    before = on_disk(keeper.engine)
    assert keeper.engine.clear_checked(checked, evidence) is False
    assert keeper.engine.latch_state() == (True, "A") and on_disk(keeper.engine) == before


def test_m1_the_machine_clears_what_was_checked(keeper):
    checked = latch_two(keeper.engine)
    keeper.o3.set_latch("o3 keeps its own", "input")
    assert keeper.engine.clear_checked(list(checked), EVIDENCE) is True
    assert keeper.engine.latch_state() == (False, "") and on_disk(keeper.engine) == {} and read_latch(keeper.engine.state) is None
    (line,) = lines(keeper.engine, "clear")
    assert line["by"] == "maint_recover" and line["evidence"] == EVIDENCE and set(line["serials"]) == checked
    assert (line["classes"], line["texts"]) == (["input", "link_write"], ["A", "B"])
    assert keeper.o3.latch_state()[0] is True


@pytest.mark.parametrize("again", ["guard record", "pending file", "another reason"])
def test_m2_a_new_event_in_between_stops_the_clear(keeper, again):
    """Red when texts are compared."""
    checked = latch_two(keeper.engine)
    if again == "guard record":
        keeper.engine.set_latch("A", "input")
    elif again == "pending file":
        write_pending("B", keeper.engine.state, console_id="n1", cls="link_write")
    else:
        write_pending("C", keeper.engine.state, console_id="n1", cls="input")
    before = on_disk(keeper.engine)
    assert keeper.engine.clear_checked(checked, EVIDENCE) is False
    assert keeper.engine.latch_state()[0] is True and on_disk(keeper.engine) == before


@pytest.mark.parametrize("kind", ["no serial", "stopped by its words", "stopped by its class", "unreadable"])
def test_m3_what_only_a_person_clears(keeper, kind):
    """Red when only the class is read."""
    engine = keeper.engine
    if kind == "no serial":
        engine.state.mkdir(parents=True, exist_ok=True)
        (engine.state / "latch.json").write_text('{"reason": "old", "class": "input"}', encoding="utf-8")
    elif kind == "stopped by its words":
        engine.set_latch("catch_lost_stopped: the app stood still")
    elif kind == "stopped by its class":
        engine.set_latch("the app stood still", "catch_lost_stopped")
    else:
        engine.set_latch("A", "input")
        (engine.state / "latch.json").write_text("{torn", encoding="utf-8")
    engine.load_latch()
    before = on_disk(engine)
    assert engine.clear_checked(serials(engine), EVIDENCE) is False
    assert engine.latch_state()[0] is True and on_disk(engine) == before and lines(engine, "clear") == []


def test_m4_a_guard_window_never_clears_by_machine(guard):
    checked = latch_two(guard.engine)
    assert guard.engine.clear_checked(checked, EVIDENCE) is False and guard.engine.latch_state()[0] is True


def test_nothing_latched_is_nothing_to_clear(keeper):
    assert keeper.engine.clear_checked(set(), EVIDENCE) is False and read_history(keeper.engine.state) == []


@pytest.mark.parametrize("lost", ["the guard's record", "another reason"])
def test_an_event_that_did_not_reach_the_disk_stops_the_machine(keeper, monkeypatch, lost):
    """Red when the old serials still on disk are enough."""
    engine = keeper.engine
    engine.set_latch("A", "input")
    checked = serials(engine)

    def full(*args, **kwargs):
        raise OSError(28, "no space")

    import threeds_mcp.guard as guard_module

    with monkeypatch.context() as patch:
        if lost == "the guard's record":
            patch.setattr(guard_module.os, "replace", full)
            assert engine.set_latch("A", "input") is False
        else:
            patch.setattr(guard_module, "write_pending", full)
            assert engine.set_latch("C", "input") is False
    assert serials(engine) == checked and engine.clear_checked(checked, EVIDENCE) is False
    press_c_y(engine)  # a person still can; after that the machine is free again
    engine.set_latch("D", "input")
    assert engine.clear_checked(serials(engine), EVIDENCE) is True


def test_an_abort_latches_class_input(keeper):
    client = keeper.engine.register_hello(100, "3ds-mcp serve", "KQZT", Peer(100, os.getuid(), "/"))
    play, error = keeper.engine.play_for(100, client.secret, press("A"), "o3", host_digest("o3", HOSTS["o3"]))
    assert play is not None, error
    keeper.engine.tick()  # a play of which nothing was sent is aborted but not latched
    assert keeper.engine.abort_and_latch("slept") == ["o3"]
    assert record(keeper.o3)["class"] == "input"


# ---- U1, U2: the ledger --------------------------------------------------------------


def ledger_of_three(tmp_path):
    ledger = UnknownLedger(tmp_path)
    for tool in ("a", "b", "c"):
        ledger.add(tool, "run", 0.0)
    return ledger, [e["id"] for e in ledger.state().entries]


def test_u1_the_ledger_loses_only_the_named_ones(tmp_path):
    """Red when ``clear`` is used."""
    ledger, ids = ledger_of_three(tmp_path)
    assert len(set(ids)) == 3
    assert ledger.recover(ids[:2], EVIDENCE) == 2
    assert ledger.state().count == 1 and [e["id"] for e in ledger.state().entries] == ids[2:]
    (line,) = read_history(tmp_path)
    assert (line["event"], line["by"], line["ids"], line["evidence"]) == ("ledger_clear", "maint_recover", ids[:2], EVIDENCE)


@pytest.mark.parametrize("case", ["history blocked", "no evidence"])
def test_u2_no_evidence_no_change(tmp_path, case):
    """Red when the entries are removed first."""
    ledger, ids = ledger_of_three(tmp_path)
    if case == "history blocked":
        block_history(tmp_path)
    before = ledger.path.read_bytes()
    with pytest.raises(LedgerError):
        ledger.recover(ids, EVIDENCE if case == "history blocked" else {})
    assert ledger.path.read_bytes() == before and ledger.state().count == 3


def test_what_has_no_name_stays_a_persons(tmp_path):
    old = {"schema": 1, "count": 60, "entries": [{"tool": "old"}, {"tool": "new", "id": "x"}]}
    ledger = UnknownLedger(tmp_path)
    ledger.path.write_text(json.dumps(old), encoding="utf-8")
    ledger.path.chmod(0o600)
    assert ledger.recover(["x", None], EVIDENCE) == 1
    assert ledger.state().count == 59 and ledger.state().entries == [{"tool": "old"}]


def test_the_entry_that_replaced_a_corrupt_file_stays_and_a_corrupt_file_is_an_error(tmp_path):
    ledger = UnknownLedger(tmp_path)
    ledger.path.write_text("{torn", encoding="utf-8")
    ledger.path.chmod(0o600)
    with pytest.raises(LedgerError):
        ledger.recover(["x"], EVIDENCE)
    ledger.add("a", "run", 0.0)
    assert ledger.recover([ledger.state().entries[0]["id"]], EVIDENCE) == 0 and ledger.state().count == 1


@pytest.mark.parametrize("blocked", [False, True])
def test_a_persons_unknowns_clear_leaves_a_line_or_says_it_could_not(tmp_path, blocked):
    ledger, _ids = ledger_of_three(tmp_path)
    if blocked:
        block_history(tmp_path)
    out = io.StringIO()
    assert run_unknowns(tmp_path, clear=True, out=out, stdin_tty=True, stdout_tty=True, ask=lambda q: "y") == 0
    assert ledger.state().count == 0 and ("could not write the latch history" in out.getvalue()) is blocked
    if not blocked:
        (line,) = read_history(tmp_path)
        assert (line["event"], line["by"], line["count"]) == ("ledger_clear", "person", 3)


# ---- H1 and the history file ---------------------------------------------------------


def test_h1_a_torn_line_stays_torn_and_the_next_stands_alone(tmp_path):
    """Red when the two lines melt."""
    path = tmp_path / HISTORY_FILE
    path.write_bytes(b'{"event": "latch"}\n{"event": "cl')
    with pytest.raises(HistoryUnreadable):
        read_history(tmp_path)
    append_event(tmp_path, {"event": "latch", "t": 7.0})
    assert path.read_bytes().split(b"\n")[1:] == [b'{"event": "cl', b'{"t": 7.0, "event": "latch"}', b""]
    with pytest.raises(HistoryUnreadable):
        read_history(tmp_path)


def test_the_history_file_is_private_and_never_a_link(tmp_path):
    assert read_history(tmp_path) == []
    append_event(tmp_path, {"event": "latch"})
    assert stat.S_IMODE((tmp_path / HISTORY_FILE).stat().st_mode) == 0o600
    other = tmp_path / "other"
    other.mkdir()
    (other / HISTORY_FILE).symlink_to(tmp_path / HISTORY_FILE)
    with pytest.raises(OSError):
        append_event(other, {"event": "latch"})
    with pytest.raises(HistoryUnreadable):
        read_history(other)


def test_a_short_write_is_an_error(tmp_path, monkeypatch):
    real = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: real(fd, data[:5]))
    with pytest.raises(OSError, match="short write"):
        append_event(tmp_path, {"event": "latch"})


def test_the_history_is_not_a_latch():
    """Red when the state scan takes the new file for a record to clear."""
    append_event(config.state_dir(), {"event": "clear", "by": "person"})
    append_event(config.state_dir(), {"event": "latch"})
    found = [r for r in consoles.scan_state() if r.name == HISTORY_FILE]
    assert [r.latched for r in found] == [False] and consoles.enable_blocked_by("n1") == []
    assert latchfiles.read_latch() is None
