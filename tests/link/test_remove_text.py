"""`3ds-mcp rosalina remove` (N1 text): an ERR NOT_PAIRED reply came back after the request went out, so the text must not
say nothing was sent. Scripted console, throwaway key."""

import io

import pytest

from tests.link.waitclock import WaitClock
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.rosalina.remove import run_remove
from tests.link.scripted import ScriptedConsole, status_payload

KEY = bytes(range(10, 42))


def test_err_reply_after_a_send_does_not_say_nothing_was_sent():
    console = ScriptedConsole(KEY, lambda c: c.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload()), frames.T_SELF_REMOVE: lambda c, f: c.err(int(frames.ErrorCode.NOT_PAIRED), 0)}))
    try:
        out, err = io.StringIO(), io.StringIO()
        target = link.LinkTarget("127.0.0.1", KEY, console.port)
        code = run_remove(out, err, target=target, assume_yes=True,
                          link_factory=lambda t: link.Link(t, clock=WaitClock(200.0), io_timeout=5.0))
        text = out.getvalue() + err.getvalue()
        assert code == 1 and "nothing was sent" not in text, text
        assert "not_paired" in text and "after the request" in text and "refused" not in text and KEY.hex() not in text
    finally:
        console.stop()


def test_refused_text_says_nothing_was_sent(isolated_env):
    from threeds_mcp.link.client import ResultKind, Settled

    class Fake:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read_only(self, role, call):  # run_remove reads STATUS first (AU4a)
            return Settled(ResultKind.OK, "ok", "console_reply", value=frames.decode_status(status_payload()))

        def self_remove(self):
            return Settled(ResultKind.REFUSED, "link_not_paired", "none", "no key")

    out, err = io.StringIO(), io.StringIO()
    code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, 1), assume_yes=True, link_factory=lambda t: Fake())
    assert code == 2 and "refused (link_not_paired); nothing was sent:" in err.getvalue() and "nothing changed" not in err.getvalue(), err.getvalue()


def test_ctrl_c_during_the_settle_latches_and_prints_unknown(isolated_env):
    from threeds_mcp.config import state_dir
    from threeds_mcp.link.client import ResultKind, Settled
    from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE

    class Fake:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read_only(self, role, call):  # run_remove reads STATUS first (AU4a)
            return Settled(ResultKind.OK, "ok", "console_reply", value=frames.decode_status(status_payload()))

        def self_remove(self):
            raise KeyboardInterrupt

    out, err = io.StringIO(), io.StringIO()
    code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, 1), assume_yes=True, link_factory=lambda t: Fake())
    assert code == 1 and "UNKNOWN" in err.getvalue() and "interrupted" in err.getvalue(), err.getvalue()
    assert (state_dir() / PENDING_LATCH_FILE).exists() and KEY.hex() not in err.getvalue()


# ---- AU4a a7: a trial in progress, or a STATUS that cannot be read, sends nothing ------------------------------------------
TRIAL_KEY = KEY
CAPS_TRIAL = 3 | 1 << 16


def remove_with(status_handler, types):
    """run_remove against a console with the trial bit; ``types`` collects the type of every frame it receives."""
    def seen(handler):
        def wrapped(c, f):
            types.append(f.type)
            handler(c, f)
        return wrapped

    console = ScriptedConsole(KEY, lambda c: c.serve({frames.T_STATUS: seen(status_handler), frames.T_SELF_REMOVE: seen(lambda c, f: c.ok()),
                                                      frames.T_OP_QUERY: lambda c, f: c.ok(bytes([2]))}), caps=CAPS_TRIAL)
    try:
        out, err = io.StringIO(), io.StringIO()
        code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, console.port), assume_yes=True,
                          link_factory=lambda t: link.Link(t, clock=WaitClock(200.0), io_timeout=5.0))
        return code, out.getvalue(), err.getvalue()
    finally:
        console.stop()


def trial_status(state, **kw):
    return status_payload(trial={"trial_state": int(state), **kw})


def test_remove_in_a_trial_sends_nothing_and_says_what_to_do():
    types: list[int] = []
    code, out, err = remove_with(lambda c, f: c.ok(trial_status(frames.TrialState.PENDING)), types)
    assert code == 2 and frames.T_SELF_REMOVE not in types, (code, types)
    assert "still being tried on the console" in err and "A keeps this module, X goes back" in err and "done" not in out


def test_remove_with_a_status_that_cannot_be_read_sends_nothing():
    types: list[int] = []

    def lost(c, f):
        raise ConnectionError

    code, out, err = remove_with(lost, types)
    assert code == 2 and frames.T_SELF_REMOVE not in types, (code, types)
    assert "could not be read" in err and "nothing was sent" in err


def test_remove_with_no_trial_open_goes_ahead():
    types: list[int] = []
    code, out, err = remove_with(lambda c, f: c.ok(trial_status(frames.TrialState.NONE)), types)
    assert code == 0 and frames.T_SELF_REMOVE in types, (code, err)


def test_a_status_without_the_trial_state_from_a_console_that_has_the_capability_sends_nothing(isolated_env):
    """m12: the module would refuse by itself; the Mac does not send. A console without the capability (old module) goes on as before."""
    for caps, sends in ((3 | link.CAP_TRIAL_UPDATE, False), (3, True)):
        removed: list[int] = []
        console = ScriptedConsole(KEY, lambda c: c.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload()),
                                                          frames.T_SELF_REMOVE: lambda c, f: removed.append(1) or c.ok()}), caps=caps)
        if caps & link.CAP_TRIAL_UPDATE:  # a payload too short for the trial bytes: the trial state reads as None
            pass
        try:
            out, err = io.StringIO(), io.StringIO()
            code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, console.port), assume_yes=True,
                              link_factory=lambda t: link.Link(t, clock=WaitClock(200.0), io_timeout=5.0))
            assert bool(removed) is sends, (caps, code, err.getvalue())
            if not sends:
                assert code == 2 and "update state could not be read" in err.getvalue()
        finally:
            console.stop()


# ---- SITFIX M3: a set latch or a console held elsewhere stops the removal before anything is sent ---------------------------------
def _remove_scripted():
    return ScriptedConsole(KEY, lambda c: c.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload()), frames.T_SELF_REMOVE: lambda c, f: c.ok()}))


def _remove_run(console, **kw):
    out, err = io.StringIO(), io.StringIO()
    code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, console.port), assume_yes=True,
                      link_factory=lambda t: link.Link(t, clock=link.Clock(200.0), io_timeout=5.0), **kw)
    return code, out.getvalue(), err.getvalue()


@pytest.mark.parametrize("kind", ["pending", "guard", "unreadable"])
def test_remove_at_a_set_latch_sends_nothing_and_leaves_the_latch_as_it_was(isolated_env, kind):
    from tests.rosalina.test_consolehold import lock_is_free, plant
    from threeds_mcp.config import state_dir

    path = plant(state_dir(), kind)
    before = path.read_bytes()
    console = _remove_scripted()
    try:
        code, out, err = _remove_run(console)
        assert code == 2 and "locked after an unclear answer" in err and "Nothing was sent." in err, (out, err)
        assert console.connections == [] and path.read_bytes() == before and "done:" not in out and lock_is_free(state_dir())
    finally:
        console.stop()


def test_remove_while_another_session_holds_the_console_sends_nothing(isolated_env):
    from threeds_mcp.config import state_dir
    from threeds_mcp.server.machinelock import MachineLock

    other = MachineLock(state_dir())
    assert other.acquire() is None
    console = _remove_scripted()
    try:
        code, out, err = _remove_run(console)
        assert code == 2 and "another session holds the console" in err and console.connections == []
        assert other.held
    finally:
        other.release()
        console.stop()


def test_remove_frees_the_lock_after_a_normal_run_an_unknown_one_and_ctrl_c(isolated_env, tmp_path):
    from tests.rosalina.test_consolehold import lock_is_free
    from threeds_mcp.config import state_dir
    from threeds_mcp.link.client import ResultKind, Settled

    console = _remove_scripted()
    try:
        assert _remove_run(console)[0] == 0 and lock_is_free(state_dir())
    finally:
        console.stop()

    class Fake:
        def __init__(self, ending):
            self.ending = ending

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read_only(self, role, call):
            return Settled(ResultKind.OK, "ok", "console_reply", value=frames.decode_status(status_payload()))

        def self_remove(self):
            if self.ending is None:
                raise KeyboardInterrupt
            return self.ending

    for number, ending in enumerate((None, Settled(ResultKind.UNKNOWN, "unsettled", "none", "no answer"))):
        folder = tmp_path / f"round{number}"  # each round has its own state folder: no latch is ever removed to make room
        err = io.StringIO()
        code = run_remove(io.StringIO(), err, target=link.LinkTarget("127.0.0.1", KEY, 1), assume_yes=True,
                          link_factory=lambda t, e=ending: Fake(e), latch_dir=folder)
        assert code == 1 and "UNKNOWN" in err.getvalue() and lock_is_free(folder)
