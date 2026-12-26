"""LF-3: the launch probe script ``probe/scripts/p04c_launch.py`` over the real console core (``fakeconsole``): the rows that need no
debugger socket (R0, R3, R5, R7, R9), the one result file per row, the refusals before anything is sent. Rows that read the
debugger's next-application port are for the sitting; the fake console has no such port."""

from __future__ import annotations

import json
import sys
import types

import pytest

from probe.scripts import _common as c
from probe.scripts import p04c_launch
from tests.link.waitclock import WaitClock
from tests.link._shared import KEY
from threeds_mcp.link import client as link

OPTS = ("--app", "--status-len", "119", "--launch-setting", "2")  # 119: STATUS carries the running title (byte 94)
HOME_OPTS = ("--app", "--status-len", "119", "--launch-setting", "2")  # (a boolean switch cannot be last)
TEST_APP = "000400000F3DE700"
APP_INT = int(TEST_APP, 16)


class Clock:
    def sleep(self, seconds: float) -> None:
        pass

    def mono(self) -> float:
        return 0.0


@pytest.fixture
def close_spy(monkeypatch):
    """LF-CLOSE: the probe never sends a close. Every way to put a T_APP_CLOSE on the wire (``Link.app_close`` and its encoder) is recorded;
    a test that names this fixture asserts the list is empty."""
    sent: list[str] = []
    monkeypatch.setattr(link.Link, "app_close", lambda self, *a, **k: sent.append("Link.app_close") or pytest.fail("the probe sent APP_CLOSE"))
    monkeypatch.setattr(link.frames, "encode_app_close", lambda *a, **k: sent.append("encode_app_close") or pytest.fail("an APP_CLOSE frame was built"))
    return sent


def run_row(fake, tmp_path, row: str, *more: str, fake_opts=OPTS, answers=None):
    f = fake(*fake_opts)
    said: list[str] = []
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return (answers or {}).get(row, "y" if "[y/n]" in prompt else "")

    deps = c.Deps(clock=Clock(), guard=types.SimpleNamespace(), ask=ask, say=said.append)
    made: list[link.Link] = []

    def factory(_probe):
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, f.port), clock=WaitClock(100.0), io_timeout=10.0, neutral_step=lambda: 3)
        made.append(lk)
        return lk

    code = p04c_launch.main(["--row", row, "--host", "127.0.0.1", "--run-dir", str(tmp_path), *more], deps, factory)
    result = json.loads((tmp_path / f"p04c_{row.lower()}.json").read_text())
    return code, result, asked


def test_r0_reads_the_running_title_zero_now_that_the_console_fills_byte_94(fake, tmp_path):
    # LF-2B F1: a launch build fills STATUS byte 94 (before, 0xFF "not read" and R0 could only say None). HOME idle reads 0.
    code, result, _ = run_row(fake, tmp_path, "R0")
    assert code == 0 and result["pass"] is True and result["running_title_is_zero"] is True, result
    assert result["status_read"] == "OK ok"
    assert "running_title" not in result and TEST_APP not in json.dumps(result)


def test_r5_launches_without_catch_then_closes(fake, tmp_path, monkeypatch, close_spy):
    # LF-2B F1: STATUS names the running title right after APP_LAUNCH (no 5 s wait), so the launch proof holds.  LF-CLOSE: the close is the
    # person's from HOME; the test stands in for it by making STATUS stop naming the app after the row's own read.
    named = iter([True])
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: next(named, False))
    code, result, _ = run_row(fake, tmp_path, "R5", "--ns-flags", "0x4", fake_opts=HOME_OPTS)
    assert code == 0 and result["pass"] is True, result
    assert result["launch"]["kind"] == "OK" and result["launch"]["value"]["caught"] is False
    assert result["close"] == {"status_gone": True, "card_gone": True} and close_spy == []


def test_r9_two_launches_and_closes_then_the_person_says_the_power_off_was_clean(fake, tmp_path, monkeypatch, close_spy):
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: False)  # the hand close happened: STATUS no longer names the app
    # the fake console never saw a close, so its app still runs and a second launch would be refused: the launches are stubbed
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: self.probe.note(name, {"kind": "OK"}) or types.SimpleNamespace(kind=link.ResultKind.OK))
    code, result, _ = run_row(fake, tmp_path, "R9", "--ns-flags", "4", fake_opts=HOME_OPTS)
    assert code == 0 and result["pass"] is True, result
    assert all(result[k]["kind"] == "OK" for k in ("launch_1", "launch_2"))
    assert result["close_1"] == result["close_2"] == {"status_gone": True, "card_gone": True} and close_spy == []


def test_r7_is_recorded_as_not_made_on_hardware(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R7")
    assert code == 0 and result["pass"] is None and "not made on hardware" in result["ledger"]


def test_rows_after_r4_need_the_winning_flags(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R5")
    assert code == 1 and "--ns-flags" in result["outcome"]


def test_another_title_is_refused_without_the_override(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R0", "--title-id", "000400000F3DE7E0")
    assert code == 1 and "test app" in result["outcome"]


def test_an_unknown_launch_stops_the_probe_and_is_recorded(fake, tmp_path):
    """No capability bit 15 is REFUSED (a result, not a stop); the stop rule fires on UNKNOWN only: pinned with the pure helper."""
    code, result, _ = run_row(fake, tmp_path, "R5", "--ns-flags", "4", fake_opts=("--status-len", "119", "--launch-setting", "2"))
    assert code == 0 and result["pass"] is False and result["launch"]["code"] == "unsupported"


def test_one_result_file_per_row(fake, tmp_path):
    for row in ("R0", "R7"):
        run_row(fake, tmp_path, row)
    assert sorted(p.name for p in tmp_path.glob("p04c_*.json")) == ["p04c_r0.json", "p04c_r7.json"]


def test_pc_of_reads_register_15_little_endian():
    regs = "00000000" * 15 + "00001000"
    assert p04c_launch.pc_of(regs.encode()) == 0x00100000
    assert p04c_launch.pc_of(b"E01") is None and p04c_launch.pc_of(b"00") is None


# ---- LF-2B: STATUS byte 94 now carries the running title; no run file may show it ----

def test_no_run_file_shows_a_title_id(tmp_path):
    from probe import runenv  # noqa: PLC0415

    known = "0004000000F3DE77"  # made up
    record = {
        "running_title": int(known, 16), "title_id": known, "title": known.lower(), "unread": None, "flag": True,
        "steps": [{"question": f"is {known} on screen?", "answer": f"yes {known.lower()}"}],
        "nested": {"x": [f"id={known};", "0000000000000000", 7]},
    }
    path = tmp_path / "r.json"
    runenv.write_json(path, record)
    text = path.read_text()
    assert known not in text and known.lower() not in text and str(int(known, 16)) not in text
    data = json.loads(text)
    assert data["running_title"] == "[a title id]" and data["title_id"] == "[a title id]" and data["unread"] is None and data["flag"] is True
    assert data["nested"]["x"] == ["id=[a title id];", "0000000000000000", 7]  # a zero register is not a title id


def test_a_probe_run_file_never_holds_the_status_title(fake, tmp_path, monkeypatch):
    seen = {}

    def leaky(r):  # a row that records what STATUS says the way a careless probe would
        status = r.lk.read_only(p04c_launch.frames.ROLE_CONTROL, lambda client: client.status_info())
        seen["title"] = status.value.running_title
        r.probe.note("status_title", status.value.running_title)
        r.probe.note("status_text", f"title {status.value.running_title:016X}")
        p04c_launch.finish(r.probe, True, "leaky")

    monkeypatch.setitem(p04c_launch.ROW_FUNCS, "R0", leaky)
    code, result, _ = run_row(fake, tmp_path, "R0", fake_opts=("--app", "--status-len", "119", "--running-title", TEST_APP, "--launch-setting", "2"))
    assert code == 0 and seen["title"] == APP_INT, "the console's STATUS did carry the title (byte 94 is filled in a launch build)"
    text = (tmp_path / "p04c_r0.json").read_text()
    assert TEST_APP not in text and TEST_APP.lower() not in text and str(APP_INT) not in text
    assert result["status_title"] == "[a title id]" and "[a title id]" in result["status_text"]


# ---- LF-6b (review minor 11): the probe gaps ----

def test_stop_pid_is_parsed_not_matched_as_a_substring():
    assert p04c_launch.stop_pid("T05thread:1a;core:0;") == 0x1A
    assert p04c_launch.stop_pid("T05thread:p1a.2b;") == 0x1A
    assert p04c_launch.stop_pid("S05") is None and p04c_launch.stop_pid("") is None
    # the old substring test said yes for pid 0x1a in another field; the parsed pid says no
    assert p04c_launch.stop_pid("T05thread:2;core:1a;") != 0x1A


def _row_with(monkeypatch, running_answers):
    sleeps: list[float] = []
    answers = list(running_answers)
    probe = types.SimpleNamespace(deps=types.SimpleNamespace(clock=types.SimpleNamespace(sleep=sleeps.append)))
    row = p04c_launch.Row(probe, None, APP_INT, 0)
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: answers.pop(0) if answers else False)
    return row, sleeps


def test_r1_polls_status_for_up_to_six_seconds(monkeypatch):
    row, sleeps = _row_with(monkeypatch, [False, False, None, True])  # STATUS names the app on the 4th read: a stale byte at first
    assert row.wait_running() is True and len(sleeps) == 3
    row, sleeps = _row_with(monkeypatch, [])  # never named: it stops after the 6 s
    assert row.wait_running() is False and sum(sleeps) >= 6.0


def test_r4_closes_the_base3_client_on_every_try_and_carries_the_stop_rule(monkeypatch, tmp_path, close_spy):
    closed: list[str] = []
    attended: list[str] = []

    class Rsp:
        def cont(self):
            pass

        def interrupt(self):
            pass

        def recv_stop_reply(self):
            return b"T05"

        def transact(self, payload):
            return b"OK"

        def close(self):
            closed.append("closed")

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: False)  # no flag wins: all three tries run
    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", lambda self, name: True)

    def fake_launch(self, name, **_kw):
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False,
                                     value=types.SimpleNamespace(caught=True, pid=0x29, pm_flags=0))

    monkeypatch.setattr(p04c_launch.Row, "launch", fake_launch)
    deps = c.Deps(clock=types.SimpleNamespace(sleep=lambda s: None), guard=types.SimpleNamespace(),
                  ask=lambda prompt: (attended.append(prompt) or ("y" if "[y/n]" in prompt else "")), say=lambda text: attended.append(text))
    class NoLink:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    code = p04c_launch.main(["--row", "R4", "--host", "127.0.0.1", "--run-dir", str(tmp_path)], deps, lambda _probe: NoLink())
    assert code == 0 and closed == ["closed"] * 3 and close_spy == []
    assert any("POWER" in text and "wait_ms + 10 s" in text for text in attended)


def test_r2b_connects_to_nothing_and_waits_for_the_module_to_free_the_catch(monkeypatch, tmp_path):
    seen: list[str] = []
    closes: list[str] = []
    order: list[str] = []
    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: pytest.fail("R2b must not connect to BASE+3"))
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)

    def fake_close(self, name):
        closes.append(name)
        order.append(name)
        return True

    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", fake_close)

    def fake_launch(self, name, **_kw):
        seen.append(name)
        order.append(name)
        if name == "launch":
            return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=7))
        return types.SimpleNamespace(kind=link.ResultKind.FAILED, code="no_catch", detail=1, latches=False, value=None)

    monkeypatch.setattr(p04c_launch.Row, "launch", fake_launch)
    slept: list[float] = []
    deps = c.Deps(clock=types.SimpleNamespace(sleep=slept.append), guard=types.SimpleNamespace(),
                  ask=lambda prompt: "y" if "[y/n]" in prompt else "", say=lambda text: None)

    class NoLink:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    code = p04c_launch.main(["--row", "R2b", "--host", "127.0.0.1", "--run-dir", str(tmp_path)], deps, lambda _probe: NoLink())
    result = json.loads((tmp_path / "p04c_r2b.json").read_text())
    assert code == 0 and result["pass"] is True and seen == ["launch", "then_wait"], result
    assert closes == ["close"] and order == ["launch", "close", "then_wait"], order   # A1: close by hand BEFORE the second mode 1
    assert sum(slept) >= p04c_launch.RELEASE_WAIT_S


# ---- LF-7b2: per-row run files (review M6), R2 pid + 1 and poll, R2b diagnostic, R3 rows, T rows, DBGFAIL ----

class NoLink:
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def deps_for(answers=None, guard=None, slept=None, asked=None):
    def ask(prompt):
        if asked is not None:
            asked.append(prompt)
        for key, value in (answers or {}).items():
            if key in prompt:
                return value
        return "y" if "[y/n]" in prompt else ""

    clock = types.SimpleNamespace(sleep=(slept.append if slept is not None else (lambda s: None)))
    return c.Deps(clock=clock, guard=guard or types.SimpleNamespace(), ask=ask,
                  say=(asked.append if asked is not None else (lambda text: None)))


def run_main(tmp_path, row, *more, deps=None, argv=True):
    deps = deps or deps_for()
    args = ["--row", row, "--host", "127.0.0.1", "--run-dir", str(tmp_path), *more]
    return p04c_launch.main(args if argv else None, deps, lambda _probe: NoLink())


def test_main_reads_the_row_from_the_command_line_when_argv_is_none(monkeypatch, tmp_path):
    # review M6: argv=None used to read an empty list, so every row from the command line wrote p04c_launch.json
    monkeypatch.setattr(sys, "argv", ["p04c_launch", "--row", "R7", "--host", "127.0.0.1", "--run-dir", str(tmp_path)])
    assert p04c_launch.main(None, deps_for(), lambda _probe: NoLink()) == 0
    assert [p.name for p in tmp_path.glob("p04c_*.json")] == ["p04c_r7.json"]


def test_try_suffix_and_no_overwrite_of_an_existing_row_file(tmp_path):
    run_main(tmp_path, "R7")
    run_main(tmp_path, "R7")                       # a second run without --try: the next free try number
    run_main(tmp_path, "R7", "--try", "1")         # that one is taken: the next free
    run_main(tmp_path, "R7", "--try", "5")
    names = sorted(p.name for p in tmp_path.glob("p04c_*.json"))
    assert names == ["p04c_r7.json", "p04c_r7_try1.json", "p04c_r7_try2.json", "p04c_r7_try5.json"]
    fresh = tmp_path / "other"
    run_main(fresh, "R2b", "--try", "2")
    assert [p.name for p in fresh.glob("*.json")] == ["p04c_r2b_try2.json"]


class FakeRsp:
    """A debugger socket: ``replies`` maps a payload (or its prefix) to the answer; every payload sent is kept."""

    def __init__(self, replies=None, frames=(0, 0, 7), kind="caught"):
        self.replies = {"?": "T05thread:p2a.2b;core:0;", "g": "00000000" * 15 + "00001000", "qfThreadInfo": "m1,2,3", "qsThreadInfo": "l",
                        **(replies or {})}
        self.sent: list[str] = []
        self.events: list[str] = []
        self.closed = False

    def q_supported(self):
        return {}

    def start_no_ack(self):
        pass

    def transact(self, payload):
        self.sent.append(payload)
        for key, value in self.replies.items():
            if payload == key or (key.endswith("*") and payload.startswith(key[:-1])):
                if isinstance(value, Exception):
                    raise value
                return value.encode()
        return b""

    def processes(self):
        return [(0x2A, "0MCPTEST")]

    def cont(self):
        self.events.append("c")

    def interrupt(self):
        self.events.append("int")

    def recv_stop_reply(self):
        return b"T05thread:p2a.2b;"

    def close(self):
        self.closed = True


def patch_caught(monkeypatch, client, frames, pid=0x29, caught=True):
    seq = list(frames)
    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: self.probe.note("bang_reply", client.transact("!").decode()) or client)
    monkeypatch.setattr(p04c_launch.Row, "g_frame", lambda self, cl: seq.pop(0) if len(seq) > 1 else seq[0])
    client.replies.setdefault("!", "")

    def launch(self, name, **_kw):
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=caught, pid=pid))

    monkeypatch.setattr(p04c_launch.Row, "launch", launch)


def test_r2_passes_when_the_stop_pid_is_the_reply_pid_plus_one_and_detaches_with_it(monkeypatch, tmp_path):
    client = FakeRsp({"D;*": "OK"})                       # the stop says p2a = 42; the reply pid is 41
    patch_caught(monkeypatch, client, [0, 0, 0, 12])
    assert run_main(tmp_path, "R2") == 0
    result = json.loads((tmp_path / "p04c_r2.json").read_text())
    assert result["pass"] is True and result["pid_matches_reply"] is True, result
    assert "D;2a" in client.sent and "D;29" not in client.sent
    assert result["g_frame_first_move_ms"] == 750 and result["thread_count"] == 3 and result["last_pc"] == "0x100000"


def test_r2_fails_the_old_equality_where_the_stop_pid_equals_the_reply_pid(monkeypatch, tmp_path):
    client = FakeRsp({"D;*": "OK"})
    patch_caught(monkeypatch, client, [0, 5], pid=0x2A)     # reply 42 and stop 42: the old "equal" test, now a mismatch
    run_main(tmp_path, "R2")
    result = json.loads((tmp_path / "p04c_r2.json").read_text())
    assert result["pid_matches_reply"] is False and result["pass"] is False


def test_r2_polls_for_five_seconds_and_fails_a_counter_that_never_moves(monkeypatch, tmp_path):
    client = FakeRsp({"D;*": "OK"})
    slept: list[float] = []
    patch_caught(monkeypatch, client, [0, 0])
    run_main(tmp_path, "R2", deps=deps_for(slept=slept))
    result = json.loads((tmp_path / "p04c_r2.json").read_text())
    assert result["g_frame_first_move_ms"] is None and result["pass"] is False
    assert sum(slept) == pytest.approx(5.0) and client.events.count("int") == 20


def r2b_row(monkeypatch, tmp_path, ports, answers, close_results=None):
    """R2b with debugger sockets by port; ``answers`` for the prompts; returns (result json, sockets by port)."""
    opened: list[int] = []

    def rsp(self, port=None):
        opened.append(port)
        found = ports.get(port)
        if found is None or isinstance(found, Exception):
            raise found or ConnectionRefusedError("refused")
        return found

    monkeypatch.setattr(c.Probe, "rsp", rsp)
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", lambda self, name: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=0x29)))
    run_main(tmp_path, "R2b", deps=deps_for(answers=answers), argv=True)
    return json.loads((tmp_path / "p04c_r2b.json").read_text()), opened


def test_r2b_diagnostic_base3_stop_reply_means_the_release_never_ran(monkeypatch, tmp_path):
    base3 = FakeRsp({"D;*": "OK"})
    result, opened = r2b_row(monkeypatch, tmp_path, {4003: base3}, {"frozen": "n", "STILL": "y", "does the app move now": "n"})
    diag = result["diagnostic"]
    assert diag["release_ran"] is False and diag["base3_detach"] == "OK" and "D;2a" in base3.sent
    assert opened == [4003] and result["pass"] is False
    assert not any(p in ("k", "vKill") or p.startswith("vKill") for p in base3.sent)


@pytest.mark.parametrize(("reply", "gone"), [("T05thread:p2a.2b;", True), ("E01", False)])
def test_r2b_diagnostic_falls_back_to_base_vattach_and_never_kills(monkeypatch, tmp_path, reply, gone):
    base = FakeRsp({"vAttach;*": reply, "D;*": "OK"})
    result, opened = r2b_row(monkeypatch, tmp_path, {4000: base}, {"frozen": "n", "STILL": "y", "does the app move now": "y"})
    assert opened == [4003, 4000]                         # BASE+3 refused, then BASE
    diag = result["diagnostic"]
    assert diag["debug_object_gone"] is gone and diag["vattach_reply"] == reply
    assert base.sent[-2:] == ["vAttach;2a", "D;2a"] and "release_ran" not in diag
    assert not any(p in ("k",) or p.startswith("vKill") for p in base.sent)
    assert result["moves_after_diagnostic"] is True


def test_r2b_closes_by_hand_and_a_moving_app_skips_the_diagnostic(monkeypatch, tmp_path, close_spy):
    monkeypatch.setattr(c.Probe, "rsp", lambda self, port=None: pytest.fail("no diagnostic when the app moves"))
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: False)  # STATUS no longer names the app after the hand close
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok" if name == "launch" else "no_catch", detail=1, latches=False, value=types.SimpleNamespace(caught=True, pid=7)))
    asked: list[str] = []
    run_main(tmp_path, "R2b", deps=deps_for(asked=asked, guard=types.SimpleNamespace(play=lambda script: pytest.fail("the probe presses no HOME"))))
    result = json.loads((tmp_path / "p04c_r2b.json").read_text())
    assert result["pass"] is True and result["close"] == {"status_gone": True, "card_gone": True} and close_spy == []
    assert any("Close the test app from HOME" in text for text in asked)


def hand_script(monkeypatch, outcomes):
    """Stand in for the person's close: each call takes the next outcome (True = STATUS stopped naming the app and the card is gone)."""
    queue = list(outcomes)
    sent: list[str] = []

    def close_by_hand(self, name):
        sent.append(name)
        done = queue.pop(0)
        self.probe.note(name, {"status_gone": done, "card_gone": done})
        return done

    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", close_by_hand)
    return sent


def test_withdrawn_close_rows_send_nothing_and_say_why(tmp_path, close_spy):
    asked: list[str] = []
    for row in ("R3a", "R3c", "R3route"):
        assert run_main(tmp_path, row, deps=deps_for(asked=asked, guard=types.SimpleNamespace(play=lambda script: pytest.fail("no HOME press")))) == 0
        result = json.loads((tmp_path / f"p04c_{row.lower()}.json").read_text())
        assert result["pass"] is None and "withdrawn 2026-12-21" in result["pass_line"] and "R3C-DIAGNOSIS" in result["withdrawn"], result
    assert close_spy == [] and not any("?" in text or "Enter" in text for text in asked)  # nothing sent, nobody asked (asked also holds the say lines)


def test_hand_close_polls_status_and_asks_about_the_card(monkeypatch):
    noted: dict = {}
    asked: list[str] = []
    sleeps: list[float] = []
    probe = types.SimpleNamespace(
        deps=types.SimpleNamespace(clock=types.SimpleNamespace(sleep=sleeps.append)),
        attended=asked.append, yes=lambda text: asked.append(text) or True, note=noted.__setitem__)
    row = p04c_launch.Row(probe, None, APP_INT, 0)
    answers = iter([True, True, None, False])  # still named, still named, unreadable, gone
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: next(answers))
    assert row.close_by_hand("close") is True and len(sleeps) == 3
    assert "press HOME, tap Close, confirm" in asked[0] and "card gone" in asked[1]
    assert noted["close"] == {"status_gone": True, "card_gone": True}
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)  # never stops naming the app: not closed, whatever the card says
    sleeps.clear()
    assert row.close_by_hand("close") is False and sum(sleeps) >= p04c_launch.CLOSE_POLL_S and noted["close"]["status_gone"] is False


def run_r3b(monkeypatch, tmp_path, running, no_to=None):
    """R3b with STATUS answering from ``running`` (one answer per read) and the clock counting its sleeps; returns the result and the seconds slept."""
    seen = iter(running)
    slept: list[float] = []
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: next(seen, False))
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return "n" if no_to and no_to in prompt else ("y" if "[y/n]" in prompt else "")

    deps = c.Deps(clock=types.SimpleNamespace(sleep=slept.append, mono=lambda: 0.0), guard=types.SimpleNamespace(), ask=ask, say=asked.append)
    run_main(tmp_path, "R3b", deps=deps)
    return json.loads((tmp_path / "p04c_r3b.json").read_text()), sum(slept), asked


def test_r3b_closes_by_hand_reopens_and_asks_for_the_boot_txt_block(monkeypatch, tmp_path, close_spy):
    result, _, asked = run_r3b(monkeypatch, tmp_path, [True, False])
    assert result["pass"] is True and result["running_before"] is True and result["close"] == {"status_gone": True, "card_gone": True}, result
    assert any("press HOME, tap Close, confirm" in text for text in asked) and any("start fresh" in text for text in asked)
    assert any("boot.txt" in text and "ONE new start block" in text for text in asked) and close_spy == []


@pytest.mark.parametrize("no_to", ["start fresh", "ONE new start block", "card there in HOME now"])
def test_r3b_fails_when_the_reopen_or_the_boot_txt_or_the_card_answer_is_no(monkeypatch, tmp_path, no_to):
    result, _, _ = run_r3b(monkeypatch, tmp_path, [True, False], no_to=no_to)
    assert result["pass"] is False, result


def test_a_status_five_seconds_old_does_not_turn_a_good_close_into_a_fail(monkeypatch, tmp_path):
    # before + 11 reads at 0.5 s steps still name the app (5.5 s after the Enter), then STATUS lets go: the old 5.0 s window recorded a fail here
    result, slept, _ = run_r3b(monkeypatch, tmp_path, [True] * 12 + [False])
    assert p04c_launch.CLOSE_POLL_S == 6.0 and slept >= 5.5, slept
    assert result["close"]["status_gone"] is True and result["pass"] is True, result


def test_r4_closes_the_debugger_client_before_the_hand_close_is_asked_for(monkeypatch, tmp_path):
    order: list[str] = []

    class Rsp:
        def cont(self):
            order.append("cont")

        def interrupt(self):
            pass

        def recv_stop_reply(self):
            return b"T05"

        def transact(self, payload):
            return b"OK"

        def close(self):
            order.append("client closed")

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: True)
    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", lambda self, name: order.append("hand close") or True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=0x29, pm_flags=0)))
    run_main(tmp_path, "R4")
    assert order == ["cont", "client closed", "hand close"], order


def _r4_stubs(monkeypatch, order, launched=None):
    class Rsp:
        def cont(self):
            order.append("cont")

        def interrupt(self):
            pass

        def recv_stop_reply(self):
            return b"T05"

        def transact(self, payload):
            return b"OK"

        def close(self):
            order.append("client closed")

    def launch(self, name, **kw):
        if launched is not None:
            launched.append(kw["ns_flags"])
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False,
                                     value=types.SimpleNamespace(caught=True, pid=0x29, pm_flags=0))

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: True)
    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", lambda self, name: order.append("hand close") or True)
    monkeypatch.setattr(p04c_launch.Row, "launch", launch)


def test_r4_lets_the_app_run_on_before_the_foreground_question_is_asked(monkeypatch, tmp_path):
    # M2: the module lets an uncollected catch go after ~15 s, so a slow answer ended the row with an error
    order: list[str] = []
    _r4_stubs(monkeypatch, order)
    real_yes = c.Probe.yes

    def yes(self, text):
        order.append("asked" if "FOREGROUND" in text else "other question")
        return real_yes(self, text)

    monkeypatch.setattr(c.Probe, "yes", yes)
    run_main(tmp_path, "R4")
    assert order == ["cont", "client closed", "asked", "hand close"], order


def test_r4_goes_on_to_the_next_flag_value_when_the_app_is_not_in_front(monkeypatch, tmp_path):
    order: list[str] = []
    launched: list[int] = []
    _r4_stubs(monkeypatch, order, launched)
    run_main(tmp_path, "R4", deps=deps_for(answers={"FOREGROUND": "n"}))
    assert launched == list(p04c_launch.FLAG_TRIES), launched
    assert order.count("cont") == len(p04c_launch.FLAG_TRIES) and not (tmp_path / "ns_flags.txt").exists()
    assert json.loads((tmp_path / "p04c_r4.json").read_text())["pass"] is False


def test_r8_leaves_the_app_stopped_then_detach_then_the_hand_close(monkeypatch, tmp_path, close_spy):
    client = FakeRsp({"D;*": "OK"})
    patch_caught(monkeypatch, client, [0])
    sent = hand_script(monkeypatch, [True])
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)
    run_main(tmp_path, "R8", "--ns-flags", "4", deps=deps_for(guard=types.SimpleNamespace(play=lambda script: pytest.fail("no HOME press"))))
    result = json.loads((tmp_path / "p04c_r8.json").read_text())
    assert result["pass"] is True, result
    assert sent == ["hand_close"] and result["detach_reply"] == "OK" and result["listed_while_stopped"] is True and close_spy == []
    assert "D;2a" in client.sent and "k" not in client.sent
    assert "r8b" not in json.dumps(result).lower() and "--r8b" not in p04c_launch.__doc__


def test_t0_and_t1_write_their_file_without_a_link(monkeypatch, tmp_path):
    def no_link(_probe):
        pytest.fail("T0 and T1 need no link")

    asked: list[str] = []
    for row, state in (("T0", (False, False)), ("T1", (True, False))):
        deps = deps_for(answers={"tone": "n" if row == "T0" else "y"}, asked=asked)
        assert p04c_launch.main(["--row", row, "--host", "127.0.0.1", "--run-dir", str(tmp_path)], deps, no_link) == 0
        result = json.loads((tmp_path / f"p04c_{row.lower()}.json").read_text())
        assert result["state"]["debugger"] is state[0] and result["state"]["link"] is state[1] and result["tone"] is (row == "T1")
    assert any("debugger OFF, link OFF" in text for text in asked) and any("debugger ON, link OFF" in text for text in asked)


def test_t3_prompt_ends_with_the_r3c_start_state_and_t4_names_another_app(monkeypatch, tmp_path):
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    asked: list[str] = []
    run_main(tmp_path, "T3", deps=deps_for(asked=asked))
    assert any(text.endswith("Leave HOME in front for R3c.") for text in asked)
    asked.clear()
    run_main(tmp_path, "T4", deps=deps_for(asked=asked))
    assert any("another homebrew app" in text for text in asked)
    assert json.loads((tmp_path / "p04c_t3.json").read_text())["state"] == {"debugger": True, "link": True, "over": "the test app"}


def test_dbgfail_records_the_code_and_the_link_state(tmp_path):
    asked: list[str] = []
    deps = deps_for(answers={"hex code": "0xD9001234", "debugger failed": "y"}, asked=asked)
    assert p04c_launch.main(["--row", "DBGFAIL", "--host", "127.0.0.1", "--run-dir", str(tmp_path)], deps, None) == 0
    result = json.loads((tmp_path / "p04c_dbgfail.json").read_text())
    assert result["debugger_failed_seen"] is True and result["hex_code"] == "0xD9001234" and result["link_was_up"] is True
    assert any("link up" in text for text in asked)


def test_the_row_list_has_every_new_row_and_no_bare_r3():
    for row in ("R3a", "R3b", "R3c", "R3route", "T0", "T1", "T2", "T3", "T4", "DBGFAIL", "CREF"):
        assert row in p04c_launch.ROWS and row in p04c_launch.ROW_FUNCS
    assert "R3" not in p04c_launch.ROWS


@pytest.fixture(autouse=True)
def _build_is_a_refusing_set(monkeypatch):
    """The manifests of the real build folder are not read: build 1 is of the set `launch` (it refuses closes) unless a test says another."""
    monkeypatch.setattr(p04c_launch, "_build_set", lambda number: "launch")


CREF_OPTS = (*HOME_OPTS, "--running-title", TEST_APP)  # the fake's host build number is 1; the test app runs, so the refusal is the POLICY one


def test_cref_refuses_to_send_to_another_build(fake, tmp_path, monkeypatch):
    sent: list[str] = []
    monkeypatch.setattr(link.Link, "app_close", lambda self, *a, **k: sent.append("Link.app_close") or pytest.fail("sent to another build"))
    code, result, asked = run_row(fake, tmp_path, "CREF", "--close-refuse-build", "7", fake_opts=CREF_OPTS)
    assert code == 1 and "build 1, not 7" in result["outcome"] and result["build_seen"] == 1, result
    assert sent == [] and not any("HOME must be in front" in text for text in asked)


def test_cref_needs_the_build_number(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "CREF", fake_opts=CREF_OPTS)
    assert code == 1 and "--close-refuse-build" in result["outcome"], result


def test_cref_passes_on_policy_0x4504_with_the_app_still_named(fake, tmp_path):
    code, result, asked = run_row(fake, tmp_path, "CREF", "--close-refuse-build", "1", fake_opts=CREF_OPTS)
    assert code == 0 and result["pass"] is True, result
    assert (result["close"]["kind"], result["close"]["code"], result["close"]["detail"]) == ("FAILED", "policy", 0x4504), result["close"]
    assert result["status_names_app"] is True and any(step.get("step", "").startswith("HOME must be in front") for step in result["steps"])
    assert TEST_APP not in json.dumps(result)


def test_cref_stops_when_the_screen_changed(fake, tmp_path):
    code, result, asked = run_row(fake, tmp_path, "CREF", "--close-refuse-build", "1", fake_opts=CREF_OPTS, answers={"CREF": "n"})
    assert code == 1 and result["close"]["code"] == "policy" and "reboot by hand: hold POWER" in result["outcome"], result
    assert not any("reopen" in text.lower() for text in asked)


REFUSAL = link.Settled(link.ResultKind.FAILED, "policy", "console_reply", detail=0x4504)


def run_cref(fake, tmp_path, monkeypatch, *, settled=REFUSAL, no_to=None, opts=CREF_OPTS, more=()):
    """CREF with APP_CLOSE answered by ``settled``; every yes/no question whose text holds ``no_to`` is answered n. Returns code, result, asked, sent."""
    sent: list[str] = []
    monkeypatch.setattr(link.Link, "app_close", lambda self, *a, **k: sent.append("sent") or settled)
    f = fake(*opts)
    asked: list[str] = []

    def ask(prompt: str) -> str:
        asked.append(prompt)
        return "n" if no_to and no_to in prompt else ("y" if "[y/n]" in prompt else "")

    deps = c.Deps(clock=Clock(), guard=types.SimpleNamespace(), ask=ask, say=lambda text: None)
    code = p04c_launch.main(["--row", "CREF", "--host", "127.0.0.1", "--run-dir", str(tmp_path), "--close-refuse-build", "1", *more], deps,
                            lambda _probe: link.Link(link.LinkTarget("127.0.0.1", KEY, f.port), clock=WaitClock(100.0), io_timeout=10.0, neutral_step=lambda: 3))
    return code, json.loads((tmp_path / "p04c_cref.json").read_text()), asked, sent


@pytest.mark.parametrize("settled", [
    link.Settled(link.ResultKind.UNKNOWN, "home_unproven", "console_reply"),                    # a module that answers UNKNOWN
    link.Settled(link.ResultKind.OK, "ok", "console_reply"),                                    # a module that did close the app
    link.Settled(link.ResultKind.FAILED, "policy", "console_reply", detail=0x4401),             # an error that is not the refusal
])
def test_cref_stops_on_any_reply_but_the_refusal_and_never_asks_to_reopen(fake, tmp_path, monkeypatch, settled):
    code, result, asked, sent = run_cref(fake, tmp_path, monkeypatch, settled=settled)
    assert sent == ["sent"] and code == 1 and "reboot by hand: hold POWER" in result["outcome"], result
    assert not any("reopen" in text.lower() for text in asked), asked        # the reopen of a closed app is what freezes the console


@pytest.mark.parametrize("no_to", ["look unchanged", "card still there"])
def test_cref_stops_when_the_screen_changed_or_the_card_is_missing_and_never_asks_to_reopen(fake, tmp_path, monkeypatch, no_to):
    code, result, asked, _ = run_cref(fake, tmp_path, monkeypatch, no_to=no_to)
    assert code == 1 and "reboot by hand: hold POWER" in result["outcome"], result
    assert not any("reopen" in text.lower() for text in asked), asked


def test_cref_sends_nothing_when_status_does_not_name_the_app(fake, tmp_path, monkeypatch):
    code, result, asked, sent = run_cref(fake, tmp_path, monkeypatch, opts=HOME_OPTS)   # no running title in STATUS
    assert code == 1 and sent == [] and "STATUS" in result["outcome"], result
    assert not any("HOME must be in front" in text for text in asked)


def test_cref_never_aims_at_another_title_even_with_the_override(fake, tmp_path, monkeypatch):
    code, result, _, sent = run_cref(fake, tmp_path, monkeypatch, more=("--title-id", "000400000F3DE7E0", "--allow-other-title"))
    assert code == 1 and sent == [] and "test app" in result["outcome"], result


def test_cref_asks_the_boot_txt_question_and_fails_on_a_new_block(fake, tmp_path, monkeypatch):
    code, result, asked, _ = run_cref(fake, tmp_path, monkeypatch)
    assert code == 0 and result["pass"] is True and any("boot.txt" in text for text in asked), asked
    code, result, _, _ = run_cref(fake, tmp_path, monkeypatch, no_to="boot.txt", more=("--try", "1"))
    result = json.loads((tmp_path / "p04c_cref_try1.json").read_text())
    assert code == 0 and result["pass"] is False


def test_r4_writes_the_winning_flags_for_slf2(monkeypatch, tmp_path):
    class Rsp:
        def cont(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: True)
    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", lambda self, name: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=0x29, pm_flags=0)))
    run_main(tmp_path, "R4")
    assert (tmp_path / "ns_flags.txt").read_text() == "0x4\n"


def test_slf2_sh_is_valid_sh_and_a_dry_run_prints_the_command(tmp_path):
    import os  # noqa: PLC0415
    import subprocess  # noqa: PLC0415
    from pathlib import Path  # noqa: PLC0415

    script = Path(p04c_launch.__file__).with_name("slf2.sh")
    assert subprocess.run(["sh", "-n", str(script)], check=False).returncode == 0
    env = {**os.environ, "THREEDS_MCP_STATE_DIR": str(tmp_path), "SLF2_ELF": str(tmp_path / "none.elf")}
    out = subprocess.run(["sh", str(script), "--dry-run", "R2b", "2"], env=env, capture_output=True, text=True, check=False)
    assert out.returncode == 0 and "--row R2b" in out.stdout and "--try 2" in out.stdout and "--run-dir" in out.stdout
    assert not (tmp_path / "runs").exists()                       # a dry run creates nothing
    flags = subprocess.run(["sh", str(script), "--dry-run", "R5"], env=env, capture_output=True, text=True, check=False)
    assert "--ns-flags" in flags.stdout
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "slf2-current").write_text(str(tmp_path / "run1") + "\n")
    (tmp_path / "run1").mkdir()
    (tmp_path / "run1" / "ns_flags.txt").write_text("0x7\n")
    again = subprocess.run(["sh", str(script), "--dry-run", "R5"], env=env, capture_output=True, text=True, check=False)
    assert "--ns-flags 0x7" in again.stdout and str(tmp_path / "run1") in again.stdout
    bad = subprocess.run(["sh", str(script), "--dry-run", "R99"], env=env, capture_output=True, text=True, check=False)
    assert bad.returncode == 2


def test_r2b_a_failed_row_ends_with_a_recovery_close_and_asks_again_at_30_s(monkeypatch, tmp_path, close_spy):
    sent = hand_script(monkeypatch, [True])
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=7)))
    run_main(tmp_path, "R2b", deps=deps_for(answers={"frozen": "n", "STILL": "n"}), argv=True)
    result = json.loads((tmp_path / "p04c_r2b.json").read_text())
    assert result["pass"] is False and sent == ["recovery_close"] and close_spy == [], (result, sent)


def test_r2b_a_failed_hand_close_never_sends_the_second_mode_1(monkeypatch, tmp_path, close_spy):
    sent = hand_script(monkeypatch, [False])
    launches: list[str] = []
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)

    def fake_launch(self, name, **_kw):
        launches.append(name)
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=7))

    monkeypatch.setattr(p04c_launch.Row, "launch", fake_launch)
    run_main(tmp_path, "R2b", argv=True)
    result = json.loads((tmp_path / "p04c_r2b.json").read_text())
    assert result["pass"] is False and launches == ["launch"] and "app_left_open" in result and sent == ["close"] and close_spy == []


def test_r5_closes_by_hand_with_the_app_in_front(monkeypatch, tmp_path, close_spy):
    sent = hand_script(monkeypatch, [True])
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=False, pid=7)))
    run_main(tmp_path, "R5", "--ns-flags", "0x4", deps=deps_for(guard=types.SimpleNamespace(play=lambda script: pytest.fail("no HOME press"))), argv=True)
    result = json.loads((tmp_path / "p04c_r5.json").read_text())
    assert sent == ["close"] and result["pass"] is True and close_spy == [], (sent, result)


def test_r6_refuses_to_start_with_the_app_still_open(monkeypatch, tmp_path):
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: pytest.fail("no launch with the app open"))
    run_main(tmp_path, "R6", "--ns-flags", "0x4", argv=True)
    assert not (tmp_path / "p04c_r6.json").exists() or json.loads((tmp_path / "p04c_r6.json").read_text()).get("pass") is not True


def test_r4_stops_with_an_app_left_open_note_when_the_hand_close_is_not_confirmed(monkeypatch, tmp_path, close_spy):
    sent = hand_script(monkeypatch, [False])
    launches: list[str] = []

    class Rsp:
        def cont(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: False)

    def fake_launch(self, name, **_kw):
        launches.append(name)
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=7, pm_flags=0))

    monkeypatch.setattr(p04c_launch.Row, "launch", fake_launch)
    run_main(tmp_path, "R4", argv=True)
    result = json.loads((tmp_path / "p04c_r4.json").read_text())
    assert len(launches) == 1 and sent == ["close"] and "app_left_open" in result and close_spy == []


def test_cref_sends_nothing_when_the_named_build_was_made_with_the_close_switch(fake, tmp_path, monkeypatch):
    """m14: the build number alone does not say the module refuses; the set `launch-close` does really close."""
    monkeypatch.setattr(p04c_launch, "_build_set", lambda number: "launch-close")
    code, result, asked, sent = run_cref(fake, tmp_path, monkeypatch)
    assert code == 1 and sent == [] and "launch-close" in result["outcome"] and result["build_set"] == "launch-close", result
    assert not any("HOME must be in front" in text for text in asked)


def test_cref_with_no_manifest_needs_the_typed_sentence_and_sends_nothing_without_it(fake, tmp_path, monkeypatch):
    monkeypatch.setattr(p04c_launch, "_build_set", lambda number: None)
    code, result, asked, sent = run_cref(fake, tmp_path, monkeypatch)  # the scripted answer to a free question is ""
    assert code == 1 and sent == [] and any(p04c_launch.REFUSES_CLOSES in text for text in asked) and "not confirmed" in result["outcome"], result


# ---- SITFIX M3: a launch row's UNKNOWN locks like any other, and a row does not start at a latch or a held console ----------------
def _pending_entries():
    from threeds_mcp.config import state_dir
    from threeds_mcp.server import latchfiles

    return latchfiles.read_entries(state_dir() / latchfiles.PENDING_LATCH_FILE)


class StubLink:
    """A link whose APP_LAUNCH answers ``settled``; any other call is a test error."""

    def __init__(self, settled):
        self.settled, self.launches = settled, 0

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def app_launch(self, *a, **k):
        self.launches += 1
        return self.settled


def _main_with(tmp_path, row, factory, *more):
    return p04c_launch.main(["--row", row, "--host", "127.0.0.1", "--run-dir", str(tmp_path), *more], deps_for(), factory)


def test_an_unknown_launch_writes_one_latch_entry_that_names_the_row_and_says_the_server_is_locked(isolated_env, tmp_path):
    stub = StubLink(link.Settled(link.ResultKind.UNKNOWN, "launch_unproven", "none"))
    assert _main_with(tmp_path, "R5", lambda _p: stub, "--ns-flags", "4") == 1
    entries = _pending_entries()
    assert entries is not None and len(entries) == 1 and "R5" in entries[0].text and "launch_unproven" in entries[0].text
    result = json.loads((tmp_path / "p04c_r5.json").read_text())
    assert "the server is locked" in result["outcome"] and "c in the guard window" in result["outcome"], result


def test_an_ok_launch_writes_no_latch(isolated_env, tmp_path, monkeypatch):
    stub = StubLink(link.Settled(link.ResultKind.OK, "ok", "console_reply", value=types.SimpleNamespace(caught=False, pm_flags=0)))
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: False)
    _main_with(tmp_path, "R5", lambda _p: stub, "--ns-flags", "4")
    assert stub.launches == 1 and _pending_entries() is None


def test_a_latch_that_cannot_be_written_is_said_in_the_stop_text_never_swallowed(isolated_env, tmp_path, monkeypatch):
    def broken(*a, **k):
        raise OSError("disk")

    monkeypatch.setattr("threeds_mcp.server.latchfiles.write_pending", broken)
    stub = StubLink(link.Settled(link.ResultKind.UNKNOWN, "launch_unproven", "none"))
    assert _main_with(tmp_path, "R5", lambda _p: stub, "--ns-flags", "4") == 1
    result = json.loads((tmp_path / "p04c_r5.json").read_text())
    assert "could NOT be written" in result["outcome"] and "by hand" in result["outcome"], result


def test_cref_unknown_writes_the_latch_and_a_policy_refusal_does_not(fake, tmp_path, monkeypatch, isolated_env):
    code, result, _asked, _sent = run_cref(fake, tmp_path, monkeypatch, settled=link.Settled(link.ResultKind.UNKNOWN, "home_unproven", "console_reply"))
    entries = _pending_entries()
    assert code == 1 and entries is not None and len(entries) == 1 and "CREF" in entries[0].text and "home_unproven" in entries[0].text
    assert "the server is locked" in result["outcome"]


def test_cref_policy_with_another_detail_stops_without_a_latch(fake, tmp_path, monkeypatch, isolated_env):
    code, _result, _asked, _sent = run_cref(fake, tmp_path, monkeypatch, settled=link.Settled(link.ResultKind.FAILED, "policy", "console_reply", detail=0x4401))
    assert code == 1 and _pending_entries() is None


@pytest.mark.parametrize("kind", ["pending", "guard", "unreadable"])
def test_a_row_does_not_start_at_a_set_latch(isolated_env, tmp_path, capsys, kind):
    from tests.rosalina.test_consolehold import plant
    from threeds_mcp.config import state_dir

    path = plant(state_dir(), kind)
    before = path.read_bytes()
    made: list[int] = []
    assert _main_with(tmp_path, "R5", lambda _p: made.append(1) or NoLink(), "--ns-flags", "4") == 1
    assert made == [] and list(tmp_path.glob("*.json")) == [] and path.read_bytes() == before
    assert "locked after an unclear answer" in capsys.readouterr().err


def test_a_row_does_not_start_while_another_process_holds_the_console(isolated_env, tmp_path, capsys):
    from threeds_mcp.config import state_dir
    from threeds_mcp.server.machinelock import MachineLock

    other = MachineLock(state_dir())
    assert other.acquire() is None
    made: list[int] = []
    try:
        assert _main_with(tmp_path, "R5", lambda _p: made.append(1) or NoLink(), "--ns-flags", "4") == 1
        assert made == [] and list(tmp_path.glob("*.json")) == [] and other.held
        assert "another session holds the console" in capsys.readouterr().err
    finally:
        other.release()


def test_the_row_never_takes_the_machine_lock_itself(isolated_env, tmp_path, monkeypatch):
    """Two rows may read a file while their last question is open: the row only looks at the lock."""
    from threeds_mcp.config import state_dir
    from threeds_mcp.server.machinelock import MachineLock

    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)

    def during(_probe):
        assert MachineLock(state_dir()).acquire() is None   # still free while the row runs
        return NoLink()

    assert _main_with(tmp_path, "R7", during) == 0


def test_dbgfail_still_runs_at_a_set_latch(isolated_env, tmp_path):
    from tests.rosalina.test_consolehold import plant
    from threeds_mcp.config import state_dir

    plant(state_dir(), "pending")
    deps = deps_for(answers={"hex code": "0xD9001234", "debugger failed": "y"})
    assert p04c_launch.main(["--row", "DBGFAIL", "--host", "127.0.0.1", "--run-dir", str(tmp_path)], deps, lambda _p: pytest.fail("no link")) == 0
    assert (tmp_path / "p04c_dbgfail.json").exists()


@pytest.mark.parametrize("foreground", ["y", "n"])
def test_r4_detaches_the_app_before_it_closes_the_debugger_client(monkeypatch, tmp_path, foreground):
    # a close with no D leaves the app held by the debugger: stop it, D;<pid>, only then let go of the socket
    client = FakeRsp({"D;*": "OK"})
    patch_caught(monkeypatch, client, [0, 7])
    order: list[str] = []
    real_transact, real_close = client.transact, client.close
    client.transact = lambda payload: order.append(payload) or real_transact(payload)
    client.close = lambda: order.append("closed") or real_close()
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=0x29, pm_flags=0)))
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "close_by_hand", lambda self, name: True)
    run_main(tmp_path, "R4", deps=deps_for(answers={"FOREGROUND": foreground}))
    tried = len(p04c_launch.FLAG_TRIES) if foreground == "n" else 1
    assert [step for step in order if step in ("D;2a", "closed")] == ["D;2a", "closed"] * tried, order
    assert client.events == ["c", "int"] * tried  # run on, then stop it so the D is taken
    result = json.loads((tmp_path / "p04c_r4.json").read_text())
    assert result["detach_reply"] == "OK" and "k" not in client.sent
