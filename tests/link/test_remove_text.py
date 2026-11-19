"""`3ds-mcp rosalina remove` (N1 text): an ERR NOT_PAIRED reply came back after the request went out, so the text must not
say nothing was sent. Scripted console, throwaway key."""

import io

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
                          link_factory=lambda t: link.Link(t, clock=link.Clock(200.0), io_timeout=5.0))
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

        def self_remove(self):
            return Settled(ResultKind.REFUSED, "link_not_paired", "none", "no key")

    out, err = io.StringIO(), io.StringIO()
    code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, 1), assume_yes=True, link_factory=lambda t: Fake())
    assert code == 2 and "refused (link_not_paired); nothing was sent:" in err.getvalue() and "nothing changed" not in err.getvalue(), err.getvalue()


def test_ctrl_c_during_the_settle_latches_and_prints_unknown(isolated_env):
    from threeds_mcp.config import state_dir
    from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE

    class Fake:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def self_remove(self):
            raise KeyboardInterrupt

    out, err = io.StringIO(), io.StringIO()
    code = run_remove(out, err, target=link.LinkTarget("127.0.0.1", KEY, 1), assume_yes=True, link_factory=lambda t: Fake())
    assert code == 1 and "UNKNOWN" in err.getvalue() and "interrupted" in err.getvalue(), err.getvalue()
    assert (state_dir() / PENDING_LATCH_FILE).exists() and KEY.hex() not in err.getvalue()
