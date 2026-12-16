"""EMU-STATES Part B1: the boot script's state flags (``--state``, ``--sd-seed``, ``--mkdir``, ``--save-state``,
``--shots-after-save``), the exit 4 ``state_refused`` path, the ``LAZ_STATE_ANY_APP`` removal, the core-version refusal and
``BatchHarness.spec`` with a state. A fake ``libazahar`` stands in for the emulator: no emulator, no PC, no console.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.recipes.backend_emu_batch import BOOT_SCRIPT, BatchHarness, Timeline
from threeds_mcp.recipes.emu_states import PickedState

RUN_KW: list = []  # the flags each fake ``run`` got (kept out of ``calls``: other tests compare that list whole)
CORE_LINE = "W state core version 1.0.0, running core 2.0.0 (the core decides)\n"


class LibAzaharError(Exception):
    pass


class StateError(LibAzaharError):
    pass


class HostError(LibAzaharError):
    pass


def make_lib(calls: list, *, boot_error: Exception | None = None, save_error: Exception | None = None, log: str = "",
             stopped_by: str = "frames", fault=None, message: str = ""):
    """A fake libazahar module. ``calls`` collects ("ctor", kwargs, env), ("run", frames), ("save", path), ("shot", prefix), ("close",)."""

    class Meta(type):
        def __getitem__(cls, name):
            return 1

    class Buttons(int, metaclass=Meta):
        pass

    class Emulator:
        def __init__(self, app, workdir, **kw):
            import os
            calls.append(("ctor", kw, os.environ.get("LAZ_STATE_ANY_APP")))
            self.workdir = Path(workdir)
            if boot_error is not None:
                raise boot_error
            self.workdir.mkdir(parents=True, exist_ok=True)
            if log:
                (self.workdir / "host.log").write_text(log)

        def run(self, frames, **kw):
            calls.append(("run", frames))
            RUN_KW.append({k: v for k, v in kw.items() if k in ("stop_on_fault", "exact_inputs")})
            return SimpleNamespace(stopped_by=stopped_by, frames=frames, frame_total=frames + 100, vblanks=frames, wall_s=0.5, shots={},
                                   fault=fault, message=message)

        def save_state(self, path):
            calls.append(("save", str(path)))
            if save_error is not None:
                raise save_error
            path = Path(path)
            path.parent.mkdir(parents=True, exist_ok=True)  # as the real save does
            path.write_bytes(b"S")
            Path(str(path) + ".meta").write_text("abi=1\nk=7\ncore_version=9.9.9\n")
            (Path(str(path) + ".sd") / "3ds-mcp").mkdir(parents=True, exist_ok=True)
            (Path(str(path) + ".sd") / "3ds-mcp" / "f.bin").write_bytes(b"F")
            return SimpleNamespace(path=path, k=7, frame_total=207)

        def shot(self, prefix):
            calls.append(("shot", str(prefix)))
            Path(f"{prefix}_top.png").write_bytes(b"T")
            Path(f"{prefix}_bottom.png").write_bytes(b"B")
            return Path(f"{prefix}_top.png"), Path(f"{prefix}_bottom.png")

        def close(self):
            calls.append(("close",))

    mod = types.ModuleType("libazahar")
    mod.Emulator, mod.Buttons, mod.Touch = Emulator, Buttons, lambda x, y: ("touch", x, y)
    mod.Touch.up = "up"
    err = types.ModuleType("libazahar.errors")
    err.LibAzaharError, err.StateError, err.HostError = LibAzaharError, StateError, HostError
    mod.errors = err
    return mod, err


def load_boot():
    spec = importlib.util.spec_from_file_location("emu_batch_boot_b1", BOOT_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def rig(tmp_path, monkeypatch):
    monkeypatch.delenv("LAZ_ROOT", raising=False)
    monkeypatch.delenv("LAZ_STATE_ANY_APP", raising=False)
    timeline = tmp_path / "t.json"
    timeline.write_text(json.dumps({"v": 1, "frames": 5, "inputs": [], "shots": []}))
    calls: list = []

    def run(argv, capsys, **lib_kw):
        mod, err = make_lib(calls, **lib_kw)
        monkeypatch.setitem(sys.modules, "libazahar", mod)
        monkeypatch.setitem(sys.modules, "libazahar.errors", err)
        base = ["--app", "a.3dsx", "--workdir", str(tmp_path / "wd"), "--options", str(timeline)]
        code = load_boot().main(base + argv)
        lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("{")]
        return code, (json.loads(lines[-1]) if lines else {})

    return SimpleNamespace(run=run, calls=calls, tmp=tmp_path, setenv=monkeypatch.setenv)


def ctor(calls):
    return next(c for c in calls if c[0] == "ctor")


# ---- --state, --sd-seed, --mkdir ---------------------------------------------------------------------------
def test_state_and_seed_reach_the_constructor(rig, capsys):
    code, out = rig.run(["--state", str(rig.tmp / "st" / "state"), "--sd-seed", str(rig.tmp / "seed")], capsys)
    kw = ctor(rig.calls)[1]
    assert code == 0 and out["error"] is None
    assert str(kw["state"]) == str(rig.tmp / "st" / "state") and str(kw["sd_seed"]) == str(rig.tmp / "seed")


def test_without_the_flags_the_constructor_gets_neither(rig, capsys):
    code, _ = rig.run([], capsys)
    kw = ctor(rig.calls)[1]
    assert code == 0 and kw.get("state") is None and kw.get("sd_seed") is None


def test_mkdir_makes_its_folders_under_the_state_sd_and_the_sd_itself_always(rig, capsys):
    state = rig.tmp / "st" / "state"
    state.parent.mkdir()
    code, _ = rig.run(["--state", str(state), "--mkdir", "3ds-mcp/testapp", "--mkdir", "x"], capsys)
    sd = Path(str(state) + ".sd")
    assert code == 0 and (sd / "3ds-mcp" / "testapp").is_dir() and (sd / "x").is_dir()
    other = rig.tmp / "o" / "state"
    other.parent.mkdir()
    rig.run(["--state", str(other)], capsys)
    assert Path(str(other) + ".sd").is_dir()  # an empty snapshot still has its folder (F4)


@pytest.mark.parametrize("bad", ["../x", "/abs", "a/../b", "", "C:x", "a:b", "-x", "--state"])
def test_a_bad_mkdir_is_a_bad_argument(rig, capsys, bad):
    code, _ = rig.run(["--state", str(rig.tmp / "state"), "--mkdir", bad], capsys)
    assert code == 2 and not rig.calls


def test_mkdir_and_shots_after_save_need_their_partners(rig, capsys):
    assert rig.run(["--mkdir", "x"], capsys)[0] == 2
    assert rig.run(["--shots-after-save"], capsys)[0] == 2
    assert not rig.calls


# ---- S3: the env removal ------------------------------------------------------------------------------------
def test_the_any_app_env_is_removed_before_the_constructor_and_reported(rig, capsys):
    rig.setenv("LAZ_STATE_ANY_APP", "1")
    code, out = rig.run(["--state", str(rig.tmp / "state")], capsys)
    assert code == 0 and ctor(rig.calls)[2] is None and out["any_app_env_removed"] is True


def test_no_env_to_remove_reports_false(rig, capsys):
    _, out = rig.run(["--state", str(rig.tmp / "state")], capsys)
    assert out["any_app_env_removed"] is False


# ---- S1: exit 4 -------------------------------------------------------------------------------------------
def test_a_state_error_from_the_boot_is_exit_4_state_refused(rig, capsys):
    code, out = rig.run(["--state", str(rig.tmp / "state")], capsys, boot_error=StateError("state is for another app"))
    assert code == 4 and "another app" in out["state_refused"]


def test_a_host_error_from_the_boot_stays_exit_3(rig, capsys):
    code, out = rig.run(["--state", str(rig.tmp / "state")], capsys, boot_error=HostError("worker died"))
    assert code == 3 and "state_refused" not in out and "worker died" in out["error"]


def test_a_state_error_from_the_save_is_exit_3_not_a_refusal(rig, capsys):
    code, out = rig.run(["--save-state", str(rig.tmp / "out" / "state")], capsys, save_error=StateError("drain timed out"))
    assert code == 3 and "state_refused" not in out and "drain" in out["error"]


# ---- S4: the core-version line --------------------------------------------------------------------------------
def test_a_core_version_line_in_the_host_log_refuses_the_state(rig, capsys):
    code, out = rig.run(["--state", str(rig.tmp / "state")], capsys, log=CORE_LINE)
    assert code == 4 and out["state_refused"] == "core version"
    assert ("close",) in rig.calls and not any(c[0] == "run" for c in rig.calls)


def test_the_core_version_line_is_only_read_for_a_state_boot(rig, capsys):
    code, _ = rig.run([], capsys, log=CORE_LINE)
    assert code == 0


# ---- --save-state and --shots-after-save ---------------------------------------------------------------------
def test_save_state_saves_after_the_last_frame_then_shoots(rig, capsys):
    target = rig.tmp / "out" / "state"
    code, out = rig.run(["--save-state", str(target), "--shots-after-save"], capsys)
    kinds = [c[0] for c in rig.calls]
    assert code == 0 and kinds == ["ctor", "run", "save", "run", "shot", "close"], kinds
    assert [c for c in rig.calls if c[0] == "run"] == [("run", 5), ("run", 1)]
    assert out["saved"] == {"k": 7, "frame_total": 207} and out["core_version"] == "9.9.9"
    assert {"state", "state.meta", "state.sd/3ds-mcp/f.bin", "top.png", "bottom.png"} <= set(out["files"])
    assert out["dirs"] == ["state.sd", "state.sd/3ds-mcp"]
    assert all((target.parent / name).is_file() for name in out["files"])
    assert not (target.parent / "shot_top.png").exists()


def test_save_state_without_shots_takes_none(rig, capsys):
    code, out = rig.run(["--save-state", str(rig.tmp / "out" / "state")], capsys)
    assert code == 0 and [c[0] for c in rig.calls] == ["ctor", "run", "save", "close"]
    assert "top.png" not in out["files"]


def test_a_run_that_stopped_short_saves_nothing(rig, capsys):
    code, out = rig.run(["--save-state", str(rig.tmp / "out" / "state")], capsys, stopped_by="guest_exited")
    assert code == 3 and "save" not in [c[0] for c in rig.calls] and "saved" not in out and "guest_exited" in out["error"]


# ---- BatchHarness.spec with a state ---------------------------------------------------------------------------
def test_the_spec_with_a_state(tmp_path):
    folder = tmp_path / "pick"
    (folder / "state.sd" / "d").mkdir(parents=True)
    for rel in ("state", "state.meta", "state.sd/d/f"):
        (folder / rel).write_bytes(b"x")
    (tmp_path / "a.3dsx").write_bytes(b"x")
    (tmp_path / "timeline.json").write_text("{}")
    picked = PickedState("testapp", "booted", "a" * 12, "b" * 12, "t", 450, False, ("d", "e/f"), ("state", "state.meta", "state.sd/d/f"), folder)
    cfg = BatchHarness(tmp_path / "a.3dsx", tmp_path, tmp_path / "lazpy-py", False, {"k.bin": b"1"}, {}, state=picked)
    spec = cfg.spec(Timeline(frames=9, inputs=[], shots=[], reads=[]), {"k.bin": tmp_path / "seed" / "k.bin"})
    argv = spec["argv"]
    assert argv[argv.index("--state") + 1] == "{I}/st/state" and argv[argv.index("--sd-seed") + 1] == "{I}/seed"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "--mkdir"] == ["d", "e/f"]
    assert {k for k in spec["cas"] if k.startswith("st/")} == {"st/state", "st/state.meta", "st/state.sd/d/f"}
    assert spec["cas"]["seed/k.bin"] == str(tmp_path / "seed" / "k.bin")
    assert not any(k.startswith("wd/") for k in spec["cas"]) and spec["env"] == {}


def test_the_spec_without_a_state_is_today_s(tmp_path):
    (tmp_path / "a.3dsx").write_bytes(b"x")
    cfg = BatchHarness(tmp_path / "a.3dsx", tmp_path, tmp_path / "lazpy-py", False, {"k.bin": b"1"}, {})
    spec = cfg.spec(Timeline(frames=9, inputs=[], shots=[], reads=[]), {"k.bin": tmp_path / "seed" / "k.bin"})
    assert "wd/sys/Azahar/sdmc/k.bin" in spec["cas"] and "--state" not in spec["argv"] and "--sd-seed" not in spec["argv"]


# ---- B2 X4: --stop-on-fault, --exact-inputs and the fault line ---------------------------------------------------
def run_kw(calls):
    return RUN_KW[-1]


def test_stop_on_fault_and_exact_inputs_flags(rig, capsys):
    code, _ = rig.run(["--stop-on-fault", "--exact-inputs"], capsys)
    kw = run_kw(rig.calls)
    assert code == 0 and kw.get("stop_on_fault") is True and kw.get("exact_inputs") is True
    code, _ = rig.run(["--stop-on-fault"], capsys)
    kw = RUN_KW[-1]
    assert code == 0 and kw.get("stop_on_fault") is True and "exact_inputs" not in kw


def test_without_the_flags_run_gets_neither_and_the_line_is_unchanged(rig, capsys):
    code, out = rig.run([], capsys)
    kw = run_kw(rig.calls)
    assert code == 0 and "stop_on_fault" not in kw and "exact_inputs" not in kw
    assert "fault" not in out and "message" not in out


def test_fault_line_in_result(rig, capsys):
    fault = SimpleNamespace(addr=0x10, pc=0x100123, kind="load", size=4, frame=77, count=1)
    code, out = rig.run(["--stop-on-fault"], capsys, stopped_by="fault", fault=fault)
    assert code == 0 and out["stopped_by"] == "fault"
    assert out["fault"] == {"pc": 0x100123, "address": 0x10, "frame": 77}


def test_guest_error_message_is_reported_only_with_the_flag(rig, capsys):
    _, out = rig.run(["--stop-on-fault"], capsys, stopped_by="guest_error", message="Data abort at somewhere")
    assert out["message"] == "Data abort at somewhere" and "fault" not in out
    _, plain = rig.run([], capsys, stopped_by="guest_error", message="Data abort at somewhere")
    assert "message" not in plain
