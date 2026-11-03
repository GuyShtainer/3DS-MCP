"""Regression tests for the pre-review findings of lane D (B1-B4, M1-M9 and the minors).

Each test asserts the CORRECT behaviour; the pre-review ran them against the unfixed code and they failed.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import struct
import threading

import pytest
from probe_fakes import BOOT_PATH, SHOT_DIR, FakeFbi
from test_probe_scripts import SYMS, Env, calibrate, clear_census  # noqa: F401  (Env is used by the fixture)
from test_probe_shot import build

from probe import _b_api, httpserve, runenv, shot
from probe.rsp import RspClient, Rule7Violation, VFileError
from probe.scripts import _common as c
from probe.scripts import (
    p01b_drill,
    p01c_wireless_toggle,
    p02a_default_combo,
    p02b_census,
    p04_vrun,
    p08_fbi,
    p09_soak,
)


@pytest.fixture
def env(rig, tmp_path):
    runenv.config_dir().mkdir(parents=True, exist_ok=True)
    (runenv.config_dir() / "console.toml").write_text('combo = "L+Y"\n')
    e = Env(rig, tmp_path)
    yield e
    if e.fbi:
        e.fbi.close()


def a_probe(env, **extra):
    ns = argparse.Namespace(host="127.0.0.1", run_dir=str(env.run_dir), ir_port=4950, gdb_port=4000,
                            vfile_port=4002, debug=False, **extra)
    return c.Probe("x", ns, env.deps())


# ---- B1: a missed combo outside the test app stops, and the macro refuses to go on ------------------------
def test_b1_missed_combo_outside_test_app_must_stop(rig, tmp_path):
    rig.console.ignore_next_combo = 1
    macro = build(rig, tmp_path, inert=False)
    macro.delays_ms = [325.0, 326.0, 324.0]
    result = macro.take("home")
    assert result.status == "missed" and result.must_stop
    plays = len(rig.guard.plays)
    with pytest.raises(shot.MacroError):
        macro.take("again")                                   # no caller can loop over a stop
    assert len(rig.guard.plays) == plays


def test_b1_missed_combo_in_the_test_app_is_not_a_stop(rig, tmp_path):
    rig.console.ignore_next_combo = 1
    macro = build(rig, tmp_path)
    result = macro.take("missed")
    assert result.status == "missed" and not result.must_stop and len(rig.guard.plays) == 1


def test_b1_census_sends_no_second_combo_after_a_miss_in_home(env):
    env.answers = {"Did the screen change": "n", "Did either B": "y"}
    orig = env.say
    mark = []

    def say(text):
        if "Context home" in text:
            env.rig.console.ignore_next_combo = 50
            mark.append(len(env.rig.guard.plays))
        orig(text)

    env.say = say
    assert p02b_census.main(env.argv("--contexts", "test_app,home"), env.deps()) == 1
    combos_in_home = [p for p in env.rig.guard.plays[mark[0]:] if p and p[0]["buttons"] == ["L", "Y"]]
    assert len(combos_in_home) == 1


# ---- B2: foreground check before combo + A; the soak stops when the app is gone -------------------------------
def test_b2_no_combo_when_the_test_app_frame_is_frozen(rig, tmp_path):
    macro = build(rig, tmp_path)
    rig.console.pause("home", rig.clock.mono())
    result = macro.take("x")
    assert result.status == "not_foreground" and result.must_stop
    assert rig.guard.plays == []


def test_b2_soak_stops_when_the_frame_stalls(env):
    gone = {"at": None}
    orig = env.rig.guard.play

    def play(script):
        if gone["at"] is None and env.rig.clock.mono() > 40:
            gone["at"] = env.rig.clock.mono()
            env.rig.console.pause("home", gone["at"])           # the app exits: HOME is in front
        return orig(script)

    env.rig.guard.play = play
    assert p09_soak.main(env.argv("--minutes", "20", "--shot-s", "900"), env.deps()) == 1
    soak = env.result("p09_soak")["soak"]
    assert "frame_stalled" in soak["stopped_early"]
    assert env.udp[-1][0] == _b_api.ir.neutral_packet()


# ---- B3: install poll exhaustion sends no B -------------------------------------------------------------------
def test_b3_install_wait_exhaustion_sends_no_b(env, tmp_path, monkeypatch):
    env.fbi = FakeFbi(ack=True, gated=True)               # the user never answers: no GET, no ack
    calibrate(env)
    cia = tmp_path / "app.cia"
    cia.write_bytes(b"c" * 100)
    monkeypatch.setattr(p08_fbi, "INSTALL_LIMIT_S", 3.0)
    argv = env.argv("--stage", "install", "--cia", str(cia), "--lan-addr", "127.0.0.1",
                    "--fbi-port", str(env.fbi.port), "--repeat", "1")
    assert p08_fbi.main(argv, env.deps()) == 1
    assert "no B was sent" in env.result("p08_fbi-install")["outcome"]
    nav_b = [{"buttons": ["B"], "ms": p08_fbi.PRESS_MS}, {"buttons": [], "ms": p08_fbi.GAP_MS}]
    assert nav_b not in env.rig.guard.plays            # the navigator's B never went out


def test_p08_install_checks_its_arguments_before_any_input(env):
    calibrate(env)
    plays = len(env.rig.guard.plays)
    assert p08_fbi.main(env.argv("--stage", "install"), env.deps()) == 1
    assert len(env.rig.guard.plays) == plays


# ---- B4: no open of a log the running app holds ----------------------------------------------------------------
def test_b4_logs_are_opened_only_after_the_app_is_closed(env):
    # FakeStub records a violation (checked at teardown) for any open of edges.csv / frames.csv while it runs
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    assert "keys_the_app_saw" in env.result("p02a_default_combo")      # read after the close prompt


# ---- M1 / M2 ---------------------------------------------------------------------------------------------------
def test_m1_home_context_uses_a_human_closed_check(env):
    env.answers = {"Did the screen change": "n", "Did either B": "y"}
    assert p02b_census.main(env.argv("--contexts", "test_app,home"), env.deps()) == 0
    assert any("CLOSED" in p for p in env.prompts)                    # the human question, not g_frame


def test_m2_p08_needs_the_census(env):
    calibrate(env)
    (env.run_dir / "p02b_census.json").unlink()
    close = ("--stage", "close", "--close-x", "100", "--close-y", "120")
    assert p08_fbi.main(env.argv(*close), env.deps()) == 1
    assert "no census result" in env.result("p08_fbi-close")["outcome"]
    clear_census(env, ["home"])
    env.answers = {"touch x": "100", "touch y": "120", "Marked Close point": "100 120"}
    assert p08_fbi.main(env.argv(*close), env.deps()) == 0


# ---- M3: raw hold ------------------------------------------------------------------------------------------------
def test_m3b_raw_hold_leaves_no_thread_reading_stdin(env):
    probe = a_probe(env)
    before = threading.active_count()
    p01b_drill.raw_hold(probe)
    assert threading.active_count() == before
    assert 9.9 <= env.rig.clock.mono() <= 11.0


def test_m3_raw_hold_ends_with_one_neutral_on_sigterm(env):
    probe = a_probe(env)
    calls = []

    def key_ready(timeout):
        calls.append(timeout)
        if len(calls) == 3:
            os.kill(os.getpid(), signal.SIGTERM)
        env.rig.clock.sleep(timeout)
        return False

    probe.deps.key_ready = key_ready
    previous = signal.getsignal(signal.SIGTERM)
    with pytest.raises(KeyboardInterrupt):
        p01b_drill.raw_hold(probe)
    neutral = _b_api.ir.neutral_packet()
    assert [d for d, _ in env.udp].count(neutral) == 1 and env.udp[-1][0] == neutral
    assert signal.getsignal(signal.SIGTERM) == previous              # handler restored


def test_m3_raw_hold_enter_ends_early_and_reads_the_line(env):
    probe = a_probe(env)
    probe.deps.key_ready = lambda timeout: (env.rig.clock.sleep(timeout), env.rig.clock.mono() > 2)[1]
    p01b_drill.raw_hold(probe)
    assert env.rig.clock.mono() < 4 and env.udp[-1][0] == _b_api.ir.neutral_packet()


# ---- M4 -----------------------------------------------------------------------------------------------------------
def test_m4_guard_idle_is_false_for_an_unreachable_guard(env):
    env.rig.guard.unreachable = True
    assert a_probe(env).guard_idle() is False
    env.rig.guard.unreachable = False
    assert a_probe(env).guard_idle() is True
    env.rig.guard.idle = False
    assert a_probe(env).guard_idle() is False


def test_m4_raw_hold_and_wireless_toggle_refuse_an_unreachable_guard(env):
    env.rig.guard.unreachable = True
    with pytest.raises(c.StopProbe):
        p01b_drill.raw_hold(a_probe(env))
    assert p01c_wireless_toggle.main(env.argv(), env.deps()) == 1
    assert env.udp[0][0] == _b_api.ir.neutral_packet() and len(env.udp) == c.NEUTRAL_REPEATS


# ---- M5: one connection per port ----------------------------------------------------------------------------------
def test_m5_fake_flags_a_second_connection_to_one_port(rig):
    first = rig.connect("127.0.0.1", 4002, 2)
    second = rig.connect("127.0.0.1", 4002, 2)
    assert rig.stub.violations and "second simultaneous connection" in rig.stub.violations[0]
    first.close()
    second.close()
    rig.stub.violations.clear()


def test_m5_probe_refuses_a_second_client_on_a_port(env):
    probe = a_probe(env)
    first = probe.vfile_client()
    with pytest.raises(c.StopProbe):
        probe.vfile_client()
    probe.release(first)
    probe.vfile_client()                                              # free again
    probe.close()


# ---- M6: each script keeps the shots of the one before ------------------------------------------------------------------
def test_m6_second_script_does_not_overwrite_the_first_scripts_shots(env):
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    shots_dir = env.run_dir / "shots"
    first = {f.name: f.read_bytes() for f in shots_dir.glob("shot-*_top.bmp")}
    names1 = [s["top_name"] for s in json.loads((shots_dir / "shots.json").read_text())]
    env.answers = {"Did the screen change": "n"}
    assert p02b_census.main(env.argv("--contexts", "test_app"), env.deps()) == 0
    after = {f.name: f.read_bytes() for f in shots_dir.glob("shot-*_top.bmp")}
    assert all(after[name] == data for name, data in first.items()) and len(after) > len(first)
    names2 = [s["top_name"] for s in json.loads((shots_dir / "shots.json").read_text())]
    assert names2[:len(names1)] == names1 and len(names2) > len(names1)


# ---- M7: only attributable shots are deleted ---------------------------------------------------------------------------------
def test_m7_foreign_file_in_the_window_is_not_deleted(rig, tmp_path):
    rig.console.ignore_next_combo = 1                  # our combo misses; somebody took a shot of their own
    macro = build(rig, tmp_path)
    stem = rig.console.stem_at(rig.clock.mono() + 0.35)
    for side in ("top", "bot"):
        rig.console.shot_files[f"{SHOT_DIR}/{stem}_{side}.bmp"] = (0.0, rig.console.top_img)
    result = macro.take("x")
    assert rig.console.unlinked == [] and result.left_on_sd


def test_m7_unlink_refuses_a_path_this_run_did_not_make(rig):
    client = RspClient("127.0.0.1", 4002, connect=rig.connect)
    with pytest.raises(Rule7Violation):
        client.vfile.unlink(BOOT_PATH, owned=set())
    assert rig.console.unlinked == []
    client.close()


def test_m7_unattributed_first_shots_are_left_when_no_reader_proves_them(rig, tmp_path):
    macro = build(rig, tmp_path)
    macro._read_last_shot = None                       # nothing proves the wide-window match
    result = macro.take("x")
    assert result.ok and rig.console.unlinked == [] and result.left_on_sd


# ---- T bookkeeping ------------------------------------------------------------------------------------------------------------
def test_seed_after_the_first_shot_replaces_the_default(rig, tmp_path):
    macro = build(rig, tmp_path, fixed=True)
    macro.take("one")
    macro.seed_result_lines(300, 700)
    assert macro.max_convert_write_ms == 1000
    macro.seed_result_lines(100, 100)
    assert macro.max_convert_write_ms == 1000          # later readings can only raise T


def test_t_growth_in_a_child_macro_is_shared(rig, tmp_path):
    macro = build(rig, tmp_path)
    child = macro.with_config(macro.cfg)
    child.max_convert_write_ms = 4321
    assert macro.max_convert_write_ms == 4321


# ---- minors ------------------------------------------------------------------------------------------------------------------------
def test_stale_stat_open_restats_a_file_that_vanished(rig):
    client = RspClient("127.0.0.1", 4002, connect=rig.connect)
    assert client.vfile.exists(BOOT_PATH)
    del rig.console.files[BOOT_PATH]
    with pytest.raises(VFileError):
        client.vfile.read_file(BOOT_PATH)
    assert not [line for line in rig.stub.log if line.startswith("vFile:open")]
    client.close()


def test_open_of_a_directory_is_stopped_by_the_opens_errno(rig):
    # Luma's stat cannot tell a folder from a file (tio.c), so the open is sent and the server's EISDIR stops it
    client = RspClient("127.0.0.1", 4002, connect=rig.connect)
    with pytest.raises(VFileError):
        client.vfile.read_file("sdmc:/3ds-mcp")
    assert rig.stub.violations == ["open of a directory: sdmc:/3ds-mcp"]
    rig.stub.violations.clear()
    client.close()


def test_pipelining_failure_reconnects_instead_of_desyncing(rig):
    client = RspClient("127.0.0.1", 4002, connect=rig.connect)
    first_sock = client.sock
    real = client._recv_payload
    calls = {"n": 0}

    def flaky():
        calls["n"] += 1
        if calls["n"] == 2:
            raise TimeoutError("fake stall")
        return real()

    client._recv_payload = flaky
    with pytest.raises(TimeoutError):
        client.vfile.exists_many([BOOT_PATH, "sdmc:/nope", BOOT_PATH])
    assert client.sock is not first_sock
    client._recv_payload = real
    assert client.vfile.exists(BOOT_PATH)
    client.close()


def test_complete_is_not_true_after_only_aborted_requests(tmp_path):
    big = tmp_path / "big.cia"
    big.write_bytes(b"x" * (24 * 1024 * 1024))
    served = httpserve.serve_file(big, "127.0.0.1")
    try:
        host, port = served.url.split("/")[2].split(":")
        for _ in range(5):
            s = socket.create_connection((host, int(port)))
            s.sendall(f"GET /{served.token} HTTP/1.0\r\n\r\n".encode())
            s.recv(1000)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            s.close()
        assert not served.complete
    finally:
        served.close()


def test_run_dir_inside_a_git_checkout_is_refused(tmp_path):
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True)
    with pytest.raises(runenv.ConfigError):
        runenv.run_dir(str(repo / "out"))


def test_p04_vrun_only_for_the_test_app_and_stops_on_an_error_reply(env):
    env.rig.console.process_alive = False
    assert p04_vrun.main(env.argv("--title-id", "0004000000000001"), env.deps()) == 1
    assert not any(line.startswith("vRun") for line in env.rig.stub.log)


def test_stop_all_tries_every_neutral_even_if_one_send_fails(env):
    probe = a_probe(env)
    sent = []

    def flaky(data, addr):
        sent.append(data)
        if len(sent) == 1:
            raise OSError("network down")

    probe.deps.udp_send = flaky
    probe.stop_all()
    assert len(sent) == c.NEUTRAL_REPEATS and probe.results["stop_notes"]


def test_the_host_defaults_to_console_toml(env):
    (runenv.config_dir() / "console.toml").write_text('combo = "L+Y"\nhost = "127.0.0.1"\n')
    argv = ["--run-dir", str(env.run_dir), *SYMS]
    from probe.scripts import p01c_wireless_toggle as p
    env.rig.guard.unreachable = True
    assert p.main(argv, env.deps()) == 1              # got as far as the guard check: the host was resolved
    assert env.udp and env.udp[0][1][0] == "127.0.0.1"


def test_traceback_only_with_debug(env):
    def boom(probe):
        raise RuntimeError("x")

    assert c.run_probe("boom", boom, ["--host", "127.0.0.1", "--run-dir", str(env.run_dir)], env.deps(), "d") == 2
    assert "traceback" not in env.result("boom")
    assert c.run_probe("boom", boom, ["--host", "127.0.0.1", "--run-dir", str(env.run_dir), "--debug"],
                       env.deps(), "d") == 2
    assert "traceback" in env.result("boom")


def test_recovery_b_that_the_guard_refuses_is_a_stop(rig, tmp_path):
    macro = build(rig, tmp_path)
    macro.max_convert_write_ms = 100
    macro.delays_ms = [323.0, 324.0, 325.0]
    orig = rig.guard.play
    state = {"n": 0}

    def play(script):
        state["n"] += 1
        return orig(script) if state["n"] < 3 else _b_api.PlayResult(False, "no lease")

    rig.guard.play = play
    result = macro.take("short")
    assert result.status == "play_failed" and "recovery" in result.note and result.must_stop


def test_a_malformed_pulled_bmp_is_recorded_not_raised(rig, tmp_path):
    rig.console.top_img = b"not a bmp"
    macro = build(rig, tmp_path)
    result = macro.take("x")
    assert result.status == "pull_failed" and result.left_on_sd


def test_seqlock_rereads_after_the_name(rig):
    from probe_fakes import G_LAST_SHOT_ADDR

    memory = c.AppMemory(RspClient("127.0.0.1", 4002, connect=rig.connect), {"g_shot": G_LAST_SHOT_ADDR})
    reads = []
    real = memory.client.read_memory

    def torn(address, length):
        reads.append(length)
        data = bytearray(real(address, length))
        if len(reads) == 3 and length == 4:                 # the closing seq read differs: a write intervened
            data[0:4] = struct.pack("<I", 99)
        return bytes(data)

    memory.client.read_memory = torn
    result = memory.shot_struct(retries=2)
    assert len(reads) >= 6                                  # the torn read made it retry
    assert result is not None
    memory.client.close()


def test_no_bot_stops_and_records_what_is_left_on_the_sd(rig, tmp_path):
    rig.console.timing.bot = 6.0                       # the _bot file takes longer than the macro waits
    macro = build(rig, tmp_path)
    result = macro.take("x")
    assert result.status == "no_bot" and result.must_stop and result.left_on_sd
    assert len(rig.guard.plays) == 1                   # nothing more was sent
