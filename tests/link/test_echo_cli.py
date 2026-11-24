"""tools/echo_test.py against the C fake console (H2-GAPS 1.7 tests 10 to 12). The guard and the edges log are fakes."""

from __future__ import annotations

import importlib.util
import io
import json
import random
import sys
from pathlib import Path

import anyio
import pytest

from tests.fakes.echo import FakeClock, FakeEdges, FakeGuard, FakeLoad
from threeds_mcp.link import client as link
from threeds_mcp.link import frames

TOOL = Path(__file__).resolve().parents[2] / "tools" / "echo_test.py"
_spec = importlib.util.spec_from_file_location("echo_test_tool", TOOL)
assert _spec is not None and _spec.loader is not None
tool = importlib.util.module_from_spec(_spec)
sys.modules["echo_test_tool"] = tool
_spec.loader.exec_module(tool)

KEY = bytes(range(32))


def target_for(monkeypatch: pytest.MonkeyPatch, port: int) -> link.LinkTarget:
    target = link.LinkTarget("127.0.0.1", KEY, port)
    monkeypatch.setattr(link, "default_link_target", lambda: target)
    return target


def bare_link(target: link.LinkTarget) -> link.Link:
    return link.Link(target, neutral_step=lambda: 3)  # no UDP in a test


def disarm(tmp_path: Path) -> tuple[int, str]:
    out = io.StringIO()
    code = tool.main(["disarm"], link_factory=bare_link, latch_dir=tmp_path, out=out)
    return code, out.getvalue()


# 10
def test_disarm_stops_what_the_link_started(fake, monkeypatch, tmp_path):
    console = fake("--arm")
    target = target_for(monkeypatch, console.port)
    lk = link.Link(target)
    try:
        assert lk.arm(1).kind.name == "OK"
        assert lk.read_only(frames.ROLE_CONTROL, lambda c: c.status_info()).value.input_arm == 2
    finally:
        lk.close()
    code, text = disarm(tmp_path)
    assert code == 0, text
    assert "before: STATUS byte 110 (input) = 2" in text and "after:  STATUS byte 110 (input) = 0" in text


def test_disarm_with_nothing_armed_says_so(fake, monkeypatch, tmp_path):
    target_for(monkeypatch, fake("--arm").port)
    code, text = disarm(tmp_path)
    assert code == 0 and "nothing was the link's" in text


def test_a_lost_disarm_reply_is_unknown_and_latches(fake, monkeypatch, tmp_path):
    # the connection is cut after five frames (HELLO_R, AUTH_R, three STATUS reads): the DISARM's reply is lost and the console cannot say what became of it
    console = fake("--arm", "--arm-byte-input", "2", "--drop-after-frame", "5")
    target_for(monkeypatch, console.port)
    code, text = disarm(tmp_path)
    assert code == 3 and "UNKNOWN" in text, text
    from threeds_mcp.server import latchfiles  # noqa: PLC0415

    assert (latchfiles.read_latch(tmp_path) or "").startswith("echo-test disarm")


class _RefusingReread:
    """A Link whose ``n``-th ``read_only`` is REFUSED (a connect failure), the rest are the real thing."""

    def __init__(self, real: link.Link, n: int) -> None:
        self._real, self._n, self.calls = real, n, 0

    def read_only(self, role, call):  # noqa: ANN001, ANN201
        self.calls += 1
        if self.calls == self._n:
            return link.Settled(link.ResultKind.REFUSED, "unreachable", "nothing_sent", "the console did not answer the connect")
        return self._real.read_only(role, call)

    def __getattr__(self, name: str):  # noqa: ANN204
        return getattr(self._real, name)


def test_a_refused_reread_after_a_good_disarm_is_failed_not_refused(fake, monkeypatch, tmp_path):
    # read 1 = before, read 2 = the release's look, read 3 = its re-read after the DISARM: that one is REFUSED
    target = target_for(monkeypatch, fake("--arm").port)
    lk = link.Link(target)
    try:
        assert lk.arm(1).kind.name == "OK"
    finally:
        lk.close()
    out = io.StringIO()
    code = tool.main(["disarm"], link_factory=lambda t: _RefusingReread(bare_link(t), 3), latch_dir=tmp_path, out=out)
    text = out.getvalue()
    assert code == 1 and text.count("REFUSED") == 0 and "FAILED unreachable" in text and text.count("unreachable") == 1 and "was stopped" in text, (code, text)


# 11
class SlowGuard(FakeGuard):
    """Each press yields for 1 ms of real time and no longer: the shorter the wait, the more presses a round gets, so a fast host does not
    starve the run of presses inside the windows (a long wait per press cuts the presses per round). Not 0: then the fake clock outruns the
    load thread by thousands of presses and the step guard reads the huge gap."""

    async def play(self, steps):  # noqa: ANN001, ANN201
        await anyio.sleep(0.001)
        return await super().play(steps)


def test_run_with_the_shots_load_against_the_fake_console(fake, monkeypatch, tmp_path):
    console = fake("--fmt", "1", "--arm", "--arm-hand", "1")  # BGR8 (24-bit): 518400 B a pair; input is on (by hand): STATUS byte 110 reads 1
    target_for(monkeypatch, console.port)
    clock = FakeClock()
    guard = SlowGuard(clock)
    edges = FakeEdges(clock, guard, FakeLoad(clock), random.Random(3))
    out_dir, out = tmp_path / "o", io.StringIO()
    code = tool.main(["run", "--load", "shots", "--seed", "5", "--out", str(out_dir)], guard=guard, read_edges=edges.read,
                     clock=clock.now, sleep=clock.sleep, latch_dir=tmp_path, out=out)  # fmt: skip
    text = out.getvalue()
    assert code == 0, text
    assert "bytes/round=8294400" in text  # the sheet checks the line against the row's 8 MB
    assert "127.0.0.1" not in text and str(console.port) not in text and KEY.hex() not in text  # 12: the host never shows
    summary = json.loads((out_dir / "echo-summary.json").read_text())
    assert summary["kind"] == "OK" and summary["seed"] == 5
    assert "step_ms" in summary and "step_ms=" in text
    assert summary["load"]["shots_per_round"] == 16 and summary["load"]["bytes_per_round"] == 16 * 518_400 == 8_294_400
    header = (out_dir / "echo.csv").read_text().splitlines()[0]
    assert header == "phase,i,sent_ms,edge_ms,d_ms,resid_ms"


def test_run_get_form_is_refused_while_the_fake_has_no_files(fake, monkeypatch, tmp_path):
    target_for(monkeypatch, fake("--fmt", "2", "--arm", "--arm-hand", "1").port)
    clock = FakeClock()
    guard = FakeGuard(clock)
    edges = FakeEdges(clock, guard, FakeLoad(clock), random.Random(3))
    out = io.StringIO()
    code = tool.main(["run", "--load", "get", "--path", "/echo-load-8m.bin"], guard=guard, read_edges=edges.read, clock=clock.now,
                     sleep=clock.sleep, latch_dir=tmp_path, out=out)  # fmt: skip
    assert code == 2 and "load_unavailable" in out.getvalue() and guard.plays == []


# 12
def test_argv_and_exit_codes(monkeypatch, tmp_path):
    parser = tool.build_parser()
    args = parser.parse_args(["run", "--load", "get", "--path", "/x", "--presses", "40", "--seed", "9"])
    assert (args.load, args.path, args.presses, args.seed) == ("get", "/x", 40, 9)
    assert parser.parse_args(["run"]).load == "shots" and parser.parse_args(["disarm"]).cmd == "disarm"
    with pytest.raises(SystemExit):
        parser.parse_args(["run", "--load", "tree"])
    assert tool.echo.EXIT_CODES == {"OK": 0, "FAILED": 1, "REFUSED": 2, "UNKNOWN": 3}
    monkeypatch.setattr(link, "default_link_target", lambda: None)
    for argv in (["run"], ["disarm"]):
        out = io.StringIO()
        assert tool.main(argv, latch_dir=tmp_path, out=out) == 2 and "not_paired" in out.getvalue()
    out = io.StringIO()
    assert tool.main(["run", "--presses", "2"], out=out) == 2
