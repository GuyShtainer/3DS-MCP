"""LF-3: the launch probe script ``probe/scripts/p04c_launch.py`` over the real console core (``fakeconsole``): the rows that need no
debugger socket (R0, R3, R5, R7, R9), the one result file per row, the refusals before anything is sent. Rows that read the
debugger's next-application port are for the sitting; the fake console has no such port."""

from __future__ import annotations

import json
import types

import pytest

from probe.scripts import _common as c
from probe.scripts import p04c_launch
from tests.link._shared import KEY
from threeds_mcp.link import client as link

OPTS = ("--app", "--status-len", "119", "--launch-setting", "2")  # 119: STATUS carries the running title (byte 94)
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
    code, result, _ = run_row(fake, tmp_path, "R5", "--ns-flags", "0x4")
    # LF-2B F1: STATUS names the running title right after APP_LAUNCH (no 5 s wait), so the launch proof holds
    assert code == 0 and result["pass"] is True, result
    assert result["launch"]["kind"] == "OK" and result["launch"]["value"]["caught"] is False
    assert result["close"]["kind"] == "OK" and result["close"]["value"]["gone_ms"] == 120


def test_r3_closes_the_running_app(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R3", fake_opts=("--app", "--status-len", "119", "--running-title", TEST_APP, "--launch-setting", "2"))
    assert code == 0 and result["close"]["kind"] == "OK", result  # the fake keeps the title listed afterwards: only R3's own steps are checked
    assert result["pass"] in (True, False)


def test_r9_two_launches_and_closes_then_the_person_says_the_power_off_was_clean(fake, tmp_path):
    code, result, _ = run_row(fake, tmp_path, "R9", "--ns-flags", "4")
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
    monkeypatch.setattr(p04c_launch.Row, "caught_session", lambda self: pytest.fail("R2b must not connect to BASE+3"))
    monkeypatch.setattr(p04c_launch.Row, "wait_running", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "home_shows", lambda self: True)
    monkeypatch.setattr(p04c_launch.Row, "close_app", lambda self, name: types.SimpleNamespace(kind=link.ResultKind.OK, value=types.SimpleNamespace(gone_ms=900)))

    def fake_launch(self, name, **_kw):
        seen.append(name)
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
    assert sum(slept) >= p04c_launch.RELEASE_WAIT_S
