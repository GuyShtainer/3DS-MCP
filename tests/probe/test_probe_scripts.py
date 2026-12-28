"""Every probe script, end to end, against the fakes (virtual clock, loopback servers)."""
from __future__ import annotations

import ftplib
import json
import socket
import struct

import pytest
from probe_fakes import G_FRAME_ADDR, G_LAST_SHOT_ADDR, G_LOSS_ADDR, FakeFbi, FakeFtp

from probe import _b_api, runenv
from probe.scripts import (
    _common as c,
)
from probe.scripts import (
    p01_basics,
    p01_count,
    p01b_drill,
    p01c_wireless_toggle,
    p02a_default_combo,
    p02b_census,
    p03_gdb_clock,
    p04_vrun,
    p05_vfile,
    p06_camera,
    p07_ftpd_clock,
    p08_fbi,
    p09_soak,
)

SYMS = ["--sym", f"g_frame={G_FRAME_ADDR:#x}", "--sym", f"g_shot={G_LAST_SHOT_ADDR:#x}",
        "--sym", f"g_loss={G_LOSS_ADDR:#x}"]


class Env:
    """Deps builder plus a scripted user."""

    def __init__(self, rig, tmp_path, answers=None):
        self.rig, self.tmp = rig, tmp_path
        self.udp: list[tuple[bytes, tuple]] = []
        self.said: list[str] = []
        self.prompts: list[str] = []
        self.answers = answers or {}
        self.fbi = None
        self.ftp = None
        self.run_dir = tmp_path / "run"

    def ask(self, prompt: str) -> str:
        self.prompts.append(prompt)
        if "'launch-prompt'" in prompt:          # the next A starts the app: it appends its block to boot.txt
            self.rig.console.files["sdmc:/3ds-mcp/testapp/boot.txt"] += b"build-id: TESTBUILD1\nstart_ms=1\n"
        for needle, reply in self.answers.items():
            if needle in prompt:
                if isinstance(reply, list):
                    return reply.pop(0) if len(reply) > 1 else reply[0]
                return reply
        if "[Enter" in prompt:
            return ""
        if "[y/n]" in prompt:
            return "y"
        if "converting" in prompt or "'writing'" in prompt:
            return "900"                  # realistic result-screen times, so T is long enough
        if "touch x" in prompt or "touch y" in prompt:
            return "100"
        return "1"

    def connect(self, host, port, timeout):
        if (self.fbi is not None and port == self.fbi.port) or (self.ftp is not None and port == self.ftp.port):
            return socket.create_connection(("127.0.0.1", port), timeout)
        return self.rig.connect(host, port, timeout)

    def ftp_factory(self, host, port):
        ftp = ftplib.FTP()
        ftp.connect("127.0.0.1", self.ftp.port, timeout=10)
        ftp.login()
        return ftp

    def deps(self, **extra) -> c.Deps:
        return c.Deps(clock=self.rig.clock, guard=self.rig.guard, connect=self.connect,
                      udp_send=lambda data, addr: self.udp.append((data, addr)), ftp_factory=self.ftp_factory,
                      ask=self.ask, say=self.say, run_command=lambda cmd: "Camera:\n  Fake Cam",
                      **{"key_ready": self.key_ready, **extra})

    def say(self, text: str) -> None:
        self.said.append(text)
        if "Close the test app" in text:                  # the operator closes the app: it releases its files
            self.rig.console.app_holds_files = False

    def key_ready(self, timeout: float) -> bool:
        """No user typing: the wait is virtual time; Enter never comes."""
        self.rig.clock.sleep(timeout)
        return False

    def argv(self, *more):
        return ["--host", "127.0.0.1", "--run-dir", str(self.run_dir), *SYMS, *more]

    def result(self, name):
        return json.loads((self.run_dir / f"{name}.json").read_text())


@pytest.fixture
def env(rig, tmp_path):
    from probe import runenv
    runenv.config_dir().mkdir(parents=True, exist_ok=True)
    (runenv.config_dir() / "console.toml").write_text('combo = "L+Y"\n')
    e = Env(rig, tmp_path)
    yield e
    if e.fbi:
        e.fbi.close()
    if e.ftp:
        e.ftp.close()


def test_p01_basics_each_input_acts_once(env):
    assert p01_basics.main(env.argv(), env.deps()) == 0
    data = env.result("p01_basics")
    assert data["each_acts_once"] is True and set(data["edge_counts"]) == set(p01_basics.IN_APP_INPUTS)
    assert "HOME" in data["home_effects"] and "HOME" not in data["edge_counts"]


def test_p03_gdb_clock_saves_bootstrap(env):
    assert p03_gdb_clock.main(env.argv("--build-id", "TESTBUILD1"), env.deps()) == 0
    data = env.result("p03_gdb_clock")
    assert data["cfw_version"] and len(data["reads_while_halted"]) == 20 and data["m_while_continued_works"]
    assert abs(data["clock"]["offset_ms"] - env.rig.console.offset_ms) < 6
    assert (env.run_dir / "clock.json").is_file()


def test_p03_refuses_wrong_build_id(env):
    assert p03_gdb_clock.main(env.argv("--build-id", "OTHER"), env.deps()) == 1
    assert "build id" in env.result("p03_gdb_clock")["outcome"]


def test_p05_vfile_results(env):
    env.rig.stub.open_limit = 32
    assert p05_vfile.main(env.argv(), env.deps()) == 0
    data = env.result("p05_vfile")
    assert data["open_33"]["is_emfile"] and data["opens_before_failure"] == 32
    assert data["open_after_reconnect"] == "ok"
    assert data["pipelined_stats"]["in_order_and_equal"]
    assert all(r["sha1_match"] for r in data["file_roundtrip"]["reads"].values())
    assert data["rtt_ms"]["n"] == 200
    assert env.rig.console.unlinked == ["sdmc:/3ds-mcp/probe.bin"]


def test_p01_count_clean_and_with_a_lost_press(env):
    argv = env.argv("--phase", "sweep", "--presses", "12", "--pairs", "50/50,100/100")
    assert p01_count.main(argv, env.deps()) == 0
    clean = env.result("p01_count-sweep")["report"]
    assert clean["loss"]["count"] == 0 and clean["loss"]["method"] == "rule-of-three"
    assert clean["presses"] == 24
    env.rig.console.drop_press_indexes = {env.rig.console._press_count + 15}   # 4th press of pair two
    assert p01_count.main(argv, env.deps()) == 0
    lossy = env.result("p01_count-sweep")
    assert lossy["report"]["loss"]["count"] == 1 and lossy["report"]["loss"]["method"] == "clopper-pearson-95"
    assert lossy["report"]["per_segment"]["100/100"]["events"] == 1
    assert lossy["best_pair"] == "50/50"


def test_p01_count_final_uses_best_pair_of_sweep(env):
    assert p01_count.main(env.argv("--phase", "sweep", "--presses", "5", "--pairs", "50/50,100/100"), env.deps()) == 0
    assert p01_count.main(env.argv("--phase", "final", "--presses", "8"), env.deps()) == 0
    assert env.result("p01_count-final")["pairs"] in ([[150, 150]], [[100, 100]], [[50, 50]])


def test_stop_rule_aborts_guard_and_sends_neutral(env):
    env.answers = {"[Enter": "stop"}
    assert p01_count.main(env.argv("--phase", "sweep", "--presses", "5"), env.deps()) == 1
    data = env.result("p01_count-sweep")
    assert data["outcome"].startswith("stopped") and env.rig.guard.aborts == 1
    neutrals = [d for d, _ in env.udp if d == _b_api.ir.neutral_packet()]
    assert len(neutrals) == c.NEUTRAL_REPEATS and all(a == ("127.0.0.1", 4950) for _, a in env.udp)


def test_p01b_raw_hold_self_ends_with_neutral_and_needs_idle_guard(env):
    killed = []

    class Proc:
        def kill(self):
            killed.append(1)

    assert p01b_drill.main(env.argv(), env.deps(spawn=lambda probe: Proc())) == 0
    first = env.udp[0][0]
    pad = struct.unpack("<5I", first)[0]
    assert pad == 0x0FFF & ~(1 << 8)                         # R held
    assert env.udp[1][0] == _b_api.ir.neutral_packet()        # exactly one neutral right after
    assert len(killed) == 3
    data = env.result("p01b_drill")
    assert data["guard_sigkill"]["r_stuck"] is True
    env.rig.guard.idle = False
    assert p01b_drill.main(env.argv(), env.deps(spawn=lambda probe: Proc())) == 1
    assert env.udp[-1][0] == _b_api.ir.neutral_packet()


def test_raw_hold_is_capped_at_ten_seconds(env):
    probe = c.Probe("x", __import__("argparse").Namespace(host="127.0.0.1", run_dir=str(env.run_dir), ir_port=4950), env.deps())
    import threading
    release = threading.Event()
    probe.deps.ask = lambda prompt: release.wait(30) and ""   # nobody ever presses Enter
    before = env.rig.clock.mono()
    p01b_drill.raw_hold(probe)
    release.set()
    assert 9.9 <= env.rig.clock.mono() - before <= 10.5
    assert env.udp[-1][0] == _b_api.ir.neutral_packet()


def test_p02a_three_fixed_shots_seed_T_and_calibrate(env):
    env.rig.console.combo = frozenset(runenv.DEFAULT_COMBO)      # the console still has Rosalina's default
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    data = env.result("p02a_default_combo")
    assert len(data["shots"]) == 3 and all(s["status"] == "ok" for s in data["shots"]), data["shots"]
    assert all(s["last_shot_match"] for s in data["shots"])
    assert data["loss"]["ring_dropped"] == 0
    assert len(json.loads((env.run_dir / "calibration.json").read_text())["delays_ms"]) == 3


def test_p02b_census_test_app_then_home(env):
    env.answers = {"Did the screen change": "n", "Did either B": "n"}
    env.rig.console.combo = frozenset({"L", "Y"})
    assert p02b_census.main(env.argv("--contexts", "test_app,home"), env.deps()) == 0
    data = env.result("p02b_census")
    assert len(data["census"]["test_app"]["rows"]) == 10
    assert [r["gap_ms"] for r in data["census"]["test_app"]["rows"][:5]] == list(p02b_census.GAP_SWEEP_MS)
    assert data["allowed_contexts"] == ["test_app", "home"]


def test_p02b_context_stops_at_first_change(env):
    env.answers = {"Did the screen change": "y"}
    assert p02b_census.main(env.argv("--contexts", "test_app"), env.deps()) == 0
    data = env.result("p02b_census")
    assert len(data["census"]["test_app"]["rows"]) == 1 and data["allowed_contexts"] == []
    # a non-test context with fewer than 3 calibrated delays is refused (wide window is test-app only)
    assert p02b_census.main(env.argv("--contexts", "home"), env.deps()) == 2


def test_p07_ftpd_filters_to_own_shots_and_fits_clock(env):
    env.rig.console.combo = frozenset(runenv.DEFAULT_COMBO)
    env.ftp = FakeFtp(env.rig.console)
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    assert p07_ftpd_clock.main(env.argv(), env.deps()) == 0
    raw = (env.run_dir / "p07_ftpd_clock.json").read_text()
    assert "other-private-file" not in raw
    data = json.loads(raw)
    assert data["throughput"]["roundtrip_ok"] and data["run_shots_listed"] == 3
    assert data["fit"]["n"] == 3 and data["fit"]["residual_std"] < 5.0


def test_fit_line_exact():
    fit = p07_ftpd_clock.fit_line([0, 1, 2, 3], [5, 7, 9, 11])
    assert fit["slope"] == pytest.approx(2.0) and fit["residual_std"] == pytest.approx(0.0, abs=1e-9)
    with pytest.raises(ValueError):
        p07_ftpd_clock.fit_line([1], [1])


def test_p06_camera_stub_and_real(env):
    assert p06_camera.main(env.argv(), env.deps()) == 0
    assert env.result("p06_camera")["status"].startswith("stub")
    assert p06_camera.main(env.argv("--real"), env.deps()) == 0
    data = env.result("p06_camera")
    assert "Fake Cam" in data["device_list"] and data["classifier_accuracy"]["open"] == 1.0


def test_p01c_wireless_toggle(env):
    assert p01c_wireless_toggle.main(env.argv(), env.deps()) == 0
    data = env.result("p01c_wireless_toggle")
    assert data["gdb_after_toggle"]["alive"] and data["home_moved"]


def test_p04_vrun_and_kill(env):
    env.rig.console.process_alive = False
    assert p04_vrun.main(env.argv(), env.deps()) == 0
    data = env.result("p04_vrun")
    assert data["g_frame_advances"] is True and data["gone_after_k"] and data["gone_before"]
    env.rig.console.process_alive = True
    assert p04_vrun.main(env.argv(), env.deps()) == 1       # still listed -> stop, no vRun
    assert not any(line.startswith("vRun") for line in env.rig.stub.log[-5:])


def test_p09_soak_short(env):
    argv = env.argv("--minutes", "4", "--shot-s", "90")
    assert p09_soak.main(argv, env.deps()) == 0
    soak = env.result("p09_soak")["soak"]
    assert soak["pings"] >= 40 and soak["reads"] >= 7 and soak["shots"] == 2
    assert soak["drops"] == [] and soak["stopped_early"] is None


def test_p09_soak_records_a_shot_that_left_the_menu_open_and_stops(env):
    env.rig.console.b_closes = False
    argv = env.argv("--minutes", "4", "--shot-s", "60")
    assert p09_soak.main(argv, env.deps()) == 1                 # a stuck menu needs the user: stop rule fires
    soak = env.result("p09_soak")["soak"]
    assert soak["drops"] and soak["drops"][0]["kind"] == "shot" and "stuck_open" in soak["stopped_early"]
    assert env.rig.guard.aborts == 1 and env.udp[-1][0] == _b_api.ir.neutral_packet()


def clear_census(env, contexts=None):
    env.run_dir.mkdir(parents=True, exist_ok=True)
    names = contexts if contexts is not None else list(p02b_census.ALL_CONTEXTS)
    (env.run_dir / "p02b_census.json").write_text(json.dumps({"allowed_contexts": names}))


def calibrate(env):
    env.rig.console.combo = frozenset(runenv.DEFAULT_COMBO)      # P0.2a runs before the remap
    assert p02a_default_combo.main(env.argv(), env.deps()) == 0
    env.rig.console.combo = frozenset({"L", "Y"})                # row 7 remapped it; console.toml says L+Y
    clear_census(env)


def test_p08_install_stage(env, tmp_path):
    env.fbi = FakeFbi(fetch=True, ack=True)
    calibrate(env)
    cia = tmp_path / "app.cia"
    cia.write_bytes(b"c" * 5000)
    argv = env.argv("--stage", "install", "--cia", str(cia), "--lan-addr", "127.0.0.1",
                    "--fbi-port", str(env.fbi.port), "--repeat", "1")
    assert p08_fbi.main(argv, env.deps()) == 0
    assert len(env.fbi.received) == 1 and env.fbi.received[0].startswith(b"http://127.0.0.1:")
    round1 = env.result("p08_fbi-install")["round1"]
    assert round1["file_size"] == 5000 and round1["whole_file_served"] and round1["gets"] == 1
    assert round1["ack_byte"] == 0 and round1["range_seen"] is False
    presses = [s[0]["buttons"] for s in env.rig.guard.plays if s[0]["buttons"] in (["B"], ["UP"])]
    assert ["B"] in presses


def test_p08_install_refuses_a_non_expected_prompt_with_one_b(env, tmp_path):
    env.fbi = FakeFbi(ack=True, gated=True)
    calibrate(env)
    cia = tmp_path / "app.cia"
    cia.write_bytes(b"c" * 100)
    env.answers = {"does it show 'Install from": "n"}
    argv = env.argv("--stage", "install", "--cia", str(cia), "--lan-addr", "127.0.0.1",
                    "--fbi-port", str(env.fbi.port), "--repeat", "1")
    plays_before = len(env.rig.guard.plays)
    assert p08_fbi.main(argv, env.deps()) == 1
    assert env.rig.guard.plays[-1][0]["buttons"] == ["B"] and len(env.rig.guard.plays) > plays_before


def test_p08_needs_calibration(env, tmp_path):
    cia = tmp_path / "app.cia"
    cia.write_bytes(b"c")
    clear_census(env)
    (env.run_dir / "clock.json").write_text(json.dumps({"offset_ms": 0.0}))
    argv = env.argv("--stage", "launch")
    assert p08_fbi.main(argv, env.deps()) == 1
    assert "calibration" in env.result("p08_fbi-launch")["outcome"]


def test_p08_launch_stage_walks_route_f_and_records_the_index(env):
    calibrate(env)
    env.answers = {"Index of the test app": "0"}
    assert p08_fbi.main(env.argv("--stage", "launch", "--build-id", "TESTBUILD1"), env.deps()) == 0
    result = env.result("p08_fbi-launch")
    assert result["build_id_after_launch"] is True and result["test_app_index"] == "0"
    steps = [step["buttons"] for play in env.rig.guard.plays for step in play]
    assert steps.count(["DOWN"]) == 6 and ["UP"] not in steps            # DOWN x6 from item 0, no UP


def test_p08_close_stage_touches_twice_and_records_the_point(env):
    calibrate(env)
    env.answers = {"touch x": "100", "touch y": "120", "Marked Close point": "100 120"}
    assert p08_fbi.main(env.argv("--stage", "close", "--close-x", "100", "--close-y", "120"), env.deps()) == 0
    result = env.result("p08_fbi-close")
    assert result["touch_precheck"]["within_4px"] is True and result["close_point"] == [100, 120]
    touches = [s[0] for s in env.rig.guard.plays if "touch" in s[0]]
    assert [t["touch"] for t in touches] == [[100, 120], [100, 120]]       # exactly the two touches of E3


def test_scripts_write_only_under_the_state_dir(env, tmp_path):
    import pathlib
    before = {p: p.stat().st_mtime_ns for p in pathlib.Path(".").glob("*.json")}   # a checkout with a built app holds its record
    p06_camera.main(env.argv(), env.deps())
    assert list(env.run_dir.iterdir())
    assert {p: p.stat().st_mtime_ns for p in pathlib.Path(".").glob("*.json")} == before


def test_p08_needs_a_cleared_census(env):
    calibrate(env)
    plays = len(env.rig.guard.plays)
    clear_census(env, ["fbi_main"])
    assert p08_fbi.main(env.argv("--stage", "launch"), env.deps()) == 1
    assert "census did not clear" in env.result("p08_fbi-launch")["outcome"]
    (env.run_dir / "p02b_census.json").unlink()
    assert p08_fbi.main(env.argv("--stage", "launch"), env.deps()) == 1
    assert "no census result" in env.result("p08_fbi-launch")["outcome"]
    assert len(env.rig.guard.plays) == plays                      # not one key was sent


def test_probes_refuse_a_threeds_mcp_from_another_tree(monkeypatch, tmp_path):
    import threeds_mcp
    from probe.scripts import _common

    assert _common.foreign_package() is None
    monkeypatch.setattr(threeds_mcp, "__file__", str(tmp_path / "other" / "threeds_mcp" / "__init__.py"))
    assert "not from this tree" in _common.foreign_package()
    assert _common.run_probe("x", lambda p: None, [], None, "x") == 3


def test_guard_screen_names_its_version_and_tree():
    from threeds_mcp import __version__, guard

    assert guard.source_line().startswith(f"v{__version__} from ")
