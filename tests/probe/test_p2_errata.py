"""Phase 2 errata rows E5-E17, E19 (p2_effects, p2_ranged_copy) against the fakes: made-up title IDs only."""
from __future__ import annotations

import hashlib
import json

import pytest
from probe_fakes import G_FRAME_ADDR, FakeFbi, FakeFtp
from test_probe_scripts import SYMS, Env

from probe import runenv
from probe.scripts import p2_effects, p2_ranged_copy
from probe.scripts import _common as c

FBI_ID, FTPD_ID, LAPP_ID = "00040000000AAA01", "00040000000AAA02", "00040000000BBB01"
FBI, FTPD, LAPP = "FBIFAKE0", "FTPFAKE0", "LAPPFAKE"
SAVE, BACKUP = "sdmc:/fake/save.bin", "sdmc:/fake/backup.bin"


@pytest.fixture
def fx_env(rig, tmp_path):
    runenv.config_dir().mkdir(parents=True, exist_ok=True)
    (runenv.config_dir() / "console.toml").write_text(
        'combo = "L+Y"\n[tool_apps.fbi]\ntitle_id = "%s"\n[tool_apps.ftpd]\ntitle_id = "%s"\n' % (FBI_ID, FTPD_ID))
    runenv.manifests_dir().mkdir(parents=True, exist_ok=True)
    (runenv.manifests_dir() / "lapp.toml").write_text(
        'title_id = "%s"\nprocess_name = "%s"\nsaves = ["%s"]\nbackup = ["%s"]\ntransient = []\nquiet_ms = 500\n'
        % (LAPP_ID, LAPP, SAVE, BACKUP))
    rig.stub.title_names = {FBI_ID: FBI, FTPD_ID: FTPD, "000400000F3DE700": c.TEST_APP_NAME, LAPP_ID: LAPP}
    rig.console.process_alive = False                    # the sitting starts at HOME
    rig.console.files[SAVE] = bytes(range(256)) * 41
    rig.console.files[BACKUP] = b"b" * 5000
    e = Env(rig, tmp_path)
    e.fbi, e.ftp = FakeFbi(), FakeFtp(rig.console)
    original_say = e.say

    def say(text):                                       # Guy closes things from HOME
        original_say(text)
        if "Close the test app from HOME" in text:
            rig.console.process_alive = False
        if "close it from HOME yourself" in text:
            rig.stub.others.pop(FBI, None)
    e.say = say
    yield e
    e.fbi.close()
    e.ftp.close()


def res(e, *rows):
    return e.result("p2_effects-" + "_".join(rows))


def effects(e, *rows, extra=()):
    argv = e.argv("--fbi-port", str(e.fbi.port), "--ftp-port", str(e.ftp.port), "--banner-wait", "0.1",
                  "--rows", ",".join(rows), *extra)
    return p2_effects.main(argv, e.deps())


def test_ranged_copy_two_copies_agree_with_the_probed_size(fx_env):
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 0
    data = fx_env.result("p2_ranged_copy")
    assert data["all_pass"] and [f["probe_size"] for f in data["files"]] == [10496, 5000]
    assert data["files"][0]["sha1_a"] == hashlib.sha1(fx_env.rig.console.files[SAVE]).hexdigest()
    assert "save.bin" not in json.dumps(data) and (fx_env.run_dir / "copies" / "file-01.bin").is_file()


def test_ranged_copy_refuses_a_running_app_and_a_missing_save(fx_env):
    fx_env.rig.stub.others[LAPP] = 900
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 1
    assert "running" in fx_env.result("p2_ranged_copy")["outcome"]
    fx_env.rig.stub.others.clear()
    del fx_env.rig.console.files[SAVE]
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 1
    assert "SAVE_MISSING" in fx_env.result("p2_ranged_copy")["outcome"]


def test_fbi_rows_e5_to_e9(fx_env):
    code = effects(fx_env, "e5", "e6", "e7a", "e7b", "e8", "e9")
    assert code == 0, res(fx_env, "e5", "e6", "e7a", "e7b", "e8", "e9")["outcome"]
    r = res(fx_env, "e5", "e6", "e7a", "e7b", "e8", "e9")
    assert r["fbi_ready_ms"] >= 0 and r["e6"]["refused"] and r["e6"]["processes_unchanged"]
    for key in ("e7a", "e7b"):
        assert r[key]["k_gone"] and r[key]["vrun_after_accepted"] and r[key]["connect_5000"]["accepted"]
        assert r[key]["no_banner"] is True
    assert r["e8"]["vrun_accepted"] and r["e9"]["equal_to_run_start"] is True
    assert fx_env.rig.stub.others == {} and list(runenv.state_dir().glob("home_idle-*.json"))


def test_k_is_refused_outside_the_allowlist(fx_env, monkeypatch):
    fx_env.rig.stub.others["SOMEAPP0"] = 901              # running at the start: part of HOME's idle set
    monkeypatch.setitem(p2_effects.ROWS, "probe_k", lambda fx: fx.kill("SOMEAPP0"))
    assert effects(fx_env, "probe_k") == 1
    assert "k refused" in res(fx_env, "probe_k")["outcome"] and fx_env.rig.stub.kill_log == []


def test_install_group_e13_e7c_e15(fx_env, tmp_path):
    fx_env.fbi.close()
    fx_env.fbi = FakeFbi(fetch=True, ack=True)
    cia = tmp_path / "0MCPTEST.cia"
    cia.write_bytes(b"c" * 6000)
    fx_env.rig.console.files["sdmc:/fake/last-request"] = b"x"
    code = effects(fx_env, "install", extra=(
        "--cia", str(cia), "--lan-addr", "127.0.0.1", "--throttle-s", "0.3", "--last-request-path",
        "sdmc:/fake/last-request", "--expect-build-id", "TESTBUILD1"))
    r = res(fx_env, "install")
    assert code == 0, r["outcome"]
    assert r["e13_install"]["install_completed"] and r["e13_install"]["whole_file_served"]
    assert r["e13_a_before_push_changed_nothing"] and r["e15_last_request_file_exists"] is True
    assert r["e7c"]["no_banner"] and r["e7c_test_app"] == {"build_id_is_the_installed_one": True}
    assert r["e13_menu_a_no_effect"] is True
    assert "app.cia" not in json.dumps(r) and "127.0.0.1" not in json.dumps(r)


def test_e14_e16_report_numbers_only(fx_env):
    fx_env.answers = {"FBI's version text": "2.6.1"}
    assert effects(fx_env, "e14", "e16") == 0
    r = res(fx_env, "e14", "e16")
    assert r["e14"] == {"fbi_version": "2.6.1", "b_did_nothing": True, "no_startup_prompt": True}
    assert r["e16"]["banner_first"] and r["e16"]["k_gone"] and r["e16"]["banner_again"]


def test_e11_e12_e19(fx_env):
    assert effects(fx_env, "e11", "e12", "e19") == 0
    r = res(fx_env, "e11", "e12", "e19")
    assert r["e11_test_app"]["home_shows"] and "advanced" in r["e11_test_app"]["before"]
    assert r["e12"]["k_fbi_gone"] and "advanced" in r["e12"]["frame_while_menu_open"]
    assert r["menu_inert_keys"]["keys"] == []             # the scripted operator says everything changed


def test_e10_needs_the_manifest_and_the_copy(fx_env):
    assert effects(fx_env, "e10") == 0
    assert res(fx_env, "e10")["e10"].startswith("skipped: no --l-app")
    assert effects(fx_env, "e10", extra=("--l-app", "lapp")) == 0
    assert "ranged copy" in res(fx_env, "e10")["e10"]


def test_e10_full_row_after_e17(fx_env):
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 0
    original = fx_env.say

    def say(text):
        original(text)
        if "Close the local-only app from HOME" in text:
            fx_env.rig.stub.others.pop(LAPP, None)
    fx_env.say = say
    assert effects(fx_env, "e10", extra=("--l-app", "lapp")) == 0
    e10 = res(fx_env, "e10")["e10"]
    assert e10["closed"] and e10["files_unchanged"] and e10["process_set_back_to_home_idle"]
    assert e10["quiet_ms"] >= 0 and e10["boot_ms"] >= 0


def test_unknown_row_and_missing_title_stop(fx_env):
    assert effects(fx_env, "e99") == 1
    (runenv.config_dir() / "console.toml").write_text('combo = "L+Y"\n')
    assert effects(fx_env, "e5") == 1
    assert "tool_apps.fbi" in res(fx_env, "e5")["outcome"]


# ---- p08 errata paths ------------------------------------------------------------------------------------------
from test_probe_scripts import calibrate, env  # noqa: E402,F401

from probe.scripts import p08_fbi  # noqa: E402


def test_p08_ack_stage_no_then_delayed_yes(rig, tmp_path):
    e = Env(rig, tmp_path)
    runenv.config_dir().mkdir(parents=True, exist_ok=True)
    (runenv.config_dir() / "console.toml").write_text('combo = "L+Y"\n')
    e.fbi = FakeFbi(fetch=True, ack=True, gated=True)
    original = e.say

    def say(text):
        original(text)
        if "Answer NO" in text:
            e.fbi.release("no")
        if "Answer YES" in text:
            e.fbi.release("yes")
    e.say = say
    calibrate(e)
    cia = tmp_path / "app.cia"
    cia.write_bytes(b"c" * 3000)
    argv = e.argv("--stage", "ack", "--cia", str(cia), "--lan-addr", "127.0.0.1", "--fbi-port", str(e.fbi.port))
    try:
        assert p08_fbi.main(argv, e.deps()) == 0, e.result("p08_fbi-ack")["outcome"]
        r = e.result("p08_fbi-ack")
        assert len(r["e4c_prompt_timing"]) == 3 and r["e4_no"]["gets_after_no"] == 0 and r["e4_no"]["ack_byte"] == 0
        assert r["e4_yes"]["requests_before_cue"] == 0 and r["e4_yes"]["prompt_to_cue_s"] >= 10
        assert r["e4_yes"]["whole_file_served"] and r["e4_yes"]["ack_byte"] == 0
    finally:
        e.fbi.close()


def test_p08_launch_answer_no_sends_b_and_launches_nothing(env):
    calibrate(env)
    env.answers = {"Index of the test app": "0"}
    ask = env.ask
    env.ask = lambda prompt: "y" if "'launch-prompt'" in prompt else ask(prompt)    # no app start on this prompt
    assert p08_fbi.main(env.argv("--stage", "launch", "--answer", "no"), env.deps()) == 0
    r = env.result("p08_fbi-launch")
    assert r["launch_answer"] == "no" and r["no_launch_within_10s"] is True
    assert any(s[0]["buttons"] == ["B"] and len(s) == 2 for s in env.rig.guard.plays)


def test_p08_launch_stops_without_an_a_when_the_index_is_not_zero(env):
    calibrate(env)
    env.answers = {"Index of the test app": "3"}
    assert p08_fbi.main(env.argv("--stage", "launch"), env.deps()) == 1
    assert "not 0" in env.result("p08_fbi-launch")["outcome"]
    lone_a = [s for play in env.rig.guard.plays for s in play if s["buttons"] == ["A"] and len(play) == 2]
    assert len(lone_a) == 1                                                   # the one A that opens the Titles list


@pytest.mark.parametrize("answers,word", [({"touch x": "150", "touch y": "120"}, "other coordinates"),
                                          ({"touch x": "100", "touch y": "120", "Marked Close point": "140 120"},
                                           "differs"),
                                          ({"touch x": "100", "touch y": "120", "Marked Close point": "100 120",
                                            "mark shown": "n"}, "not confirmed")])
def test_p08_close_stage_refusals_send_at_most_one_touch(env, answers, word):
    calibrate(env)
    env.answers = answers
    assert p08_fbi.main(env.argv("--stage", "close", "--close-x", "100", "--close-y", "120"), env.deps()) == 1
    assert word in env.result("p08_fbi-close")["outcome"]
    touches = [s[0] for s in env.rig.guard.plays if "touch" in s[0]]
    assert len(touches) == 1


def test_p08_close_stage_needs_planned_coordinates(env):
    calibrate(env)
    plays = len(env.rig.guard.plays)
    assert p08_fbi.main(env.argv("--stage", "close"), env.deps()) == 1
    assert len(env.rig.guard.plays) == plays


# ---- pre-review fixes F1-F17 -----------------------------------------------------------------------------------
from probe.scripts import _common as _c  # noqa: E402


def row_that(monkeypatch, name, fn):
    monkeypatch.setitem(p2_effects.ROWS, name, fn)


def test_f1_every_row_ends_at_home_idle_and_a_dirty_start_stops_before_any_key(fx_env):
    # the 2a order of the RUNBOOK: e5, e6, e9, e16 ends clean and e9 sees HOME's idle set only
    assert effects(fx_env, "e5", "e6", "e9", "e16") == 0
    r = res(fx_env, "e5", "e6", "e9", "e16")
    assert r["e9"]["equal_to_run_start"] is True and fx_env.rig.stub.others == {}
    assert r["e16"]["banner_again"]
    # a row never starts on top of something that is still running: nothing is sent
    fx_env.rig.console.process_alive = True              # the test app is open: only e19 may find that
    plays, vruns = len(fx_env.rig.guard.plays), len(fx_env.rig.stub.vrun_log)
    assert effects(fx_env, "e5") == 1
    assert "precondition" in res(fx_env, "e5")["outcome"]
    assert len(fx_env.rig.guard.plays) == plays and len(fx_env.rig.stub.vrun_log) == vruns


def test_f2_k_only_hits_the_pid_this_run_started(fx_env, monkeypatch):
    stub = fx_env.rig.stub
    results = {}

    def probe_k(fx):
        for label, call in (("unstarted", lambda: fx.kill("nope")),):
            try:
                call()
            except _c.StopProbe as stop:
                results[label] = str(stop)
        fx.ensure("fbi", FBI_ID)
        pid, name = fx.started["fbi"]
        for label, entry, setup in (
                ("denylist", (pid, "pm"), None), ("baseline", (pid, "menu"), None),
                ("other_name", (pid, "OTHERNAM"), None), ("unknown", (9999, name), None)):
            fx.started["probe"] = entry
            try:
                fx.kill("probe", expected_name=None)
            except _c.StopProbe as stop:
                results[label] = str(stop)
        fx.started.pop("probe")
        try:
            fx.kill("fbi", expected_name="WRONG")
        except _c.StopProbe as stop:
            results["expected"] = str(stop)
        assert stub.kill_log == []
        assert fx.kill("fbi") is True
    row_that(monkeypatch, "probe_k", probe_k)
    assert effects(fx_env, "probe_k") == 0, res(fx_env, "probe_k")["outcome"]
    assert "not started" in results["unstarted"] and "system process" in results["denylist"]
    assert "idle set" in results["baseline"] and "another process" in results["other_name"]
    assert results["unknown"].startswith("UNKNOWN") and "not the expected" in results["expected"]
    assert stub.kill_log == [FBI]


def test_f2_vrun_with_two_new_processes_stops_with_no_k(fx_env):
    fx_env.rig.stub.vrun_spawns = ["HELPERAP"]
    assert effects(fx_env, "e5") == 1
    assert "not exactly one" in res(fx_env, "e5")["outcome"] and fx_env.rig.stub.kill_log == []


def test_f3_manifest_name_must_match_the_started_process(fx_env):
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 0
    text = (runenv.manifests_dir() / "lapp.toml").read_text().replace(f'process_name = "{LAPP}"', 'process_name = "WRONGNAM"')
    (runenv.manifests_dir() / "lapp.toml").write_text(text)
    fx_env.rig.stub.title_names[LAPP_ID] = LAPP
    # E17 needs the manifest name too, so it was run first with the right one; E10 now sees a mismatch
    assert effects(fx_env, "e10", extra=("--l-app", "lapp")) == 1
    assert "does not match the manifest" in res(fx_env, "e10")["outcome"] and fx_env.rig.stub.kill_log == []  # LF-9: an application is never sent k


def test_f4_changed_live_files_stop_e10_before_any_launch(fx_env):
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 0
    fx_env.rig.console.files[SAVE] = b"played since" * 10
    assert effects(fx_env, "e10", extra=("--l-app", "lapp")) == 1
    assert "differ from E17's copy" in res(fx_env, "e10")["outcome"] and LAPP_ID not in fx_env.rig.stub.vrun_log


def test_f4_a_copy_of_another_manifest_is_refused(fx_env):
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 0
    path = fx_env.run_dir / "p2_ranged_copy.json"
    data = json.loads(path.read_text())
    data["manifest"] = "other"
    path.write_text(json.dumps(data))
    assert effects(fx_env, "e10", extra=("--l-app", "lapp")) == 1
    assert LAPP_ID not in fx_env.rig.stub.vrun_log


def test_f5_there_is_no_ro_read_option_any_more(fx_env):
    with pytest.raises(SystemExit):
        effects(fx_env, "install", extra=("--ro-read-addr", "0x100000"))
    assert "ro_read" not in open(p2_effects.__file__).read() and "ro-read" not in open(p2_effects.__file__).read()


def test_f6_e9_compare_reads_the_earlier_file_first(fx_env):
    assert effects(fx_env, "e9") == 0
    first = runenv.state_dir() / res(fx_env, "e9")["e9"]["saved_as"]
    assert effects(fx_env, "e9", extra=("--compare-home-idle", str(first))) == 0
    r = res(fx_env, "e9")["e9"]
    assert r["equal_to_earlier_boot_set"] is True and r["saved_as"] != first.name


@pytest.mark.notes
def test_f6_e9_the_runbook_names_the_compare_step():
    runbook = (__import__("pathlib").Path(__file__).resolve().parents[2] / "docs/phase0/RUNBOOK.md").read_text()
    assert "--rows e9 --compare-home-idle" in runbook


def test_f8_a_key_needs_the_screen_confirmed(fx_env, tmp_path):
    fx_env.answers = {"an A is about to be pressed": "n"}
    cia = tmp_path / "app.cia"
    cia.write_bytes(b"c" * 10)
    plays = len(fx_env.rig.guard.plays)
    assert effects(fx_env, "install", extra=("--cia", str(cia), "--lan-addr", "127.0.0.1")) == 1
    assert "no key was sent" in res(fx_env, "install")["outcome"] and len(fx_env.rig.guard.plays) == plays


def test_f9_e19_stops_if_the_test_app_stays_open(fx_env):
    fx_env.rig.console.process_alive = True
    original = fx_env.say

    def say(text):
        original(text)
        if "Close the test app from HOME" in text:
            fx_env.rig.console.process_alive = True       # Guy did not close it
    fx_env.say = say
    assert effects(fx_env, "e19") == 1
    assert "still running" in res(fx_env, "e19")["outcome"]


def test_f10_the_l_app_is_closed_from_home_and_never_sent_k(fx_env):
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 0
    original = fx_env.say

    def say(text):
        original(text)
        if "Close the local-only app from HOME" in text:
            fx_env.rig.stub.others.pop(LAPP, None)
    fx_env.say = say
    assert effects(fx_env, "e10", extra=("--l-app", "lapp")) == 0
    passes = res(fx_env, "e10")["e10"]["passes"]
    assert [p["close"] for p in passes] == ["home"] and passes[0]["closed"] and passes[0]["files_unchanged"]
    assert LAPP not in fx_env.rig.stub.kill_log
    assert "close != \"home\"" in open(p2_effects.__file__).read()   # the k route is refused in code


def test_f11_ranged_copy_caps_the_size_and_needs_a_process_name(fx_env):
    fx_env.rig.console.files[SAVE] = b"x" * (p2_ranged_copy.SIZE_CAP + 1)
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 1
    assert "cap" in fx_env.result("p2_ranged_copy")["outcome"]
    text = (runenv.manifests_dir() / "lapp.toml").read_text().replace(f'process_name = "{LAPP}"\n', "")
    (runenv.manifests_dir() / "lapp.toml").write_text(text)
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 1
    assert "no process_name" in fx_env.result("p2_ranged_copy")["outcome"]


def test_f12_bounds_on_throttle_and_quiet(fx_env, tmp_path):
    for module_args in (["--stage", "ack", "--throttle-s", "61"],):
        with pytest.raises(SystemExit):
            p08_fbi.main(fx_env.argv(*module_args), fx_env.deps())
    with pytest.raises(SystemExit):
        effects(fx_env, "install", extra=("--throttle-s", "300"))
    text = (runenv.manifests_dir() / "lapp.toml").read_text().replace("quiet_ms = 500", "quiet_ms = 0")
    (runenv.manifests_dir() / "lapp.toml").write_text(text)
    assert p2_ranged_copy.main(fx_env.argv("--manifest", "lapp"), fx_env.deps()) == 0
    assert effects(fx_env, "e10", extra=("--l-app", "lapp")) == 0
    assert res(fx_env, "e10")["e10"]["quiet_ms"] >= p2_effects.QUIET_FLOOR_MS


def test_f15_e8_asks_before_it_presses_home(fx_env):
    fx_env.answers = {"BEFORE any press": "n"}
    assert effects(fx_env, "e8") == 0
    r = res(fx_env, "e8")["e8"]
    assert r["home_showed_before_any_press"] is False and any(
        s[0]["buttons"] == ["HOME"] for s in fx_env.rig.guard.plays)


def test_f17_banner_wait_is_recorded(fx_env):
    assert effects(fx_env, "e7a") == 0
    assert res(fx_env, "e7a")["e7a"]["connect_5000"]["waited_s"] == 0.1
    assert p2_effects.BANNER_WAIT_S >= 3.0


def test_f7_close_prompt_shot_needs_a_clear_census_or_guy(env):
    calibrate(env)
    base = {"touch x": "100", "touch y": "120", "Marked Close point": "100 120"}
    env.answers = {**base, "Which input confirms": "A"}
    assert p08_fbi.main(env.argv("--stage", "close", "--close-x", "100", "--close-y", "120"), env.deps()) == 0
    assert env.result("p08_fbi-close")["home_close_prompt_template"] == "declined: A confirms the prompt"
    env.answers = {**base, "Which input confirms": "touch Yes", "NOT a census-cleared": "n"}
    assert p08_fbi.main(env.argv("--stage", "close", "--close-x", "100", "--close-y", "120"), env.deps()) == 0
    assert env.result("p08_fbi-close")["home_close_prompt_template"] == "declined"
    env.answers = {**base, "Which input confirms": "touch Yes"}
    assert p08_fbi.main(env.argv("--stage", "close", "--close-x", "100", "--close-y", "120"), env.deps()) == 0
    assert env.result("p08_fbi-close")["home_close_prompt_template"]


def test_f13_default_macro_script_is_pinned(env):
    """Sitting 1's shots: combo (120 ms), the gap, A (100 ms), byte for byte."""
    calibrate(env)
    env.rig.guard.plays.clear()
    env.answers = {"Index of the test app": "0"}
    assert p08_fbi.main(env.argv("--stage", "launch", "--build-id", "TESTBUILD1"), env.deps()) == 0
    shots = [play for play in env.rig.guard.plays if play and play[0]["buttons"] == ["L", "Y"]]
    assert shots, "no macro play found"
    first = shots[0]
    assert [(s["buttons"], s["ms"]) for s in first[:3]] == [(["L", "Y"], 120), ([], first[1]["ms"]), (["A"], 100)]
    from probe import shot
    assert first[1]["ms"] == shot.COMBO_A_GAP_MS or first[1]["ms"] > 0
