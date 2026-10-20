"""Both Phase 0 hardware sittings rehearsed end to end against the fake console.

Each sitting runs every row's script(s) in the plan's order (docs/phase0/PLAN.md sections 4 and 5), with the
argv the operator types (docs/phase0/RUNBOOK.md): no --host and no --run-dir, so console.toml and the
run-folder default carry the state from row to row.  One shared fake rig, one run folder, scripted answers.
"""
from __future__ import annotations

import json
import struct
from pathlib import Path

import pytest
from probe_fakes import G_FRAME_ADDR, G_LAST_SHOT_ADDR, G_LOSS_ADDR, SHOT_DIR, FakeFbi, FakeFtp
from test_probe_scripts import Env

from probe import _b_api, runenv
from probe.scripts import (
    clock_refresh,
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
    p2_effects,
    p2_ranged_copy,
)

NEUTRAL = _b_api.ir.neutral_packet()
ELF = "testapp.elf"
BUILD_ID = "TESTBUILD1"
NM_OUTPUT = (f"{G_FRAME_ADDR:08x} B g_frame\n{G_LAST_SHOT_ADDR:08x} B g_shot\n{G_LOSS_ADDR:08x} B g_loss\n")
FOREIGN = SHOT_DIR + "/" + "-".join(["2020", "01", "01"]) + "_not-ours.bmp"      # a screenshot that is not ours (rule 7)
DAY_S = 86400.0


class Operator:
    """The sitting's fake operator: answers prompts, launches and closes the app, edits console.toml."""

    def __init__(self, rig, tmp_path):
        self.rig, self.env = rig, Env(rig, tmp_path)
        self.env.say = self.say                              # the app-holds-files model follows the prompts
        self.env.ask = self.ask
        self.env.answers = {"Did either B": "n", "Installing view = 1": ["1", "2"],
                        "Index of the test app": "0", "touch x": "100", "touch y": "120", "Marked Close point": "100 120"}
        self.context = ""
        self.screen_changes: set[str] = set()                # contexts where the operator sees the screen change
        self.stop_at: set[str] = set()                       # contexts where the operator types stop
        self.rows: list[tuple[str, int]] = []

    app_never_starts = False

    def ask(self, prompt: str) -> str:
        if "'launch-prompt'" in prompt and self.app_never_starts:
            return "y"                                       # skips Env's "the app appends a boot block" hook
        if "Did the screen change" in prompt:
            return "y" if self.context in self.screen_changes else "n"
        if self.context in self.stop_at and "Enter when done" in prompt and self.context_prompt_pending:
            self.context_prompt_pending = False
            return "stop"
        return Env.ask(self.env, prompt)

    context_prompt_pending = False

    def say(self, text: str) -> None:
        Env.say(self.env, text)
        if "Context " in text and ": go to " in text:
            self.context = text.split("Context ")[1].split(":")[0]
            self.context_prompt_pending = True
        if "Relaunch the test app" in text or "Launch the test app" in text:
            self.rig.console.app_holds_files = True

    def launch_app(self) -> None:
        self.rig.console.app_holds_files = True
        self.rig.console.process_alive = True

    def deps(self):
        deps = self.env.deps()
        deps.run_command = self.run_command
        return deps

    @staticmethod
    def run_command(cmd):
        return NM_OUTPUT if cmd[0].endswith("nm") else "Camera:\n  Fake Cam"

    def run_dir(self) -> Path:
        return runenv.run_dir(None)

    def plays(self) -> int:
        return len(self.rig.guard.plays)

    def row(self, label: str, module, *argv: str, expect: int = 0) -> dict:
        """One row exactly as typed; afterwards the neutral rule and the result file are checked."""
        env, console = self.env, self.rig.console
        udp_before, aborts_before = len(env.udp), self.rig.guard.aborts
        code = module.main(list(argv), self.deps())
        assert code == expect, f"{label}: exit {code}, expected {expect}: {self.result(module, argv)}"
        if console.intervals:
            # the guard appends its own neutral tail to every script; the macro's closing B2 is the one
            # script that may end on a held button, and only on B
            assert console.intervals[-1].buttons <= {"B"}, f"{label}: the last played step holds {console.intervals[-1].buttons}"
        if len(env.udp) > udp_before:
            assert env.udp[-1][0] == NEUTRAL, f"{label}: the last raw packet is not neutral"
        if code:
            assert self.rig.guard.aborts > aborts_before, f"{label}: a stop did not abort the guard"
            assert env.udp[-1][0] == NEUTRAL
        self.rows.append((label, code))
        return self.result(module, argv)

    def result(self, module, argv) -> dict:
        names = sorted(self.run_dir().glob(f"{module.__name__.rsplit('.', 1)[-1]}*.json"),
                       key=lambda p: p.stat().st_mtime_ns)
        return json.loads(names[-1].read_text())

    def edit_console_toml(self, **fields) -> None:
        text = (runenv.config_dir() / "console.toml").read_text().splitlines()
        text = [ln for ln in text if ln.split("=")[0].strip() not in fields]
        text += [f'{key} = "{value}"' for key, value in fields.items()]
        (runenv.config_dir() / "console.toml").write_text("\n".join(text) + "\n")

    def assert_rule7(self, own_extra=("sdmc:/3ds-mcp/probe.bin",)) -> None:
        console = self.rig.console
        assert FOREIGN not in console.unlinked
        assert set(console.unlinked) <= set(console.shot_files) | set(own_extra), console.unlinked
        assert self.rig.stub.violations == []


@pytest.fixture
def op(rig, tmp_path):
    runenv.config_dir().mkdir(parents=True, exist_ok=True)
    (runenv.config_dir() / "console.toml").write_text('host = "127.0.0.1"\ncombo = "L+DOWN+SELECT"\n')
    rig.console.combo = frozenset(runenv.DEFAULT_COMBO)           # a console that still has Rosalina's default
    rig.console.files[FOREIGN] = b"not ours"
    operator = Operator(rig, tmp_path)
    operator.env.fbi = FakeFbi(fetch=True, ack=True)
    operator.env.ftp = FakeFtp(rig.console)
    yield operator
    operator.env.fbi.close()
    operator.env.ftp.close()


def sitting_one(op: Operator, tmp_path, *, remap: bool = True, expect_all_cleared: bool = True,
                census_code: int = 0) -> None:
    console, env = op.rig.console, op.env
    elf = ["--elf", ELF, "--build-id", BUILD_ID]
    op.launch_app()
    op.row("1 P0.1 basics", p01_basics)
    op.launch_app()
    op.row("2 P0.3 gdb+clock", p03_gdb_clock, *elf)
    assert "taken_utc" in json.loads((op.run_dir() / "clock.json").read_text())
    op.row("3 P0.5 vfile", p05_vfile)
    op.launch_app()
    op.row("4a P0.1 sweep", p01_count, "--phase", "sweep")
    op.launch_app()
    op.row("4b P0.1 final", p01_count, "--phase", "final")
    op.launch_app()
    op.row("5 P0.1b drill", p01b_drill)
    op.launch_app()
    op.row("6 P0.2a default combo", p02a_default_combo)
    assert (op.run_dir() / "calibration.json").is_file()
    if remap:
        console.combo = frozenset({"L", "Y"})                      # row 7: the operator remaps by hand
        op.edit_console_toml(combo="L+Y")
    op.launch_app()
    cia = tmp_path / "0MCPTEST.cia"
    cia.write_bytes(b"c" * 5000)
    contexts = [] if remap else ["--contexts", "test_app"]      # a declined remap: the test app only
    if remap:
        op.rig.clock.advance(50 * 60.0)                          # rows 3-7 and the hand work took most of an hour
        plays = op.plays()
        op.row("8 census on a stale clock", p02b_census, *contexts, expect=1)
        assert op.plays() == plays and "clock_refresh" in op.result(p02b_census, ())["outcome"]
        op.row("8-pre clock refresh", clock_refresh)
    census = op.row("8 P0.2b census", p02b_census, *contexts, "--cia", str(cia), "--lan-addr", "127.0.0.1",
                    "--fbi-port", str(env.fbi.port), expect=census_code)
    if expect_all_cleared and remap and not census_code:
        assert census["allowed_contexts"] == list(p02b_census.CONTEXTS)
    op.row("9 P0.7 ftpd", p07_ftpd_clock, "--ftp-port", str(env.ftp.port))
    op.row("10 P0.6 camera", p06_camera, "--real")
    op.rig.console.app_holds_files = False
    op.row("11 P0.1c wireless", p01c_wireless_toggle)
    op.assert_rule7()


def test_sitting_one_end_to_end(op, tmp_path):
    sitting_one(op, tmp_path)
    run = op.run_dir()
    for name in ("clock.json", "calibration.json", "p02b_census.json", "p07_ftpd_clock.json",
                 "p01_count-final.json", "p01c_wireless_toggle.json"):
        assert (run / name).is_file(), name
    assert (run / "shots" / "shots.json").is_file()
    assert len(op.rows) == 13


def sitting_two(op: Operator, tmp_path, *, fbi_cleared: bool = True) -> Path:
    """Sitting 2 a day later: the run folder of sitting 1 is passed explicitly, symbols come from row 2's result."""
    console = op.rig.console
    run = op.run_dir()
    op.rig.clock.advance(DAY_S + 3600.0)
    run_dir = ["--run-dir", str(run)]
    cia = tmp_path / "0MCPTEST.cia"
    op.launch_app()
    op.row("0 clock refresh", clock_refresh, *run_dir)
    assert json.loads((run / "clock.json").read_text())["taken_utc"] > op.rig.clock.wall() - 3600.0
    if fbi_cleared:
        op.row("E18 census extras", p02b_census, "--contexts", ",".join(p02b_census.EXTRA_CONTEXTS))
        assert set(p02b_census.EXTRA_CONTEXTS) <= set(json.loads((run / "p02b_census.json").read_text())["allowed_contexts"])
        op.row("1 P0.8 install", p08_fbi, "--stage", "install", "--cia", str(cia), "--lan-addr", "127.0.0.1",
               "--fbi-port", str(op.env.fbi.port), *run_dir)
        op.row("2 P0.8 launch", p08_fbi, "--stage", "launch", "--build-id", BUILD_ID, *run_dir)
        op.row("3 P0.8 close", p08_fbi, "--stage", "close", "--close-x", "100", "--close-y", "120", *run_dir)
    op.launch_app()
    op.row("4a P0.9 soak", p09_soak, "--minutes", "30", *run_dir)
    op.row("4b P0.1 post-soak", p01_count, "--phase", "post-soak", *run_dir)
    console.process_alive = False                                       # row 3's path closed the app
    last_prompt = [t for t in op.env.said if t.lstrip().startswith(">>>")][-1]
    assert "elaunch" not in last_prompt, f"P0.4 needs the app closed: post-soak must not ask for a relaunch: {last_prompt}"
    op.row("5 P0.4 vRun", p04_vrun, *run_dir)
    op.assert_rule7()
    return run


def test_sitting_two_follows_sitting_one(op, tmp_path):
    sitting_one(op, tmp_path)
    run = sitting_two(op, tmp_path)
    install = json.loads((run / "p08_fbi-install.json").read_text())
    assert install["round2"]["whole_file_served"] and len(op.env.fbi.received) == 3     # census once, install twice
    assert json.loads((run / "p08_fbi-launch.json").read_text())["build_id_after_launch"] is True
    sweep = json.loads((run / "p01_count-sweep.json").read_text())
    post = json.loads((run / "p01_count-post-soak.json").read_text())
    assert post["pairs"] == [[int(x) for x in sweep["best_pair"].split("/")]]       # the best pair, not the first
    assert post["report"]["presses"] == 200
    assert json.loads((run / "p02b_census.json").read_text())["allowed_contexts"]    # the refresh never touched it
    soak = json.loads((run / "p09_soak.json").read_text())["soak"]
    assert soak["drops"] == [] and soak["shots"] >= 5


def refused_row(op: Operator, label: str, stage: str, run: Path, *words: str) -> None:
    """A P0.8 stage that must refuse: exit 1, the census named, not one key sent."""
    plays = op.plays()
    result = op.row(label, p08_fbi, "--stage", stage, "--run-dir", str(run), expect=1)
    assert op.plays() == plays, f"{label}: a key was sent before the refusal"
    assert all(word in result["outcome"] for word in words), result["outcome"]


def test_a_failing_fbi_context_makes_p08_fall_back(op, tmp_path):
    op.screen_changes = {"fbi_install_prompt"}
    sitting_one(op, tmp_path, expect_all_cleared=False)
    census = json.loads((op.run_dir() / "p02b_census.json").read_text())
    assert "fbi_install_prompt" not in census["allowed_contexts"] and "fbi_main" in census["allowed_contexts"]
    run = op.run_dir()
    op.rig.clock.advance(DAY_S)
    op.launch_app()
    op.row("S2-0 clock refresh", clock_refresh, "--run-dir", str(run))
    refused_row(op, "S2-1 install", "install", run, "census did not clear", "fbi_install_prompt")
    refused_row(op, "S2-2 launch", "launch", run, "census did not clear")
    op.row("S2-3 close (HOME only)", p08_fbi, "--stage", "close", "--close-x", "100", "--close-y", "120", "--run-dir", str(run))
    op.launch_app()
    op.row("S2-4 soak", p09_soak, "--minutes", "30", "--run-dir", str(run))


def test_a_stopped_census_keeps_its_data_and_a_rerun_completes_it(op, tmp_path):
    op.stop_at = {"fbi_titles"}
    sitting_one(op, tmp_path, census_code=1)
    run = op.run_dir()
    partial = json.loads((run / "p02b_census.json").read_text())
    assert partial["outcome"].startswith("stopped")
    assert set(partial["census"]) >= {"test_app", "home", "fbi_main", "fbi_receive_url"}
    assert "fbi_titles" not in partial["allowed_contexts"]
    op.rig.clock.advance(DAY_S)
    op.launch_app()
    op.row("S2-0 clock refresh", clock_refresh, "--run-dir", str(run))
    refused_row(op, "S2-1 install", "install", run, "census did not clear", "fbi_titles")
    # the operator re-runs only the missing contexts (FBI is in front, the test app is not running)
    op.stop_at = set()
    op.rig.console.app_holds_files = False
    op.rig.console.process_alive = False
    op.row("S2-0b census rest", p02b_census, "--contexts", "fbi_titles,fbi_launch_prompt", "--run-dir", str(run))
    merged = json.loads((run / "p02b_census.json").read_text())
    assert merged["allowed_contexts"] == [n for n in p02b_census.CONTEXTS], merged["allowed_contexts"]
    op.launch_app()
    op.row("S2-0c clock refresh", clock_refresh, "--run-dir", str(run))
    op.row("E18 census extras", p02b_census, "--contexts", ",".join(p02b_census.EXTRA_CONTEXTS), "--run-dir", str(run))
    op.row("S2-2 launch", p08_fbi, "--stage", "launch", "--build-id", BUILD_ID, "--run-dir", str(run))


def test_a_declined_remap_limits_the_census_to_the_test_app(op, tmp_path):
    sitting_one(op, tmp_path, remap=False)
    run = op.run_dir()
    assert json.loads((run / "p02b_census.json").read_text())["allowed_contexts"] == ["test_app"]
    # the full census with the default combo would shoot outside the test app: refused before any input
    op.launch_app()
    plays = op.plays()
    op.row("8' full census", p02b_census, "--run-dir", str(run), expect=1)
    assert op.plays() == plays
    assert "unsafe outside the test app" in op.result(p02b_census, ())["outcome"]
    op.rig.clock.advance(DAY_S)
    op.launch_app()
    op.row("S2-0 clock refresh", clock_refresh, "--run-dir", str(run))          # inert in the test app: fine


def test_symbols_and_build_id_come_from_row_two_or_the_script_stops(op):
    boot = "sdmc:/3ds-mcp/testapp/boot.txt"
    op.launch_app()
    op.row("6 without row 2", p09_soak, "--minutes", "1", expect=1)
    assert "missing symbol" in op.result(p09_soak, ())["outcome"]
    op.row("2 P0.3", p03_gdb_clock, "--elf", ELF, "--build-id", "WRONGID", expect=1)      # boot.txt disagrees
    op.row("2 P0.3", p03_gdb_clock, "--elf", ELF, "--build-id", BUILD_ID)
    result = op.row("6 after row 2", p09_soak, "--minutes", "1")
    assert result["symbols_from"] == "p03_gdb_clock" and result["build_id_match"] is True
    # the app is rebuilt and reinstalled: a new block is appended to boot.txt
    op.rig.console.files[boot] += b"build-id: NEWBUILD2\n"
    op.row("6 old symbols, new id", p09_soak, "--minutes", "1", "--build-id", "NEWBUILD2", expect=1)
    assert "rebuilt or reinstalled" in op.result(p09_soak, ())["outcome"]
    op.row("6 old id, new boot block", p09_soak, "--minutes", "1", expect=1)           # only the last block counts
    assert "does not match" in op.result(p09_soak, ())["outcome"]
    op.row("2 again with the new build", p03_gdb_clock, "--elf", ELF, "--build-id", "NEWBUILD2")
    assert op.row("6 after the new row 2", p09_soak, "--minutes", "1")["build_id_match"] is True
    op.row("2 again without an id", p03_gdb_clock, "--elf", ELF)               # old id must not survive
    op.row("6 no id saved", p09_soak, "--minutes", "1", expect=1)
    assert "no build id" in op.result(p09_soak, ())["outcome"]


def test_an_interrupted_rerun_does_not_keep_the_old_pass(op, tmp_path):
    sitting_one(op, tmp_path)
    run = op.run_dir()
    assert "fbi_main" in json.loads((run / "p02b_census.json").read_text())["allowed_contexts"]
    op.rig.console.app_holds_files = False
    op.rig.console.process_alive = False
    op.screen_changes = {"fbi_main"}
    orig = op.env.ask
    op.env.ask = lambda prompt: "stop" if "Did either B" in prompt else orig(prompt)    # stop comes after a shot
    op.row("rerun", p02b_census, "--contexts", "fbi_main", "--run-dir", str(run), expect=1)
    res = json.loads((run / "p02b_census.json").read_text())
    assert "fbi_main" not in res["allowed_contexts"] and "fbi_main" not in res["census"]
    assert res["census"]["fbi_titles"]["combo"] == "L+Y" and res["census"]["fbi_titles"]["clock_taken_utc"]


def test_a_pass_taken_with_another_combo_is_dropped_on_merge(op, tmp_path):
    sitting_one(op, tmp_path)
    run = op.run_dir()
    op.edit_console_toml(combo="R+Y")
    op.rig.console.combo = frozenset({"R", "Y"})
    op.rig.console.app_holds_files = False
    op.rig.console.process_alive = False
    op.row("rerun", p02b_census, "--contexts", "fbi_main", "--run-dir", str(run))
    res = json.loads((run / "p02b_census.json").read_text())
    assert list(res["census"]) == ["fbi_main"] and res["allowed_contexts"] == ["fbi_main"]


def test_launch_is_verified_by_a_new_boot_block_not_by_an_old_one(op, tmp_path):
    """boot.txt is appended to on every start: the id of an earlier start must not pass the check."""
    sitting_one(op, tmp_path)
    run = op.run_dir()
    op.rig.clock.advance(DAY_S)
    op.launch_app()
    op.row("S2-0 clock refresh", clock_refresh, "--run-dir", str(run))
    op.rig.console.process_alive = False
    op.row("E18 census extras", p02b_census, "--contexts", ",".join(p02b_census.EXTRA_CONTEXTS), "--run-dir", str(run))
    op.app_never_starts = True                  # the launch prompt shows and A is pressed, but nothing starts
    boot = "sdmc:/3ds-mcp/testapp/boot.txt"
    before = op.rig.console.files[boot]
    result = op.row("S2-2 launch", p08_fbi, "--stage", "launch", "--build-id", BUILD_ID, "--run-dir", str(run))
    assert op.rig.console.files[boot] == before
    assert result["boot_txt_grew"] is False and result["build_id_after_launch"] is False


def test_sitting_two_errata_rows_end_to_end(op, tmp_path):
    """Sitting 2 as typed in the RUNBOOK (2a: no hands; 2b: attended), then the errata rows E17, E5-E19, E10 and the
    install group, on made-up title IDs and a made-up local-only app manifest."""
    fbi_id, ftpd_id, lapp_id = "00040000000AAA01", "00040000000AAA02", "00040000000BBB01"
    runenv.manifests_dir().mkdir(parents=True, exist_ok=True)
    (runenv.manifests_dir() / "lapp.toml").write_text(
        f'title_id = "{lapp_id}"\nprocess_name = "LAPPFAKE"\nsaves = ["sdmc:/fake/save.bin"]\n'
        'backup = ["sdmc:/fake/backup.bin"]\ntransient = []\nquiet_ms = 500\n')
    op.rig.console.files.update({"sdmc:/fake/save.bin": b"s" * 9000, "sdmc:/fake/backup.bin": b"b" * 700})
    op.rig.stub.title_names = {fbi_id: "FBIFAKE0", ftpd_id: "FTPFAKE0", p04_vrun.TEST_APP_TITLE_ID: "0MCPTEST",
                               lapp_id: "LAPPFAKE"}
    sitting_one(op, tmp_path)
    toml = runenv.config_dir() / "console.toml"
    toml.write_text(toml.read_text() + f'[tool_apps.fbi]\ntitle_id = "{fbi_id}"\n[tool_apps.ftpd]\ntitle_id = "{ftpd_id}"\n')
    run = sitting_two(op, tmp_path)
    op.rig.console.process_alive = False
    op.rig.stub.others.clear()
    original_say = op.say

    def say(text):
        original_say(text)
        if "Close the test app from HOME" in text:
            op.rig.console.process_alive = False
        if "close it from HOME yourself" in text:
            op.rig.stub.others.pop("FBIFAKE0", None)
        if "Open the Rosalina menu on its MAIN level" in text or "Open the Rosalina menu over it" in text:
            op.rig.console.state = "main"
            op.rig.console.pause("menu", op.rig.clock.mono())
    op.say = say
    op.env.say = say
    run_dir = ["--run-dir", str(run)]
    ports = ["--fbi-port", str(op.env.fbi.port), "--ftp-port", str(op.env.ftp.port), "--banner-wait", "0.1"]
    op.row("E17 ranged copy", p2_ranged_copy, "--manifest", "lapp", *run_dir)
    rows = "e5,e6,e7a,e7b,e8,e9,e14,e16,e11,e12,e19,e10"
    op.row("E5-E16 effects", p2_effects, "--rows", rows, "--l-app", "lapp",
           *ports, *run_dir)
    cia = tmp_path / "0MCPTEST.cia"
    cia.write_bytes(b"c" * 4000)
    op.rig.console.files["sdmc:/fake/last-request"] = b"x"
    op.row("E13/E7c/E15 install group", p2_effects, "--rows", "install", "--cia", str(cia), "--lan-addr", "127.0.0.1",
           "--throttle-s", "0.3", "--last-request-path", "sdmc:/fake/last-request", "--expect-build-id", BUILD_ID,
           *ports, *run_dir)
    group = json.loads((run / "p2_effects-install.json").read_text())
    assert group["e13_install"]["install_completed"] and group["e7c_test_app"]["build_id_is_the_installed_one"]
    op.row("E5-E16 effects again", p2_effects, "--rows", "e9", "--compare-home-idle",
           str(next(runenv.state_dir().glob("home_idle-*.json"))), *ports, *run_dir)
    effects = json.loads((run / "p2_effects-e9.json").read_text())
    assert effects["e9"]["equal_to_earlier_boot_set"] is True
    assert json.loads((run / "p2_ranged_copy.json").read_text())["all_pass"]
    op.assert_rule7()


def test_sitting_2a_runs_in_the_runbooks_exact_order(op, tmp_path):
    """2a: clock refresh, census extras, p2_effects e5,e6,e9,e16, soak, post-soak count; then 2b opens with the E9 compare."""
    fbi_id, ftpd_id = "00040000000AAA01", "00040000000AAA02"
    sitting_one(op, tmp_path)
    toml = runenv.config_dir() / "console.toml"
    toml.write_text(toml.read_text() + f'[tool_apps.fbi]\ntitle_id = "{fbi_id}"\n[tool_apps.ftpd]\ntitle_id = "{ftpd_id}"\n')
    op.rig.stub.title_names = {fbi_id: "FBIFAKE0", ftpd_id: "FTPFAKE0", p04_vrun.TEST_APP_TITLE_ID: "0MCPTEST"}
    run = op.run_dir()
    run_dir = ["--run-dir", str(run)]
    ports = ["--fbi-port", str(op.env.fbi.port), "--ftp-port", str(op.env.ftp.port), "--banner-wait", "0.1"]
    op.rig.clock.advance(DAY_S + 3600.0)
    op.launch_app()
    op.row("0 clock refresh", clock_refresh, *run_dir)
    op.rig.console.process_alive = False                       # Guy closes the test app when asked
    op.row("E18 census extras", p02b_census, "--contexts", ",".join(p02b_census.EXTRA_CONTEXTS), *run_dir)
    op.row("E5 E6 E9 E16", p2_effects, "--rows", "e5,e6,e9,e16", *ports, *run_dir)
    effects = json.loads((run / "p2_effects-e5_e6_e9_e16.json").read_text())
    assert effects["e9"]["equal_to_run_start"] is True and effects["e16"]["banner_again"]
    assert op.rig.stub.others == {} and not op.rig.console.process_alive      # ended at HOME's idle set
    op.launch_app()
    op.row("4a P0.9 soak", p09_soak, "--minutes", "30", *run_dir)
    op.row("4b P0.1 post-soak", p01_count, "--phase", "post-soak", *run_dir)
    # 2b, after its own reboot: the first effects command is the A21 compare
    saved = runenv.state_dir() / effects["e9"]["saved_as"]
    op.rig.console.process_alive = False
    op.row("2b E9 compare", p2_effects, "--rows", "e9", "--compare-home-idle", str(saved), *ports, *run_dir)
    compare = json.loads((run / "p2_effects-e9.json").read_text())
    assert compare["e9"]["equal_to_earlier_boot_set"] is True
    op.assert_rule7()
