"""M3 (SITFIX step 2): the writing commands stop at a set latch or a console held elsewhere, and keep the machine lock for their whole
body. This file holds the context manager itself and the helpers the command tests share. Nothing here clears a latch."""

from __future__ import annotations

import json
import signal
from pathlib import Path

import pytest

from threeds_mcp.server import latchfiles
from threeds_mcp.server.machinelock import MachineLock

LATCH_KINDS = ["pending", "guard", "unreadable"]


def plant(folder: Path, kind: str) -> Path:
    """Put one latch record in ``folder`` the way the server or a command would, and return the file."""
    folder.mkdir(parents=True, exist_ok=True)
    if kind == "pending":
        return latchfiles.write_pending("a test latch", folder)
    path = folder / (latchfiles.GUARD_LATCH_FILE if kind == "guard" else latchfiles.PENDING_LATCH_FILE)
    path.write_text(json.dumps({"reason": "a test latch"}) if kind == "guard" else "{ not json", encoding="utf-8")
    return path


def lock_is_free(folder: Path) -> bool:
    """True when a fresh MachineLock can take (and gives back) the console lock of ``folder``."""
    probe = MachineLock(folder)
    taken = probe.acquire() is None
    probe.release()
    return taken


def test_a_free_console_without_a_latch_yields_none_and_keeps_the_lock_for_the_body(tmp_path):
    from threeds_mcp.server.consolehold import console_hold

    with console_hold(tmp_path) as refusal:
        assert refusal is None
        assert MachineLock(tmp_path).acquire() is not None  # another holder is refused while the body runs
    assert lock_is_free(tmp_path)


def test_the_lock_is_free_again_after_an_error_or_ctrl_c_in_the_body(tmp_path):
    from threeds_mcp.server.consolehold import console_hold

    for exc in (RuntimeError("boom"), KeyboardInterrupt()):
        with pytest.raises(type(exc)), console_hold(tmp_path):
            raise exc
        assert lock_is_free(tmp_path)


@pytest.mark.parametrize("kind", LATCH_KINDS)
def test_a_set_latch_yields_the_latched_sentence_and_changes_nothing(tmp_path, kind):
    from threeds_mcp.server.consolehold import console_hold

    path = plant(tmp_path, kind)
    before = path.read_bytes()
    with console_hold(tmp_path) as refusal:
        assert refusal is not None and "locked after an unclear answer" in refusal and "Nothing was sent." in refusal
        assert "c, then y" in refusal
    assert path.read_bytes() == before and lock_is_free(tmp_path)


def test_a_console_held_elsewhere_yields_the_held_sentence_and_the_holder_keeps_it(tmp_path):
    from threeds_mcp.server.consolehold import console_hold

    other = MachineLock(tmp_path)
    assert other.acquire() is None
    try:
        with console_hold(tmp_path) as refusal:
            assert refusal == "another session holds the console; ask it to run n3ds_release. Nothing was sent."
        assert other.held and MachineLock(tmp_path).acquire() is not None
    finally:
        other.release()


def test_a_lock_the_caller_already_holds_is_used_and_left_held(tmp_path):
    """The joined update run holds the machine lock itself: a second MachineLock in the same process would refuse its own caller."""
    from threeds_mcp.server.consolehold import console_hold

    mine = MachineLock(tmp_path)
    assert mine.acquire() is None
    with console_hold(tmp_path) as refusal:  # no lock handed in: refused, which is why the caller passes its own
        assert refusal is not None and "another session holds" in refusal
    with console_hold(tmp_path, held=mine) as refusal:
        assert refusal is None and mine.held
    assert mine.held
    plant(tmp_path, "pending")
    with console_hold(tmp_path, held=mine) as refusal:  # the latch is still looked at, while holding
        assert refusal is not None and "locked after an unclear answer" in refusal
    assert mine.held
    mine.release()


def test_a_lock_file_that_cannot_be_used_is_a_sentence_never_a_go_ahead(tmp_path):
    from threeds_mcp.server.consolehold import console_hold

    blocker = tmp_path / "file"
    blocker.write_text("x")
    with console_hold(blocker / "state") as refusal:  # the folder cannot be made under a file
        assert refusal is not None and "Nothing was sent." in refusal


@pytest.fixture
def restore_stop_signals():
    before = {sig: signal.getsignal(sig) for sig in (signal.SIGHUP, signal.SIGTERM)}
    yield
    for sig, handler in before.items():
        signal.signal(sig, handler)


@pytest.mark.parametrize("at_entry, taken_over", [(signal.SIG_IGN, False), (signal.SIG_DFL, True)])
def test_an_ignored_hangup_stays_ignored_and_one_that_would_kill_raises(restore_stop_signals, at_entry, taken_over):
    from threeds_mcp.server.consolehold import TerminalClosed, stop_signals_raise

    signal.signal(signal.SIGHUP, at_entry)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    with stop_signals_raise():
        assert (signal.getsignal(signal.SIGHUP) != at_entry) is taken_over
        with pytest.raises(TerminalClosed):
            signal.raise_signal(signal.SIGTERM)
        if taken_over:
            with pytest.raises(TerminalClosed):
                signal.raise_signal(signal.SIGHUP)
        else:
            signal.raise_signal(signal.SIGHUP)  # a run started with nohup goes on
    assert signal.getsignal(signal.SIGHUP) == at_entry and signal.getsignal(signal.SIGTERM) == signal.SIG_DFL
