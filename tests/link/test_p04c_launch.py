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
from tests.link._shared import KEY
from threeds_mcp.link import client as link

OPTS = ("--app", "--status-len", "119", "--launch-setting", "2")  # 119: STATUS carries the running title (byte 94)
HOME_OPTS = ("--app", "--app-home-route", "--status-len", "119", "--launch-setting", "2")  # (a boolean switch cannot be last) HOME in front: APP_CLOSE is accepted (LF-7c1 B6), as after the route's HOME press on hardware
TEST_APP = "000400000F3DE700"
APP_INT = int(TEST_APP, 16)


class Clock:
    def sleep(self, seconds: float) -> None:
        pass

    def mono(self) -> float:
        return 0.0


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
        lk = link.Link(link.LinkTarget("127.0.0.1", KEY, f.port), clock=link.Clock(100.0), io_timeout=10.0, neutral_step=lambda: 3)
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


def test_r5_launches_without_catch_then_closes(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R5", "--ns-flags", "0x4", fake_opts=HOME_OPTS)
    # LF-2B F1: STATUS names the running title right after APP_LAUNCH (no 5 s wait), so the launch proof holds
    assert code == 0 and result["pass"] is True, result
    assert result["launch"]["kind"] == "OK" and result["launch"]["value"]["caught"] is False
    assert result["close"]["kind"] == "OK" and result["close"]["value"]["gone_ms"] == 120


def test_r3a_records_the_close_reply_and_the_order_result(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R3a", fake_opts=("--app", "--status-len", "119", "--running-title", TEST_APP, "--launch-setting", "2"))
    # LF-7c1 B6: with the app in front the fake refuses the plain close (NS, APT result 0xC8A0CFF0), as hardware is expected to; R3a records it
    assert code == 0 and result["close"]["kind"] == "FAILED" and result["close"]["code"] == "ns", result
    assert result["close"]["detail"] == 0xC8A0CFF0 and result["order_result"] == 0xC8A0CFF0, result
    assert result["pass"] is True  # the expected refusal, and the app still moves (the fake answers y)


def test_r9_two_launches_and_closes_then_the_person_says_the_power_off_was_clean(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R9", "--ns-flags", "4", fake_opts=HOME_OPTS)
    assert code == 0 and result["pass"] is True, result
    assert all(result[k]["kind"] == "OK" for k in ("launch_1", "close_1", "launch_2", "close_2"))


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


def test_r4_closes_the_base3_client_on_every_try_and_carries_the_stop_rule(monkeypatch, tmp_path):
    closed: list[str] = []
    attended: list[str] = []

    class Rsp:
        def cont(self):
            pass

        def close(self):
            closed.append("closed")

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: False)  # no flag wins: all three tries run
    monkeypatch.setattr(p04c_launch.Row, "close_app", lambda self, name: types.SimpleNamespace(kind=link.ResultKind.OK))

    def fake_launch(self, name, **_kw):
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False,
                                     value=types.SimpleNamespace(caught=True, pm_flags=0))

    monkeypatch.setattr(p04c_launch.Row, "launch", fake_launch)
    deps = c.Deps(clock=types.SimpleNamespace(sleep=lambda s: None), guard=types.SimpleNamespace(),
                  ask=lambda prompt: (attended.append(prompt) or ("y" if "[y/n]" in prompt else "")), say=lambda text: attended.append(text))
    class NoLink:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    code = p04c_launch.main(["--row", "R4", "--host", "127.0.0.1", "--run-dir", str(tmp_path)], deps, lambda _probe: NoLink())
    assert code == 0 and closed == ["closed"] * 3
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
        return types.SimpleNamespace(kind=link.ResultKind.OK, value=types.SimpleNamespace(gone_ms=900))

    monkeypatch.setattr(p04c_launch.Row, "close_app", fake_close)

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
    assert closes == ["close"] and order == ["launch", "close", "then_wait"], order   # A1: close by the route BEFORE the second mode 1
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
    results = iter(close_results or [])
    monkeypatch.setattr(p04c_launch.Row, "close_app", lambda self, name: next(results, types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", value=types.SimpleNamespace(gone_ms=900))))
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


def test_r2b_closes_by_the_route_and_a_moving_app_skips_the_diagnostic(monkeypatch, tmp_path):
    refused = types.SimpleNamespace(kind=link.ResultKind.FAILED, code="ns", detail=0xD, value=None)
    presses: list[list] = []
    guard = types.SimpleNamespace(play=lambda script: presses.append(script) or types.SimpleNamespace(ok=True))
    monkeypatch.setattr(c.Probe, "rsp", lambda self, port=None: pytest.fail("no diagnostic when the app moves"))
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)
    answers = iter([refused, types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", value=types.SimpleNamespace(gone_ms=300))])
    monkeypatch.setattr(p04c_launch.Row, "close_app", lambda self, name: next(answers))
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok" if name == "launch" else "no_catch", detail=1, latches=False, value=types.SimpleNamespace(caught=True, pid=7)))
    run_main(tmp_path, "R2b", deps=deps_for(guard=guard))
    result = json.loads((tmp_path / "p04c_r2b.json").read_text())
    assert result["pass"] is True and result["close_presses"] == 1 and len(presses) == 1
    assert presses[0][0]["buttons"] == ["HOME"]


def close_script(monkeypatch, outcomes):
    queue = list(outcomes)
    sent: list[str] = []

    def close_app(self, name):
        sent.append(name)
        kind, code, value = queue.pop(0)
        self.probe.note(name, code)
        return types.SimpleNamespace(kind=kind, code=code, detail=0xC8A0, value=value, latches=False)

    monkeypatch.setattr(p04c_launch.Row, "close_app", close_app)
    return sent


OK_CLOSE = (link.ResultKind.OK, "ok", types.SimpleNamespace(ns_result=0, pm_result=0, gone_ms=400))
REFUSED_CLOSE = (link.ResultKind.FAILED, "ns", None)


def test_r3route_presses_home_once_between_the_refusal_and_the_second_close(monkeypatch, tmp_path):
    sent = close_script(monkeypatch, [REFUSED_CLOSE, OK_CLOSE])
    presses: list = []
    slept: list[float] = []
    guard = types.SimpleNamespace(play=lambda script: presses.append(script) or types.SimpleNamespace(ok=True))
    run_main(tmp_path, "R3route", deps=deps_for(guard=guard, slept=slept))
    result = json.loads((tmp_path / "p04c_r3route.json").read_text())
    assert result["pass"] is True and len(presses) == 1 and sent == ["close", "close_again"]
    assert p04c_launch.ROUTE_SETTLE_S in slept and result["close_presses"] == 1


def test_r3route_refused_twice_is_a_failure_after_one_press(monkeypatch, tmp_path):
    close_script(monkeypatch, [REFUSED_CLOSE, REFUSED_CLOSE])
    presses: list = []
    guard = types.SimpleNamespace(play=lambda script: presses.append(script) or types.SimpleNamespace(ok=True))
    run_main(tmp_path, "R3route", deps=deps_for(guard=guard))
    result = json.loads((tmp_path / "p04c_r3route.json").read_text())
    assert result["pass"] is False and len(presses) == 1


def test_r3route_without_a_home_press_path_stops(monkeypatch, tmp_path):
    close_script(monkeypatch, [REFUSED_CLOSE])
    guard = types.SimpleNamespace(play=lambda script: types.SimpleNamespace(ok=False, error="no lease"))
    assert run_main(tmp_path, "R3route", deps=deps_for(guard=guard)) == 1


def test_r3a_passes_on_a_refusal_with_the_detail_recorded(monkeypatch, tmp_path):
    close_script(monkeypatch, [REFUSED_CLOSE])
    run_main(tmp_path, "R3a")
    result = json.loads((tmp_path / "p04c_r3a.json").read_text())
    assert result["pass"] is True and result["order_result"] == 0xC8A0


def test_r3c_needs_the_close_the_screens_and_the_reopen(monkeypatch, tmp_path):
    close_script(monkeypatch, [OK_CLOSE])
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    run_main(tmp_path, "R3c")
    result = json.loads((tmp_path / "p04c_r3c.json").read_text())
    assert result["pass"] is True and result["order_result"] == 0 and result["pm_result_is_zero"] is True
    close_script(monkeypatch, [OK_CLOSE])
    run_main(tmp_path, "R3c", "--try", "1", deps=deps_for(answers={"card": "n"}))
    assert json.loads((tmp_path / "p04c_r3c_try1.json").read_text())["pass"] is False


def test_r3b_compares_status_before_and_after(monkeypatch, tmp_path):
    seen = iter([True, False])
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: next(seen))
    run_main(tmp_path, "R3b")
    result = json.loads((tmp_path / "p04c_r3b.json").read_text())
    assert result["pass"] is True and result["running_before"] is True and result["running_after"] is False


def test_r8_refusal_leaves_the_app_stopped_then_detach_then_the_route(monkeypatch, tmp_path):
    client = FakeRsp({"D;*": "OK"})
    patch_caught(monkeypatch, client, [0])
    sent = close_script(monkeypatch, [REFUSED_CLOSE, OK_CLOSE])
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)
    guard = types.SimpleNamespace(play=lambda script: types.SimpleNamespace(ok=True))
    run_main(tmp_path, "R8", "--ns-flags", "4", deps=deps_for(guard=guard))
    result = json.loads((tmp_path / "p04c_r8.json").read_text())
    assert result["pass"] is True, result
    assert sent == ["close_while_stopped", "route_close"] and result["detach_reply"] == "OK"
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
    for row in ("R3a", "R3b", "R3c", "R3route", "T0", "T1", "T2", "T3", "T4", "DBGFAIL"):
        assert row in p04c_launch.ROWS and row in p04c_launch.ROW_FUNCS
    assert "R3" not in p04c_launch.ROWS


def test_r4_writes_the_winning_flags_for_slf2(monkeypatch, tmp_path):
    class Rsp:
        def cont(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: True)
    monkeypatch.setattr(p04c_launch.Row, "close_app", lambda self, name: types.SimpleNamespace(kind=link.ResultKind.OK))
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pm_flags=0)))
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


def test_r2b_a_failed_row_ends_with_a_recovery_close_and_asks_again_at_30_s(monkeypatch, tmp_path):
    sent = close_script(monkeypatch, [OK_CLOSE])
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=7)))
    run_main(tmp_path, "R2b", deps=deps_for(answers={"frozen": "n", "STILL": "n"}), argv=True)
    result = json.loads((tmp_path / "p04c_r2b.json").read_text())
    assert result["pass"] is False and sent == ["recovery_close"], (result, sent)


def test_r2b_a_failed_route_close_never_sends_the_second_mode_1(monkeypatch, tmp_path):
    sent = close_script(monkeypatch, [REFUSED_CLOSE, REFUSED_CLOSE])
    launches: list[str] = []
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "press_home", lambda self: None)

    def fake_launch(self, name, **_kw):
        launches.append(name)
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=7))

    monkeypatch.setattr(p04c_launch.Row, "launch", fake_launch)
    run_main(tmp_path, "R2b", argv=True)
    result = json.loads((tmp_path / "p04c_r2b.json").read_text())
    assert result["pass"] is False and launches == ["launch"] and "app_left_open" in result and sent == ["close", "close_again"]


def test_r5_closes_by_the_route_with_the_app_in_front(monkeypatch, tmp_path):
    sent = close_script(monkeypatch, [REFUSED_CLOSE, OK_CLOSE])
    presses: list[int] = []
    monkeypatch.setattr(p04c_launch.Row, "press_home", lambda self: presses.append(1))
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: types.SimpleNamespace(
        kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=False, pid=7)))
    run_main(tmp_path, "R5", "--ns-flags", "0x4", argv=True)
    result = json.loads((tmp_path / "p04c_r5.json").read_text())
    assert sent == ["close", "close_again"] and presses == [1] and result["pass"] is True, (sent, result)


def test_r6_refuses_to_start_with_the_app_still_open(monkeypatch, tmp_path):
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "launch", lambda self, name, **_kw: pytest.fail("no launch with the app open"))
    run_main(tmp_path, "R6", "--ns-flags", "0x4", argv=True)
    assert not (tmp_path / "p04c_r6.json").exists() or json.loads((tmp_path / "p04c_r6.json").read_text()).get("pass") is not True


def test_r4_stops_with_an_app_left_open_note_when_the_route_close_fails(monkeypatch, tmp_path):
    sent = close_script(monkeypatch, [REFUSED_CLOSE, REFUSED_CLOSE])
    launches: list[str] = []

    class Rsp:
        def cont(self):
            pass

        def close(self):
            pass

    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: Rsp())
    monkeypatch.setattr(p04c_launch.Row, "running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "g_frame_moves", lambda self, client: False)
    monkeypatch.setattr(p04c_launch.Row, "press_home", lambda self: None)

    def fake_launch(self, name, **_kw):
        launches.append(name)
        return types.SimpleNamespace(kind=link.ResultKind.OK, code="ok", detail=0, latches=False, value=types.SimpleNamespace(caught=True, pid=7, pm_flags=0))

    monkeypatch.setattr(p04c_launch.Row, "launch", fake_launch)
    run_main(tmp_path, "R4", argv=True)
    result = json.loads((tmp_path / "p04c_r4.json").read_text())
    assert len(launches) == 1 and sent == ["close", "close_again"] and "app_left_open" in result
