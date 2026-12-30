"""AU4c: `3ds-mcp rosalina update --settle` against a scripted console (c2, c3, c6, c7). Every state folder is temporary."""

import hashlib
import io
import struct

import pytest

from tests.link.scripted import ScriptedConsole, status_payload
from tests.link.waitclock import WaitClock
from tests.rosalina.test_autoupdate import NEW, NEW4, OLD, OLD4, opened
from threeds_mcp import config
from threeds_mcp.cli import main
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.frames import TrialState as S
from threeds_mcp.rosalina import autoupdate, updatecmds
from threeds_mcp.rosalina import ledger as L
from threeds_mcp.rosalina.ledger import LedgerStore
from threeds_mcp.server import latchfiles
from threeds_mcp.server.machinelock import MachineLock

KEY = bytes(range(60, 92))
CAPS = 3 | 1 << 16


class Console:
    """Answers STATUS with a trial payload, and the update-result file with ``file`` (None: no such file). ``seen`` lists the frame types."""

    def __init__(self, state=S.NONE, *, running=OLD4, build=266, boot=8, result=0, boots=0, stuck=0, file=None, after_stat=None, stat_dead=False):
        trial = {"trial_state": int(state), "trial_result": result, "trial_boots": boots, "stuck_reason": stuck, "running_sha4": running}
        payload = bytearray(status_payload(boot=boot, trial=trial))
        struct.pack_into("<H", payload, 0, build)
        self.payload, self.file, self.seen = bytes(payload), file, []
        self.after_stat, self.stat_dead = after_stat, stat_dead  # ``after_stat``: the Console whose STATUS the worker shows once a stat is answered
        self.console = ScriptedConsole(KEY, lambda conn: conn.serve({frames.T_STATUS: self.status, frames.T_FS_STAT: self.stat,
                                                                     frames.T_FS_READ: self.read}), caps=CAPS)

    def status(self, conn, _frame):
        self.seen.append("status")
        conn.ok(self.payload)

    def stat(self, conn, _frame):
        self.seen.append("stat")
        if self.stat_dead:
            raise ConnectionError
        if self.after_stat is not None:
            self.payload = self.after_stat.payload
        if self.file is None:
            conn.err(frames.ErrorCode.NOT_FOUND)
        else:
            conn.ok(frames.encode_path(autoupdate.RESULT_FILE) + struct.pack("<QBQ", len(self.file), 0, 0))

    def read(self, conn, _frame):
        self.seen.append("read")
        conn.ok(struct.pack("<I", len(self.file)))
        conn.send(frames.T_DATA, self.file)
        conn.send(frames.T_END, len(self.file).to_bytes(8, "little") + hashlib.sha256(self.file).digest(), frames.END_FLAG_HASH)

    def target(self):
        return link.LinkTarget("127.0.0.1", KEY, self.console.port)


@pytest.fixture
def consoles():
    made = []

    def build(*args, **kw):
        made.append(Console(*args, **kw))
        return made[-1]

    yield build
    for c in made:
        c.console.stop()


def factory(t):
    return link.Link(t, clock=WaitClock(20.0), io_timeout=5.0)


def settle(console, *, console_id=None, target=True):
    out, err = io.StringIO(), io.StringIO()
    code = updatecmds.run_settle(out, err, target=console.target() if target else None, console_id=console_id, is_tty=True, link_factory=factory,
                                 now=lambda: 1_700_000_000.0)
    return code, out.getvalue(), err.getvalue()


def store(console_id=None):
    return LedgerStore(config.console_state_dir(console_id or config.ONE_CONSOLE_ID))


def pending(console_id=None):
    """The reasons of the console's pending latch record (empty when none is written)."""
    entries = latchfiles.read_entries(config.console_state_dir(console_id or config.ONE_CONSOLE_ID) / latchfiles.PENDING_LATCH_FILE)
    return [entry.text for entry in entries or []]


def open_update(console_id=None, **kw):
    row = opened(**kw)
    store(console_id).open_update(new=row.new, old=row.old, old_sha4=row.old_sha4, now=10.0, step=row.step, sitting=row.sitting,
                                  boot_count=row.boot_count, result_file=row.result_file)
    return row


# c2
def test_the_mac_died_before_the_apply_clears_open_and_adds_no_rollback(consoles):
    open_update(boot=7, result_file=2)
    console = consoles(boot=7, file=b"2\n")  # the file still holds an old 2 from an earlier update
    code, _out, err = settle(console)
    ledger = store().read()
    assert code == 1 and "FAILED not_applied" in err and "nothing was replaced; the old module runs" in err and "went back" not in err
    assert ledger.open is None and ledger.rollbacks == () and ledger.stop is None
    assert console.seen == ["status", "stat", "status"]  # the boot count is the same: the file is not even read; a stat is asked first (m1)


def test_an_apply_still_queued_that_lands_after_the_first_status_is_seen_by_the_second(consoles):
    """m1: the first STATUS shows NONE, the old module and the same boot; the worker then runs the queued apply. The stat is answered after it."""
    open_update(boot=7)
    landed = consoles(S.APPLIED, running=OLD4, boot=7)
    console = consoles(boot=7, after_stat=landed)
    code, _out, err = settle(console)
    assert code == 1 and "restart_owed_new" in err and "not_applied" not in err, err
    ledger = store().read()
    assert ledger.open is not None and ledger.rollbacks == () and console.seen == ["status", "stat", "status"]


def test_a_stat_that_gets_no_answer_keeps_open_and_latches_unsettled(consoles):
    open_update(boot=7)
    code, _out, err = settle(consoles(boot=7, stat_dead=True))
    assert code == 1 and "UNKNOWN unsettled" in err and store().read().open is not None and store().read().rollbacks == ()
    assert pending() == ["rosalina update --settle: unsettled"]


def test_the_same_file_after_a_restart_is_a_cause(consoles):
    """The twin of the case above: another boot count, so the file's 2 (against a stored 3) counts as the timer."""
    open_update(boot=7, result_file=3)
    code, _out, err = settle(consoles(boot=8, file=b"2"))
    assert code == 1 and "FAILED rolled_back" in err and [r.cause for r in store().read().rollbacks] == ["timer"]


# c3
@pytest.mark.parametrize("file, result_file", [(b"2", 2), (b"2", L.UNREAD), (None, None)], ids=["same old digit", "stored unread", "file missing"])
def test_an_old_digit_or_no_file_is_unknown_and_still_counts_a_rollback(consoles, file, result_file):
    open_update(boot=7, result_file=result_file)
    console = consoles(boot=8, file=file)
    code, out, err = settle(console)
    ledger = store().read()
    assert code == 1 and "FAILED old_module_runs" in err and "went back by itself" not in err + out
    assert [(r.cause, r.build) for r in ledger.rollbacks] == [("unknown", NEW.build)] and ledger.open is None
    assert console.seen == (["status", "stat"] if file is None else ["status", "stat", "read"])


def test_a_digit_read_now_that_differs_from_the_stored_one_is_a_cause(consoles):
    open_update(boot=7, result_file=None)
    code, _out, err = settle(consoles(boot=8, file=b"3"))
    assert code == 1 and "FAILED rolled_back" in err and "restarted during the trial" in err
    assert [r.cause for r in store().read().rollbacks] == ["boots"]


def test_a_file_that_cannot_be_read_never_turns_old_runs_into_unknown_kind(consoles):
    open_update(boot=7, result_file=None)
    console = consoles(boot=8, file=b"")  # a zero-byte file: the download is odd, the digit is none
    code, _out, err = settle(console)
    assert code == 1 and "FAILED old_module_runs" in err and "UNKNOWN" not in err


# M3: every UNKNOWN end writes the latch of that console, and no other end does
class Down:
    def target(self):
        return link.LinkTarget("127.0.0.1", KEY, 1)  # nothing listens


@pytest.mark.parametrize("case, code_word", [("silent", "silent"), ("other_module", "other_module"), ("unsettled", "unsettled")])
def test_every_unknown_end_writes_the_latch_of_its_console_only(consoles, case, code_word):
    open_update("n1", boot=7)
    if case == "silent":
        console = Down()
    elif case == "other_module":
        console = consoles(S.NONE, running=bytes.fromhex("01020304"))
    else:
        console = consoles(S.PENDING, running=NEW4, build=NEW.build, boots=1)
    code, _out, err = settle(console, console_id="n1")
    assert code == 1 and f"UNKNOWN {code_word}" in err and "3ds-mcp guard" in err
    assert pending("n1") == [f"rosalina update --settle: {code_word}"] and pending("n2") == []
    assert store("n1").read().open is not None  # the ledger still keeps it


@pytest.mark.parametrize("what", ["failed", "ok"])
def test_a_failed_or_ok_end_writes_no_latch(consoles, what):
    open_update(boot=7)
    console = consoles(S.NONE, running=NEW4, build=NEW.build, result=1) if what == "ok" else consoles(S.STUCK, running=bytes(4), stuck=4)
    settle(console)
    assert pending() == []


def test_an_unknown_end_adds_to_a_latch_that_is_already_there_and_never_clears_it(consoles):
    open_update(boot=7)
    latchfiles.write_pending("something earlier", config.console_state_dir(config.ONE_CONSOLE_ID))
    settle(Down())
    assert pending() == ["something earlier", "rosalina update --settle: silent"]
    settle(consoles(S.NONE, running=NEW4, build=NEW.build, result=1))  # a clear end afterwards: both stay
    assert pending() == ["something earlier", "rosalina update --settle: silent"]


# c6
def test_new_runs_is_kept_and_open_is_cleared(consoles):
    open_update(boot=7)
    console = consoles(S.NONE, running=NEW4, build=NEW.build, result=1)
    code, out, _err = settle(console)
    ledger = store().read()
    assert code == 0 and "OK updated: build 267 runs and is kept." in out
    assert ledger.open is None and ledger.running.sha256 == NEW.sha256 and ledger.running.at == 1_700_000_000.0
    assert console.seen == ["status"]


def test_a_pending_trial_is_not_settled_and_open_is_kept(consoles):
    open_update(boot=7)
    console = consoles(S.PENDING, running=NEW4, build=NEW.build, boots=1)
    code, _out, err = settle(console)
    ledger = store().read()
    assert code == 1 and "UNKNOWN unsettled" in err
    assert ledger.open is not None and ledger.rollbacks == () and ledger.stop is None and ledger.running is None
    assert console.seen == ["status"]


def test_stuck_sets_the_stop_and_keeps_open(consoles):
    open_update(boot=7)
    code, _out, err = settle(consoles(S.STUCK, running=NEW4, build=NEW.build, stuck=4))
    ledger = store().read()
    assert code == 1 and "FAILED trial_stuck" in err and "no good copy" in err and "--clear-stop" in err
    assert ledger.open is not None and ledger.stop is not None and "no good copy" in ledger.stop.reason and ledger.rollbacks == ()


def test_settle_works_with_a_latch_and_leaves_it_as_it_was(consoles):
    open_update(boot=7)
    latch = config.console_state_dir(config.ONE_CONSOLE_ID) / "latch.json"
    latch.write_text('{"keep":"me"}', encoding="utf-8")
    before = (latch.read_bytes(), latch.stat().st_mtime_ns)
    code, _out, _err = settle(consoles(S.NONE, running=NEW4, build=NEW.build, result=1))
    assert code == 0 and (latch.read_bytes(), latch.stat().st_mtime_ns) == before


def test_with_nothing_open_it_says_the_state_and_changes_nothing(consoles):
    console = consoles(S.NONE, build=266)
    code, out, _err = settle(console)
    assert code == 0 and "no update is open" in out and "build 266" in out and "NONE" in out
    assert store().read() == L.Ledger() and not (config.console_state_dir(config.ONE_CONSOLE_ID) / L.LEDGER_FILE).exists()
    store().record_stuck("x", 1.0)
    assert "Updates are stopped: x" in settle(console)[1]


def test_no_status_is_silent_unknown_and_open_is_kept():
    open_update(boot=7)
    code, _out, err = settle(Down())
    assert code == 1 and "UNKNOWN silent" in err and store().read().open is not None


def test_a_ledger_that_cannot_be_written_after_a_good_end_says_so_and_exits_1(consoles, monkeypatch):
    open_update(boot=7)

    def boom(*_a, **_k):
        raise OSError("disk")

    monkeypatch.setattr(LedgerStore, "record_success", boom)
    code, out, err = settle(consoles(S.NONE, running=NEW4, build=NEW.build, result=1))
    assert code == 1 and "OK updated" in out and "could not be written" in err and "run --settle again" in err


def test_a_damaged_ledger_or_no_key_changes_nothing(consoles):
    config.console_state_dir(config.ONE_CONSOLE_ID).mkdir(parents=True, exist_ok=True)
    path = config.console_state_dir(config.ONE_CONSOLE_ID) / L.LEDGER_FILE
    path.write_text("{cut", encoding="utf-8")
    console = consoles()
    code, _out, err = settle(console)
    assert code == 2 and "cannot be read" in err and path.read_text(encoding="utf-8") == "{cut" and console.seen == []
    code, _out, err = settle(console, target=False)
    assert code == 2 and "pair first" in err


# c7
def test_the_lock_of_the_consoles_own_folder_is_the_one_taken(consoles):
    open_update("n2", boot=7)
    holder = MachineLock(config.console_state_dir("n2"))
    assert holder.acquire() is None
    try:
        console = consoles(S.NONE, running=NEW4, build=NEW.build, result=1)
        code, _out, err = settle(console, console_id="n2")
        assert code == 2 and "another session holds the console" in err and "n3ds_release" in err
        assert console.seen == [] and store("n2").read().open is not None
    finally:
        holder.release()
    first = MachineLock(config.console_state_dir("n1"))  # the first console's folder is held: n2 goes on
    assert first.acquire() is None
    try:
        code, out, _err = settle(console, console_id="n2")
        assert code == 0 and "OK updated" in out and store("n2").read().open is None
    finally:
        first.release()
    probe = MachineLock(config.console_state_dir("n2"))
    assert probe.acquire() is None  # released when the command ended
    probe.release()


# the command line
def test_settle_joins_the_exclusive_group_and_reaches_run_settle(monkeypatch):
    calls = {}
    monkeypatch.setattr("threeds_mcp.rosalina.updatecmds.run_settle", lambda *a, **k: calls.setdefault("settle", k) and 0)
    monkeypatch.setattr("threeds_mcp.config.read_rosalina_key", lambda *a: None)
    assert main(["rosalina", "update", "--settle"]) == 0 and calls["settle"]["console_id"] is None and calls["settle"]["target"] is None
    for other in ("--record-running", "--clear-stop"):
        with pytest.raises(SystemExit) as caught:
            main(["rosalina", "update", "--settle", other])
        assert caught.value.code == 2


def test_the_guard_texts_name_a_command_that_exists(capsys):
    with pytest.raises(SystemExit):
        main(["rosalina", "update", "--help"])
    assert "--settle" in capsys.readouterr().out
