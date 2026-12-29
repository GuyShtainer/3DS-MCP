"""AU4c2: `3ds-mcp rosalina update --apply` (f10): what it refuses before any frame, and one run through it, against the stateful
scripted console. Every state folder is temporary."""

import io
import os
import signal
import threading
import time
import warnings

import pytest

from tests.rosalina.approve import list_builds
from tests.rosalina.test_update_run import OLD_BUILD, NEW_BUILD, World, short_watch  # noqa: F401 - short_watch is autouse
from tests.rosalina.test_install import pinned_cap  # noqa: F401 - autouse
from threeds_mcp import config
from threeds_mcp.cli import main
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.frames import TrialState as S
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.rosalina import autoupdate, updatecmds
from threeds_mcp.rosalina.ledger import LedgerError, LedgerStore
from threeds_mcp.rosalina.update import run_update
from threeds_mcp.server import latchfiles
from threeds_mcp.server.machinelock import MachineLock


@pytest.fixture
def made(tmp_path, monkeypatch):
    worlds = []

    def build(cid=config.ONE_CONSOLE_ID):
        w = World(tmp_path / cid, cid)
        worlds.append(w)
        list_builds(monkeypatch, tmp_path, w.build)  # --apply takes only a listed build
        return w

    yield build
    for w in worlds:
        for lk in w.links:
            lk.close()
        w.sim.stop()


def apply(w, *, typed=None, tty=True, cid=None, sitting=False, no_commit=False):
    out, err = io.StringIO(), io.StringIO()
    asked = []

    def ask(prompt):
        asked.append(prompt)
        return w.build.sha256[:8] if typed is None else typed

    code = updatecmds.run_apply(out, err, target=w.sim.target(), set_name="auto-pack", build_dir=w.build_dir, console_id=cid,
                                sitting=sitting, no_commit=no_commit, ask=ask, is_tty=tty,
                                link_factory=lambda t: w.link(), now=lambda: 1_700_000_000.0)
    return code, out.getvalue(), err.getvalue(), asked


def nothing_sent(w):
    return w.sim.seen == [] or all(n in ("STATUS", "PING") for n in w.sim.seen) and w.sim.count("APPLY") == 0


# AU4FIX2 step 10 (minors 8 to 12): words and exit codes
def broken(*_args, **_kwargs):
    raise LedgerError("the ledger could not be written")


def apply_answers(w, code, then=None):
    w.sim.modes["APPLY"] = [("err", code, 0)]
    if then is not None:
        w.sim.hooks["APPLY"] = then


NOT_WRITTEN = "the record on this Mac could not be written (LedgerError); run `--settle` again."


def test_m10_a_stuck_end_that_cannot_be_recorded_keeps_its_words(made, monkeypatch):
    w = made()
    apply_answers(w, frames.ErrorCode.IO, lambda s: setattr(s, "state", int(S.STUCK)))
    monkeypatch.setattr(autoupdate, "write_end", broken)
    code, out, err, _asked = apply(w)
    assert code == 1 and "changes nothing more by itself" in out + err and NOT_WRITTEN in out + err and "broke off" not in out + err, (out, err)


def test_m10_a_record_that_cannot_be_cleared_keeps_its_words(made, monkeypatch):
    w = made()
    apply_answers(w, frames.ErrorCode.POLICY)
    monkeypatch.setattr(LedgerStore, "clear_open", broken)
    code, out, err, _asked = apply(w)
    assert code == 1 and "nothing was replaced" in out + err and NOT_WRITTEN in out + err, (out, err)


def test_m10_a_record_that_cannot_be_opened_says_nothing_was_replaced(made, monkeypatch):
    w = made()
    monkeypatch.setattr(LedgerStore, "open_update", broken)
    code, out, err, _asked = apply(w)
    assert code == 1 and "nothing was replaced" in out + err and "nothing was sent" not in out + err, (out, err)
    assert w.sim.count("SELF_UPDATE") == 1 and w.sim.count("APPLY") == 0


def test_m10_no_room_to_stage_exits_1_because_the_frame_went_out(made):
    w = made()
    w.sim.modes["SELF_UPDATE"] = [("err", frames.ErrorCode.LOW_MEMORY, 0)]
    code, out, err, _asked = apply(w)
    assert code == 1 and "shut the Rosalina menu" in out + err and w.sim.count("SELF_UPDATE") == 1, (out, err)


def test_m10_an_unreadable_state_before_the_stage_exits_2(made):
    w = made()
    w.sim.modes["STATUS"] = ["drop"]
    code, out, err, _asked = apply(w)
    assert code == 2 and "could not be read; nothing was sent" in out + err and w.sim.count("SELF_UPDATE") == 0, (out, err)


def test_m10_a_keep_awake_refused_after_the_stage_exits_1(made, monkeypatch):
    w = made()
    refused = link.Settled(ResultKind.REFUSED, "latched", "nothing_sent", "refused")
    monkeypatch.setattr(link.Link, "keep_awake", lambda *_a, **_k: refused)
    code, out, err, _asked = apply(w)
    assert code == 1 and w.sim.count("SELF_UPDATE") == 1, (out, err)


def test_m10_a_break_at_the_stage_says_no_record_was_opened(made, monkeypatch):
    w = made()

    def cut(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(FsOps, "self_update", cut)
    code, out, err, _asked = apply(w)
    assert code == 1 and "no update record was opened; check the console, then clear the latch" in out + err, (out, err)
    assert "kept open" not in out + err and "`3ds-mcp guard`, then c" in out + err


def test_m10_the_latched_refusal_names_the_guard_window(made):
    w = made()
    latchfiles.write_pending("test", config.console_state_dir(config.ONE_CONSOLE_ID), console_id=config.ONE_CONSOLE_ID)
    code, out, err, _asked = apply(w)
    assert code == 2 and "`3ds-mcp guard`, then c" in err and "by hand" not in err, (out, err)


# f10
def test_f10_no_terminal_exits_2_and_sends_nothing(made):
    w = made()
    code, _out, err, asked = apply(w, tty=False)
    assert code == 2 and "needs a person at a Terminal; nothing was sent" in err and asked == [] and w.sim.seen == []


def test_f10_wrong_digits_exit_2_and_no_apply(made):
    w = made()
    code, out, err, _asked = apply(w, typed="deadbeef")
    assert code == 2 and "not typed exactly" in err and w.sim.count("APPLY") == 0 and w.sim.count("SELF_UPDATE") == 0
    assert "lid open, on the charger" in out and "goes back by itself" in out and f"build {NEW_BUILD}" in out


def test_f10_a_latch_file_exits_2_and_sends_nothing(made):
    w = made()
    latchfiles.write_pending("test", config.console_state_dir(config.ONE_CONSOLE_ID), console_id=config.ONE_CONSOLE_ID)
    code, _out, err, asked = apply(w)
    assert code == 2 and "Nothing was sent" in err and asked == [] and w.sim.seen == []


def test_f10_a_lock_held_by_another_process_exits_2_and_the_consoles_own_folder_is_the_one_taken(made):
    w = made("n2")
    holder = MachineLock(config.console_state_dir("n2"))
    assert holder.acquire() is None
    try:
        code, _out, err, _a = apply(w, cid="n2")
        assert code == 2 and "another session holds the console" in err and "n3ds_release" in err and w.sim.seen == []
    finally:
        holder.release()
    first = MachineLock(config.console_state_dir("n1"))  # the first console's folder is held: n2 goes on
    assert first.acquire() is None
    try:
        code, out, _err, _a = apply(w, cid="n2")
        assert code == 0 and "runs and is kept" in out and w.ledger().running.build == NEW_BUILD
    finally:
        first.release()
    probe = MachineLock(config.console_state_dir("n2"))
    assert probe.acquire() is None  # released when the command ended
    probe.release()


def test_f10_no_commit_is_only_for_a_sitting(made):
    w = made()
    code, _out, err, _a = apply(w, no_commit=True)
    assert code == 2 and "--no-commit" in err and w.sim.seen == []


def test_a_failed_run_exits_1_with_its_code(made):
    w = made()
    w.sim.modes["REBOOT"] = [("err", 15, 0)]
    code, _out, err, _a = apply(w)
    assert code == 1 and "restart_not_taken" in err


# the command line
def test_apply_sitting_and_no_commit_reach_run_apply(monkeypatch):
    calls = {}
    monkeypatch.setattr("threeds_mcp.rosalina.updatecmds.run_apply", lambda *a, **k: calls.setdefault("apply", k) and 0)
    monkeypatch.setattr("threeds_mcp.config.read_rosalina_key", lambda *a: None)
    assert main(["rosalina", "update", "--apply", "--set", "x", "--sitting", "--no-commit"]) == 0
    assert calls["apply"]["sitting"] and calls["apply"]["no_commit"] and calls["apply"]["target"] is None and calls["apply"]["set_name"] == "x"


def test_apply_cannot_join_the_other_update_commands():
    with pytest.raises(SystemExit):
        main(["rosalina", "update", "--apply", "--settle"])


def test_apply_hands_the_configured_consoles_id_to_the_run_so_its_latch_lands_in_its_own_folder(made, monkeypatch):
    w = made("n2")
    real = autoupdate.FsOps.update_apply

    def broken(self, *a, **k):
        real(self, *a, **k)
        raise RuntimeError("boom")

    monkeypatch.setattr(autoupdate.FsOps, "update_apply", broken)
    code, _out, err, _a = apply(w, cid="n2")
    assert code == 1 and "interrupted" in err
    assert latchfiles.read_latch(config.console_state_dir("n2")) is not None
    entries = latchfiles.read_entries(config.console_state_dir("n2") / latchfiles.PENDING_LATCH_FILE)
    assert [e.id for e in entries] == ["n2"]  # the entry names the configured console, not the default n1
    assert latchfiles.read_latch(config.console_state_dir("n1")) is None


def test_the_joined_run_holds_the_console_lock_and_still_goes_end_to_end_with_the_staging_command_guarded(made, monkeypatch):
    """SITFIX M3: the plain staging command now takes the console lock itself. The joined run holds that lock and sends its frames through
    `autoupdate.run_flow`, never through `run_update`: it must not be refused by its own lock, and the lock is free when it ends."""
    from tests.rosalina.test_consolehold import lock_is_free

    seen_hold: list[bool] = []
    real_flow = updatecmds.autoupdate.run_flow

    def spy(*a, **k):
        seen_hold.append(MachineLock(config.console_state_dir(config.ONE_CONSOLE_ID)).acquire() is not None)  # a second taker is refused
        return real_flow(*a, **k)

    monkeypatch.setattr(updatecmds.autoupdate, "run_flow", spy)
    monkeypatch.setattr("threeds_mcp.rosalina.update.run_update", lambda *a, **k: pytest.fail("the joined run never calls the plain staging"))
    w = made()
    code, out, err, _asked = apply(w)
    assert code == 0, (out, err)
    assert seen_hold == [True] and w.sim.count("APPLY") == 1
    assert lock_is_free(config.console_state_dir(config.ONE_CONSOLE_ID))


# AU4FIX2 M5: a closed Terminal (SIGHUP) or SIGTERM ends like Ctrl-C: UNKNOWN, latch, the update record kept
STOPS = [signal.SIGHUP, signal.SIGTERM]


@pytest.fixture(autouse=True)
def hangup_not_ignored():
    """These tests are about a SIGHUP that would kill the run; a suite started with ``nohup`` ignores it."""
    before = signal.signal(signal.SIGHUP, signal.SIG_DFL)
    yield
    signal.signal(signal.SIGHUP, before)


def signal_at(w, frame, sig, command):
    """Run ``command`` in a forked child and send ``sig`` to that child once the console has read ``frame`` (its reply is held
    until then). Returns the child's exit code, or minus the signal that killed it."""
    seen, release = threading.Event(), threading.Event()
    w.sim.hooks[frame] = lambda _s: (seen.set(), release.wait(30))
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # the scripted console's threads stay in the parent
        pid = os.fork()
    if pid == 0:
        code = 99
        try:
            code = command()
        finally:
            os._exit(code)
    status = None
    try:
        assert seen.wait(30), f"the child never sent {frame}"
        os.kill(pid, sig)
        end = time.monotonic() + 60
        while status is None and time.monotonic() < end:
            done, raw = os.waitpid(pid, os.WNOHANG)
            status = raw if done else None
            time.sleep(0.02)
    finally:
        release.set()
        if status is None:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
    assert status is not None, "the child did not end"
    return os.waitstatus_to_exitcode(status)


@pytest.mark.parametrize("sig", STOPS)
def test_m5_a_stop_signal_during_the_apply_latches_and_keeps_the_record_open(made, sig):
    w = made()
    code = signal_at(w, "APPLY", sig, lambda: apply(w)[0])
    assert code == 1
    assert latchfiles.read_latch(config.console_state_dir(config.ONE_CONSOLE_ID)) is not None and w.ledger().open is not None


@pytest.mark.parametrize("sig", STOPS)
def test_m5_a_stop_signal_latches_the_staging_command_that_runs_under_a_held_lock(made, sig):
    w = made()
    directory = config.console_state_dir(config.ONE_CONSOLE_ID)

    def stage():
        lock = MachineLock(directory)
        assert lock.acquire() is None
        return run_update(io.StringIO(), io.StringIO(), target=w.sim.target(), build_dir=w.build_dir, set_name="auto-pack",
                          link_factory=lambda _t: w.link(), latch_dir=directory, held_lock=lock)

    assert signal_at(w, "SELF_UPDATE", sig, stage) == 1
    assert latchfiles.read_latch(directory) is not None


def test_m5_a_second_ctrl_c_while_the_latch_is_written_does_not_lose_it(made, monkeypatch):
    w = made()
    real_apply, real_write = autoupdate.FsOps.update_apply, latchfiles.write_pending

    def broken(self, *a, **k):
        real_apply(self, *a, **k)
        raise KeyboardInterrupt

    def interrupted_write(*a, **k):
        signal.raise_signal(signal.SIGINT)
        return real_write(*a, **k)

    monkeypatch.setattr(autoupdate.FsOps, "update_apply", broken)
    monkeypatch.setattr(latchfiles, "write_pending", interrupted_write)
    before = signal.getsignal(signal.SIGINT)
    try:
        code, _out, err, _a = apply(w)
    except KeyboardInterrupt:
        pytest.fail("the second Ctrl-C got out before the latch was written")
    assert code == 1 and "interrupted" in err
    assert latchfiles.read_latch(config.console_state_dir(config.ONE_CONSOLE_ID)) is not None
    assert signal.getsignal(signal.SIGINT) is before


class Gone(io.StringIO):
    """A Terminal that was closed: every write fails from the moment the apply is announced."""

    def __init__(self, shared):
        super().__init__()
        self.shared = shared

    def write(self, text):
        if "applying" in text:
            self.shared["gone"] = True
        if self.shared.get("gone"):
            raise OSError(5, "Input/output error")
        return super().write(text)


def test_m5_output_that_can_no_longer_be_written_still_ends_latched_with_exit_1(made):
    w = made()
    shared: dict = {}
    code = updatecmds.run_apply(Gone(shared), Gone(shared), target=w.sim.target(), set_name="auto-pack", build_dir=w.build_dir,
                                ask=lambda _p: w.build.sha256[:8], is_tty=True, link_factory=lambda _t: w.link(),
                                now=lambda: 1_700_000_000.0)
    assert code == 1
    assert latchfiles.read_latch(config.console_state_dir(config.ONE_CONSOLE_ID)) is not None and w.ledger().open is not None


@pytest.mark.parametrize("raises", [False, True])
def test_m5_the_signal_handlers_are_set_for_the_run_and_put_back(made, monkeypatch, raises):
    w = made()
    before = [signal.getsignal(s) for s in STOPS]
    during = []
    real = autoupdate.run_flow

    def spy(*a, **k):
        during.extend(signal.getsignal(s) for s in STOPS)
        if raises:
            raise RuntimeError("boom")
        return real(*a, **k)

    monkeypatch.setattr(autoupdate, "run_flow", spy)
    if raises:
        with pytest.raises(RuntimeError):
            apply(w)
    else:
        assert apply(w)[0] == 0
    assert all(d is not b for d, b in zip(during, before, strict=True))
    assert [signal.getsignal(s) for s in STOPS] == before


def test_m5_a_run_outside_the_main_thread_sets_no_handler_and_still_runs(made):
    w = made()
    codes: list[int] = []
    worker = threading.Thread(target=lambda: codes.append(apply(w)[0]))
    worker.start()
    worker.join(120)
    assert codes == [0]


# AU4FIX2 M4: the latch is looked at under the console's lock
def test_m4_a_latch_written_just_before_the_lock_was_taken_stops_the_run(made, monkeypatch):
    w = made()
    real = updatecmds._locked

    def another_run_ended_unknown(cid):  # it held the lock, wrote its latch and let go, just before this run takes it
        latchfiles.write_pending("another run", config.console_state_dir(cid), console_id=cid)
        return real(cid)

    monkeypatch.setattr(updatecmds, "_locked", another_run_ended_unknown)
    code, _out, err, asked = apply(w)
    assert code == 2 and "another run" in err and "Nothing was sent" in err and asked == [] and w.sim.seen == []
    probe = MachineLock(config.console_state_dir(config.ONE_CONSOLE_ID))
    assert probe.acquire() is None  # the refusal let the lock go
    probe.release()


def test_m4_the_consoles_lock_is_held_to_the_last_ledger_write(made, monkeypatch):
    w = made()
    real = autoupdate.write_end
    refused: list[bool] = []

    def spy(*a, **k):
        refused.append(MachineLock(config.console_state_dir(config.ONE_CONSOLE_ID)).acquire() is not None)
        return real(*a, **k)

    monkeypatch.setattr(autoupdate, "write_end", spy)
    assert apply(w)[0] == 0
    assert refused == [True]


def test_apply_refuses_a_build_that_is_not_on_the_approved_list(made, monkeypatch, tmp_path):
    w = made()
    list_builds(monkeypatch, tmp_path)  # an empty list
    code, _out, err, asked = apply(w)
    assert code != 0 and "approved" in err and asked == [] and w.sim.count("SELF_UPDATE") == 0, (code, err)
