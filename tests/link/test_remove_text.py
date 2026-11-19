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
