"""probe/scripts/sfit.py (S-FIT rows A-D and the judges, item mcp-337) against a stub link: no console, no sockets, a fake clock."""

from __future__ import annotations

import hashlib
import itertools
import json
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from probe.scripts import sfit
from threeds_mcp.link import client as link_client
from threeds_mcp.link import frames, timing
from threeds_mcp.screens.image import Pixels

SHA_A, SHA_B = "a" * 64, "b" * 64
BASE_TICKS = {"copy": 100_000, "convert": 200_000, "hash": 50_000, "encode_jpeg": 400_000, "encode_lossless": 800_000}
ROOT = Path(__file__).resolve().parents[2]


BOOTS = itertools.count(100)          # every World is a freshly booted console: its own boot count


H1B = ("MCP_SELFTEST", "MCP_SELFTEST_TIMING")       # a debug h1b image's switches: SELFTEST 6 answers; a release image lacks them (NS1)


def sets_dir(tmp_path: Path, *, build: int = 5000, switches: tuple[str, ...] = H1B, **labels: str) -> Path:
    folder = tmp_path / "sets"
    for label, sha in labels.items():
        (folder / label.replace("_", "-")).mkdir(parents=True, exist_ok=True)
        (folder / label.replace("_", "-") / "MANIFEST-x.json").write_text(
            json.dumps({"sha256": sha, "build_number": build, "debug_switches": list(switches)}))
    return folder


class World:
    """The console as the runner sees it: tick values per phase, the last SHOT's encode ticks, a ring, drops and a clock."""

    def __init__(self, scale: dict[str, float] | None = None) -> None:
        self.scale = scale or {}
        self.t = 0.0
        self.caps = link_client.CAP_APP_LAUNCH | link_client.CAP_RAW_SHOT
        self.restart_caps: list[int] = []
        self.ring: list[tuple[int, int, int, int, int, int, int]] = []
        self.last_encode = 0
        self.log: list[tuple] = []
        self.drop_reads: set[int] = set()
        self.status_reads = 0
        self.running_title: int | None = 0
        self.unread = False
        self.moving = False
        self.shot_count = 0
        self.gap_s = 0.02
        self.build = 5000
        self.boot_count = next(BOOTS)
        self.lossless_wrong = False
        self.timing_reads = 0
        self.mode_seq = lambda n: 0        # the record's mode byte (0 whole, 1 split, 2 strip, 255 no shot yet) at the n-th SELFTEST 6 read
        self.fail_timing_read: set[int] = set()    # numbers of the SELFTEST 6 reads that fail
        self.frames_read = 0
        self.stream_flags = lambda n: 0    # FRAME flags of the n-th stream frame: 0 real, STREAM_F_SAME, STREAM_F_STOPPED
        self.stop_record = (frames.ErrorCode.IO, 0)      # (code, detail) a STREAM_F_STOPPED record carries; None = an empty payload
        self.stopped_seen = False
        self.enc_core: int | None = 3      # STATUS byte 119 as decoded (None = no thread)
        self.stream_running: bool | None = False
        self.after_stop_error: Exception | None = None   # raised when a control connection is opened after a stopped record
        self.payload_tag = 0               # a byte folded into every payload hash: a "miscompile" that changes bytes but not pixels
        self.arena = 0x800000              # the core's burst cap (cmd.h BURST_MAX_BYTES): a bigger burst is TOO_BIG
        self.frame_len = {0: 288000, 1: 230400}
        self.burst_sizes: list[int] = []
        self.selftest = True               # does the image answer SELFTEST 6 (a debug h1b image) or say UNSUPPORTED (a release image)

    def ticks(self, phase: str, i: int) -> int:
        return int(BASE_TICKS[phase] * self.scale.get(phase, 1.0) * (1 + 0.001 * (i % 7)))

    def record(self) -> bytes:
        head = bytes([1, self.mode_seq(self.timing_reads), 0, 3]) + struct.pack("<I", 9) + struct.pack("<6I", 0, 1, 2, self.last_encode, 4, 5)
        head += struct.pack("<6I", 0, 0, 0, 0, 0, 0) + struct.pack("<ii", 0, 0) + struct.pack("<I", 0)
        ring = b"".join(struct.pack("<7I", *e) for e in self.ring)
        return head + struct.pack("<HH", len(self.ring), 0) + ring


class FakeLink:
    def __init__(self, world: World, role: int) -> None:
        self.w, self.role = world, role
        self.hello = frames.HelloR(3, world.build, 13, 4, b"", 1, world.caps, b"")

    def __enter__(self) -> FakeLink:
        return self

    def __exit__(self, *_a: object) -> None:
        return None

    def close(self) -> None:
        return None

    def selftest_small(self, selector: int, argument: int, *, read_data: bool = False, **_k: object) -> link_client.SelftestReply:
        if selector == frames.SELFTEST_TIMING and not read_data:       # the row-start probe of NS1: no ring read, no timing_reads count
            self.w.log.append(("probe", selector))
            if not self.w.selftest:
                raise link_client.ConsoleError(frames.ErrorCode.UNSUPPORTED, 0)
            return link_client.SelftestReply(b"", b"", False, 0.0)
        self.w.log.append(("selftest", selector, argument))
        if selector == frames.SELFTEST_BURST:
            self.w.burst_sizes.append(argument >> 8)
            if (argument >> 8) * self.w.frame_len[argument & 3] > self.w.arena:
                raise link_client.ConsoleError(frames.ErrorCode.TOO_BIG, 0)
            self.w.ring = [(i, 1000, self.w.ticks("copy", i), self.w.ticks("convert", i), 0, self.w.ticks("hash", i), 7)
                           for i in range(argument >> 8)]
            return link_client.SelftestReply(b"", b"", True, 0.0)
        self.w.timing_reads += 1
        if self.w.timing_reads in self.w.fail_timing_read:
            raise link_client.LinkLost("gone")
        return link_client.SelftestReply(b"", self.w.record(), True, 0.0)

    def shot(self, wanted: int, *, fmt: int = 0, **_k: object) -> link_client.ShotResult:
        self.w.log.append(("shot", wanted, fmt))
        self.w.shot_count += 1
        phase = {1: "encode_jpeg", 2: "encode_lossless"}.get(fmt)
        if phase:
            self.w.last_encode = self.w.ticks(phase, self.w.shot_count)
        name = "top" if wanted & 1 else "bottom"
        fill = (self.w.shot_count % 200) if self.w.moving else (99 if fmt == 2 and self.w.lossless_wrong else 7)
        length = self.w.frame_len[0 if wanted & 1 else 1] + fmt
        head = frames.ImageHeader(0 if wanted & 1 else 1, 1, 240, 400, 720, 0, length, 5)
        payload = hashlib.sha256(bytes([fill, fmt, wanted, self.w.payload_tag])).hexdigest()
        return link_client.ShotResult({name: Pixels(4, 2, bytes([fill]) * 24)}, {name: head}, True, False, length, payload_sha256=payload)

    def status_info(self) -> frames.Status:
        self.w.status_reads += 1
        if self.w.status_reads in self.w.drop_reads:
            raise link_client.LinkLost("gone")
        carried = frozenset({"running_title"})
        base = list(range(19))
        base[7] = self.w.boot_count
        return frames.Status(*base, running_title=self.w.running_title, stream=self.w.stream_running, enc_core=self.w.enc_core, carried=carried,
                             unread=carried if self.w.unread else frozenset())

    def stream_start(self, _request: bytes, _flags: int = 0) -> None:
        self.w.log.append(("stream_start",))

    def read_stream_frame(self, _silence_s: float) -> object:
        self.w.t += self.w.gap_s
        self.w.frames_read += 1
        flags = self.w.stream_flags(self.w.frames_read)
        payload = b""
        if flags & frames.STREAM_F_STOPPED:
            self.w.stopped_seen = True
            payload = struct.pack("<HI", *self.w.stop_record) if self.w.stop_record else b""
        return frames.Frame(frames.T_FRAME, self.w.frames_read, flags, payload)

    def stream_stop(self, _silence_s: float = 5.0) -> None:
        return None


def make_env(world: World, *, answers: list[str] | None = None, **settings: object) -> tuple[sfit.Env, list[str]]:
    said: list[str] = []

    def ask(text: str) -> str:
        if "Link restart" in said[-1] and world.restart_caps:
            world.caps = world.restart_caps.pop(0)
        return answers.pop(0) if answers else ""

    def sleep(seconds: float) -> None:
        world.t += seconds

    def connect(role: int) -> FakeLink:
        if world.stopped_seen and role == frames.ROLE_CONTROL and world.after_stop_error is not None:
            raise world.after_stop_error
        return FakeLink(world, role)

    return sfit.Env(connect, ask, said.append, lambda: world.t, sleep, dict(settings)), said


def run(tmp_path: Path, row: str, label: str, world: World, *more: str, sets: Path | None = None, **settings: object):
    env, said = make_env(world, **settings)
    folder = tmp_path / "run"
    switches = ("MCP_LAUNCH",) if label == "release-fit1" else H1B
    world.selftest = "MCP_SELFTEST_TIMING" in switches
    manifest = sets or sets_dir(tmp_path, switches=switches, **{label.replace("-", "_"): SHA_A})
    code = sfit.main([row, label, "--run-dir", str(folder), "--manifest-dir", str(manifest), *more], env)
    return code, folder, said


def stored(folder: Path, name: str) -> dict:
    return json.loads((folder / f"{name}.json").read_text())


# ---- the statistics ----------------------------------------------------------------------------------------------------
def test_percentile_interpolates_and_refuses_empty():
    assert sfit.percentile([1, 2, 3, 4, 5], 50) == 3
    assert sfit.percentile([10, 20], 50) == 15 and sfit.percentile([1, 2, 3, 4, 5, 6, 7, 8, 9, 10], 90) == pytest.approx(9.1)
    with pytest.raises(ValueError):
        sfit.percentile([], 50)


# ---- row A -------------------------------------------------------------------------------------------------------------
def test_row_a_takes_copy_convert_hash_from_bursts_and_encode_from_shots(tmp_path):
    world = World()
    code, folder, _ = run(tmp_path, "A", "h1b-prefit", world, shots=3)
    assert code == 0
    data = stored(folder, "sfit_a_h1b-prefit")
    assert data["outcome"] == "completed" and data["build"] == 5000 and data["image_sha256"] == SHA_A
    s = data["samples"]
    assert len(s["copy:top"]) >= 128 and len(s["hash:bottom"]) >= 128            # repeated until 128 samples per screen
    assert len(s["encode_jpeg:top"]) == 3 and len(s["encode_lossless:bottom"]) == 3   # N shots per format and screen
    assert min(s["encode_jpeg:top"]) >= 400_000 and min(s["encode_lossless:top"]) >= 800_000   # from the SELFTEST 6 record, not a burst
    bursts = [e for e in world.log if e[:2] == ("selftest", frames.SELFTEST_BURST)]
    assert {b[2] for b in bursts} == {frames.pack_burst_arg(0, False, 29), frames.pack_burst_arg(1, False, 36)}
    assert {e[2] for e in world.log if e[0] == "shot"} == {0, 1, 2}               # raw (to size the bursts), JPEG and lossless SHOTs
    reads_after_shot = [i for i, e in enumerate(world.log) if e[0] == "shot" and e[2] != 0]
    assert all(world.log[i + 1][:2] == ("selftest", frames.SELFTEST_TIMING) for i in reads_after_shot)   # one SELFTEST 6 per encoded SHOT


def test_row_a_sizes_each_burst_from_the_raw_frame_and_never_asks_for_more_than_the_arena(tmp_path):
    """B1: 64 full frames are 9.8 to 18.4 MB; the arena is 8 MB, so a burst of 64 answers TOO_BIG."""
    world = World()
    world.frame_len = {0: 72_000, 1: 57_600}                      # small frames: 64 fit
    run(tmp_path, "A", "h1b-prefit", world, shots=1)
    assert {b for b in world.burst_sizes} == {64}
    world2 = World()
    code, folder, _ = run(tmp_path / "b", "A", "h1b-prefit", world2, shots=1)
    assert code == 0 and max(world2.burst_sizes) == 36 and all(n * 288000 <= world2.arena for n in world2.burst_sizes[:5])
    assert stored(folder, "sfit_a_h1b-prefit")["bursts"][0]["frames"] == 29


def test_row_a_halves_once_when_the_console_still_refuses_and_stops_on_a_second_refusal(tmp_path):
    world = World()
    world.arena = 4_500_000                                      # smaller than the header's size says: the first burst is TOO_BIG
    code, folder, _ = run(tmp_path, "A", "h1b-prefit", world, shots=1)
    data = stored(folder, "sfit_a_h1b-prefit")
    assert code == 0 and "refused" in data["bursts"][0] and data["bursts"][1]["frames"] == 14
    world2 = World()
    world2.arena = 1_000_000                                     # half is still too big
    code, folder, _ = run(tmp_path / "b", "A", "h1b-prefit", world2, shots=1)
    assert code == 1 and "retry at half" in stored(folder, "sfit_a_h1b-prefit")["outcome"]


def test_row_a_drops_torn_burst_entries_and_counts_them(tmp_path):
    world = World()
    real = FakeLink.selftest_small

    def torn(self, selector, argument, **kw):
        reply = real(self, selector, argument, **kw)
        if selector == frames.SELFTEST_BURST:
            self.w.ring[0] = (self.w.ring[0][0] | timing.TORN, *self.w.ring[0][1:])
        return reply

    FakeLink.selftest_small = torn
    try:
        code, folder, _ = run(tmp_path, "A", "h1b-prefit", world, shots=1, burst_samples=1)
    finally:
        FakeLink.selftest_small = real
    data = stored(folder, "sfit_a_h1b-prefit")
    assert code == 0 and data["notes"]["torn_dropped"] == 2 and len(data["samples"]["copy:top"]) == 28


def test_row_a_with_no_encode_ticks_is_a_failure_not_a_pass(tmp_path):
    world = World(scale={"encode_jpeg": 0.0})
    code, folder, _ = run(tmp_path, "A", "h1b-prefit", world, shots=2, burst_samples=1)
    data = stored(folder, "sfit_a_h1b-prefit")
    assert code == 0 and data["pass"] is False and "INCOMPLETE" in data["pass_line"] and data["notes"]["shot_failures"] == 4


# ---- the judges: A -----------------------------------------------------------------------------------------------------
def a_files(tmp_path: Path, **fit_scale: float):
    """Base, FIT and base again, each stored as its own run file in one folder."""
    folder = tmp_path / "run"
    manifest = sets_dir(tmp_path, base=SHA_A, fit=SHA_B)
    for label, scale, extra in (("base", {}, ()), ("fit", fit_scale, ()), ("base", {}, ())):
        env, _ = make_env(World(scale=scale), shots=8, burst_samples=1)
        assert sfit.main(["A", label, "--run-dir", str(folder), "--manifest-dir", str(manifest), *extra], env) == 0
    return folder, ("sfit_a_base", "sfit_a_fit", "sfit_a_base_try1")


def judge(folder: Path, row: str, *stems: str) -> dict:
    said: list[str] = []
    assert sfit.main([row, *stems, "--run-dir", str(folder)], sfit.Env(lambda r: None, say=said.append)) == 0
    return stored(folder, sorted(p.stem for p in folder.glob(f"sfit_{row.lower().replace('-', '_')}_judge*.json"))[-1])


def test_a_judge_passes_when_fit_is_the_same(tmp_path):
    folder, stems = a_files(tmp_path)
    result = judge(folder, "A-judge", *stems)
    assert result["verdict"] == "PASS" and result["pass"] is True


def test_a_judge_fails_encode_and_names_the_phase_and_its_rung(tmp_path):
    folder, stems = a_files(tmp_path, encode_jpeg=1.03)
    result = judge(folder, "A-judge", *stems)
    assert result["verdict"] == "FAIL" and result["pass"] is False
    assert "encode_jpeg:top" in result["pass_line"] and "encode_jpeg -> VMJ" in result["pass_line"]
    assert "hash" not in result["pass_line"] and "encode_lossless" not in result["pass_line"]


@pytest.mark.parametrize(("phase", "rung"), [("hash", "VMH or VMJH"), ("convert", "VMP"), ("encode_lossless", "VMP"), ("copy", "VMP")])
def test_a_judge_maps_each_failing_phase_to_its_rung(tmp_path, phase, rung):
    folder, stems = a_files(tmp_path, **{phase: 1.03})
    result = judge(folder, "A-judge", *stems)
    assert result["verdict"] == "FAIL" and f"{phase} -> {rung}" in result["pass_line"]


def test_a_judge_just_under_the_limits_passes_and_just_over_the_median_limit_fails(tmp_path):
    folder, stems = a_files(tmp_path, convert=1.005)
    assert judge(folder, "A-judge", *stems)["verdict"] == "PASS"
    folder2, stems2 = a_files(tmp_path / "two", convert=1.015)
    assert judge(folder2, "A-judge", *stems2)["verdict"] == "FAIL"


def test_a_judge_is_inconclusive_when_the_base_runs_disagree(tmp_path):
    folder = tmp_path / "run"
    manifest = sets_dir(tmp_path, base=SHA_A, fit=SHA_B)
    for label, scale in (("base", {}), ("fit", {}), ("base", {"hash": 1.02})):
        env, _ = make_env(World(scale=scale), shots=4, burst_samples=1)
        assert sfit.main(["A", label, "--run-dir", str(folder), "--manifest-dir", str(manifest)], env) == 0
    result = judge(folder, "A-judge", "sfit_a_base", "sfit_a_fit", "sfit_a_base_try1")
    assert result["verdict"] == "INCONCLUSIVE" and result["pass"] is None and "hash" in result["pass_line"]


def test_a_judge_p90_limit_is_its_own_rule(tmp_path):
    """A FIT whose median is the same but whose slowest 20 % are 3 % slower fails on p90 alone."""
    folder, stems = a_files(tmp_path)
    fit = stored(folder, "sfit_a_fit")
    key = "convert:top"
    values = sorted(fit["samples"][key])
    cut = int(len(values) * 0.8)
    fit["samples"][key] = values[:cut] + [int(v * 1.03) for v in values[cut:]]
    (folder / "sfit_a_fit.json").write_text(json.dumps(fit))
    result = judge(folder, "A-judge", *stems)
    assert result["verdict"] == "FAIL" and result["phases"][key]["fit"]["p90"] > result["phases"][key]["base_pooled"]["p90"] * 1.02
    assert result["phases"][key]["fit"]["median"] <= result["phases"][key]["base_pooled"]["median"] * 1.01


def test_a_judge_refuses_a_run_that_did_not_complete(tmp_path):
    folder, stems = a_files(tmp_path)
    data = stored(folder, "sfit_a_fit")
    data["outcome"] = "stopped: the user said stop"
    (folder / "sfit_a_fit.json").write_text(json.dumps(data))
    assert sfit.main(["A-judge", *stems, "--run-dir", str(folder)], sfit.Env(lambda r: None, say=lambda _t: None)) == 1


# ---- the nits: rung and lever mask (N1), no-shot record (N2), base agreement (N3), restart prompt (N4) ------------------------------
def test_row_a_stores_the_mode_and_lever_mask_of_every_phase(tmp_path):
    code, folder, _ = run(tmp_path, "A", "h1b-prefit", World(), shots=2, burst_samples=1)
    modes = stored(folder, "sfit_a_h1b-prefit")["modes"]
    assert code == 0 and modes["copy:top"] == ["burst/0x0"] and modes["encode_jpeg:bottom"] == ["0/0x0"] and len(modes) == 10


def test_a_judge_is_inconclusive_when_the_rung_differs_between_runs_or_inside_one(tmp_path):
    folder = tmp_path / "run"
    manifest = sets_dir(tmp_path, base=SHA_A, fit=SHA_B)
    for label, mode in (("base", 0), ("fit", 1), ("base", 0)):               # FIT ran in split mode: its encode ticks are not comparable
        world = World()
        world.mode_seq = lambda n, mode=mode: mode
        env, _ = make_env(world, shots=4, burst_samples=1)
        assert sfit.main(["A", label, "--run-dir", str(folder), "--manifest-dir", str(manifest)], env) == 0
    result = judge(folder, "A-judge", "base", "fit")
    assert result["verdict"] == "INCONCLUSIVE" and "rung (mode) or lever mask differs" in result["pass_line"]
    folder2 = tmp_path / "two"
    for label in ("base", "fit", "base"):
        world = World()
        world.mode_seq = lambda n: n % 2                                       # the mode changes inside every run
        env, _ = make_env(world, shots=4, burst_samples=1)
        assert sfit.main(["A", label, "--run-dir", str(folder2), "--manifest-dir", str(manifest)], env) == 0
    assert judge(folder2, "A-judge", "base", "fit")["verdict"] == "INCONCLUSIVE"


def test_a_record_of_no_shot_yet_is_a_shot_failure_not_a_sample(tmp_path):
    world = World()
    world.mode_seq = lambda n: 255
    code, folder, said = run(tmp_path, "A", "h1b-prefit", world, shots=2, burst_samples=1)
    data = stored(folder, "sfit_a_h1b-prefit")
    assert data["notes"]["shot_failures"] == 8 and data["pass"] is False and any("no shot yet" in t for t in said)


def test_a_judge_base_agreement_does_not_depend_on_the_order_of_the_base_runs(tmp_path):
    base = {"samples": {"k": [1000] * 20}}
    other = {"samples": {"k": [1010.1] * 20}}                                 # 1.0 % of 1010.1 but 1.01 % of 1000
    fit = {"samples": {"k": [1000] * 20}}
    one = sfit.judge_a(base, fit, other)
    two = sfit.judge_a(other, fit, base)
    assert one["verdict"] == two["verdict"] and one["phases"]["k"]["base_agree"] == two["phases"]["k"]["base_agree"]


def test_the_link_restart_prompt_says_to_close_the_rosalina_menu(tmp_path):
    world = World()
    world.restart_caps = [world.caps, world.caps]
    _, _, said = d_run(tmp_path, world)
    restart = [t for t in said if "Link restart" in t]
    assert len(restart) == 2 and all("close the Rosalina menu" in t and "A: turn on" in t for t in restart)


# ---- row B and its judge ----------------------------------------------------------------------------------------------
def b_run(tmp_path: Path, label: str, sha: str, folder: Path, _sets_build: int = 5000, _switches: tuple[str, ...] = H1B,
          **world_args: object) -> int:
    world = World()
    world.selftest = "MCP_SELFTEST_TIMING" in _switches
    for key, value in world_args.items():
        setattr(world, key, value)
    env, _ = make_env(world)
    sets = sets_dir(tmp_path / label, build=_sets_build, switches=_switches, **{label.replace("-", "_"): sha})
    return sfit.main(["B", label, "--run-dir", str(folder), "--manifest-dir", str(sets)], env)


def test_b_judge_passes_on_identical_outputs(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "base", SHA_A, folder) == 0 and b_run(tmp_path, "fit", SHA_B, folder) == 0
    result = judge(folder, "B-judge", "sfit_b_base", "sfit_b_fit")
    assert result["verdict"] == "PASS" and "4 outputs" in result["pass_line"]


def test_b_judge_fails_on_one_changed_hash(tmp_path):
    folder = tmp_path / "run"
    b_run(tmp_path, "base", SHA_A, folder)
    b_run(tmp_path, "fit", SHA_B, folder)
    data = stored(folder, "sfit_b_fit")
    data["frames"]["lossless:top"]["pixels_sha256"] = "0" * 64
    (folder / "sfit_b_fit.json").write_text(json.dumps(data))
    result = judge(folder, "B-judge", "sfit_b_base", "sfit_b_fit")
    assert result["verdict"] == "FAIL" and result["mismatch"] == ["lossless:top"] and "blocker" in result["pass_line"]


def test_b_judge_fails_on_one_changed_wire_length(tmp_path):
    folder = tmp_path / "run"
    b_run(tmp_path, "base", SHA_A, folder)
    b_run(tmp_path, "fit", SHA_B, folder)
    data = stored(folder, "sfit_b_fit")
    data["frames"]["jpeg:bottom"]["wire_bytes"] += 1
    (folder / "sfit_b_fit.json").write_text(json.dumps(data))
    assert judge(folder, "B-judge", "sfit_b_base", "sfit_b_fit")["mismatch"] == ["jpeg:bottom"]


def test_b_run_on_a_moving_screen_is_inconclusive_and_asks_for_another_still_screen(tmp_path):
    folder = tmp_path / "run"
    world = World()
    world.moving = True
    env, said = make_env(world)
    assert sfit.main(["B", "base", "--run-dir", str(folder), "--manifest-dir", str(sets_dir(tmp_path, base=SHA_A))], env) == 0
    data = stored(folder, "sfit_b_base")
    assert data["pass"] is None and data["still"] is False and "INCONCLUSIVE" in data["pass_line"] and "not still" in data["pass_line"]
    assert data["attempts"] == 3 and sum("Open another screen that does not move" in t for t in said) == 2
    b_run(tmp_path, "fit", SHA_B, folder)
    assert judge(folder, "B-judge", "sfit_b_base", "sfit_b_fit")["verdict"] == "INCONCLUSIVE"


def test_b_takes_a_raw_shot_per_screen_at_the_start_and_the_end_and_stores_them(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "base", SHA_A, folder) == 0
    data = stored(folder, "sfit_b_base")
    assert set(data["raw"]) == {"top", "bottom"} and all(v["start"] == v["end"] for v in data["raw"].values())
    assert data["still"] is True and data["lossless_matches_raw"] is True and data["attempts"] == 1
    assert all(len(v["payload_sha256"]) == 64 for v in data["frames"].values())


def test_b_screen_changed_between_two_images_is_inconclusive_never_a_miscompile(tmp_path):
    folder = tmp_path / "run"
    b_run(tmp_path, "base", SHA_A, folder)
    b_run(tmp_path, "fit", SHA_B, folder)
    data = stored(folder, "sfit_b_fit")
    for key in ("jpeg:top", "lossless:top"):                    # a minute passed: the picture and so its encoding changed
        data["frames"][key]["pixels_sha256"], data["frames"][key]["payload_sha256"] = "1" * 64, "2" * 64
    data["raw"]["top"] = {"start": "1" * 64, "end": "1" * 64}
    (folder / "sfit_b_fit.json").write_text(json.dumps(data))
    result = judge(folder, "B-judge", "sfit_b_base", "sfit_b_fit")
    assert result["verdict"] == "INCONCLUSIVE" and "raw pixels differ across the two images on top" in result["pass_line"]


def test_b_same_pixels_but_other_payload_bytes_is_the_blocker(tmp_path):
    """S1: equal decoded pixels and equal lengths can hide a changed byte stream; the payload SHA-256 sees it."""
    folder = tmp_path / "run"
    b_run(tmp_path, "base", SHA_A, folder)
    b_run(tmp_path, "fit", SHA_B, folder)
    data = stored(folder, "sfit_b_fit")
    data["frames"]["jpeg:bottom"]["payload_sha256"] = "f" * 64
    (folder / "sfit_b_fit.json").write_text(json.dumps(data))
    result = judge(folder, "B-judge", "sfit_b_base", "sfit_b_fit")
    assert result["verdict"] == "FAIL" and result["mismatch"] == ["jpeg:bottom"] and "blocker" in result["pass_line"]


def test_b_lossless_pixels_that_differ_from_the_raw_shot_fail_inside_the_run(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "base", SHA_A, folder, lossless_wrong=True) == 0
    data = stored(folder, "sfit_b_base")
    assert data["pass"] is False and data["lossless_matches_raw"] is False and "lossless pixels differ from the raw" in data["pass_line"]
    b_run(tmp_path, "fit", SHA_B, folder)
    said: list[str] = []                                                   # S2: a run that failed on its own is not judged
    assert sfit.main(["B-judge", "sfit_b_base", "sfit_b_fit", "--run-dir", str(folder)], sfit.Env(lambda r: None, say=said.append)) == 1
    assert "failed on its own" in said[-1]


# ---- row C and its judge ----------------------------------------------------------------------------------------------
def c_data(rt50: float, rt95: float, fps: float, g50: float, g95: float) -> dict:
    return {"outcome": "completed", "round_trip_ms": {"p50": rt50, "p95": rt95},
            "stream": {"fps": fps, "gap_ms_p50": g50, "gap_ms_p95": g95, "n_real": 60, "judged": True}}


def c_judge(tmp_path: Path, base, fit, base2) -> dict:
    folder = tmp_path / "run"
    folder.mkdir(parents=True)
    for n, (name, data) in enumerate((("sfit_c_base", base), ("sfit_c_fit", fit), ("sfit_c_base_try1", base2))):
        stamps = {"row": "C", "label": name, "image_sha256": SHA_B if n == 1 else SHA_A, "settings": {},
                  "started_utc": f"2026-12-08T10:0{n}:00+00:00", "finished_utc": f"2026-12-08T10:0{n}:30+00:00"}
        (folder / f"{name}.json").write_text(json.dumps({**data, **stamps}))
    return judge(folder, "C-judge", "sfit_c_base", "sfit_c_fit", "sfit_c_base_try1")


def test_row_c_measures_round_trips_and_the_stream(tmp_path):
    world = World()
    world.gap_s = 0.04
    code, folder, said = run(tmp_path, "C", "release-fit1", world, round_trips=5, stream_s=2.0)
    data = stored(folder, "sfit_c_release-fit1")
    assert code == 0 and data["round_trip_ms"]["n"] == 5 and data["stream"]["fps"] == pytest.approx(25.0)
    assert data["stream"]["gap_ms_p50"] == pytest.approx(40.0) and ("stream_start",) in world.log
    assert data["stream"]["kinds"] == {"real": 50, "same": 0, "stopped": 0} and data["stream"]["judged"] is True
    assert any("test app" in t and "moves" in t for t in said)           # B4: the stream half asks for the moving test app


def test_row_c_counts_frames_by_kind_and_judges_the_real_ones_only(tmp_path):
    world = World()
    world.gap_s = 0.04
    world.stream_flags = lambda n: frames.STREAM_F_SAME if n % 2 else 0       # every second frame is a SAME record
    _, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=3, stream_s=4.0)
    stream = stored(folder, "sfit_c_release-fit1")["stream"]
    assert stream["kinds"] == {"real": 50, "same": 50, "stopped": 0} and stream["judged"] is True
    assert stream["gap_ms_p50"] == pytest.approx(80.0) and stream["fps"] == pytest.approx(12.5, rel=0.03)   # real frames only


def test_row_c_on_a_paused_screen_stores_the_kinds_and_is_not_judged(tmp_path):
    """B4: a still screen gives SAME records every 500 ms and no JPEG; the row says so and the judge refuses to judge it."""
    world = World()
    world.gap_s = 0.5
    world.stream_flags = lambda n: frames.STREAM_F_SAME
    code, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=3, stream_s=30.0)
    data = stored(folder, "sfit_c_release-fit1")
    assert code == 0 and data["stream"]["judged"] is False and data["stream"]["kinds"]["same"] == 60 and "not judged" in data["pass_line"]
    result = c_judge(tmp_path / "j", data, data, data)
    assert result["verdict"] == "INCONCLUSIVE" and "SAME frames only" in result["pass_line"]


def test_row_c_stops_counting_at_a_stopped_frame(tmp_path):
    world = World()
    world.stream_flags = lambda n: frames.STREAM_F_STOPPED if n == 4 else 0
    _, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=1, stream_s=30.0)
    assert stored(folder, "sfit_c_release-fit1")["stream"]["kinds"] == {"real": 3, "same": 0, "stopped": 1}


def stopped_world(detail: int, **more: object) -> World:
    world = World()
    world.stream_flags = lambda n: frames.STREAM_F_STOPPED if n == 4 else 0
    world.stop_record = (frames.ErrorCode.IO, detail)
    for name, value in more.items():
        setattr(world, name, value)
    return world


def test_row_c_keeps_the_stopped_record_and_names_the_reason_in_its_pass_line(tmp_path):
    """H1: the code, raw detail, reason, counts and arrival time of the stop are stored; the line never says the screen was paused."""
    detail = (4 << 24) | (1 << 16) | (2 << 8) | 3
    world = stopped_world(detail)
    world.gap_s = 0.5
    _, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=1, stream_s=30.0)
    data = stored(folder, "sfit_c_release-fit1")
    stop = data["stream"]["stopped"]
    assert (stop["code"], stop["raw"], stop["reason"], stop["reason_text"]) == (frames.ErrorCode.IO, detail, 4, "silent")
    assert (stop["stale"], stop["refused"], stop["replaced"]) == (1, 2, 3) and stop["after_s"] == pytest.approx(2.0)
    line = data["pass_line"]
    assert "reason silent" in line and "stopped the stream after 2.0 s" in line and "paused" not in line
    assert data["stream"]["judged"] is False and data["pass"] is None


def test_row_c_stored_status_after_a_stop_is_running_and_encoder_core(tmp_path):
    """M1: after a stopped record a control connection reads STATUS bytes 118 and 119 (-1 when no encoder thread)."""
    _, folder, _ = run(tmp_path, "C", "release-fit1", stopped_world(4 << 24, stream_running=False, enc_core=None), round_trips=1, stream_s=30.0)
    assert stored(folder, "sfit_c_release-fit1")["stream"]["status_after"] == {"running": False, "enc_core": -1}
    _, folder2, _ = run(tmp_path / "b", "C", "release-fit1", stopped_world(4 << 24, stream_running=True, enc_core=1), round_trips=1, stream_s=30.0)
    assert stored(folder2, "sfit_c_release-fit1")["stream"]["status_after"] == {"running": True, "enc_core": 1}


def test_row_c_records_a_failed_status_connect_after_a_stop_and_does_not_raise(tmp_path):
    world = stopped_world(2 << 24, after_stop_error=link_client.LinkLost("gone"))
    code, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=1, stream_s=30.0)
    data = stored(folder, "sfit_c_release-fit1")
    assert code == 0 and data["stream"]["status_after"]["error"].startswith("LinkLost") and data["stream"]["stopped"]["reason_text"] == "refused"


def test_row_c_reads_status_after_a_lost_link_too(tmp_path):
    world = World()
    world.stream_flags = lambda n: 0

    def lost(self, _silence_s):
        raise link_client.LinkLost("silent")

    world.enc_core = 1
    original = FakeLink.read_stream_frame
    FakeLink.read_stream_frame = lost
    try:
        code, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=1, stream_s=30.0)
    finally:
        FakeLink.read_stream_frame = original
    data = stored(folder, "sfit_c_release-fit1")
    assert code == 1 and data["stream"]["status_after"] == {"running": False, "enc_core": 1}


def test_row_c_a_lost_link_stores_its_time_and_text_and_sets_the_pass_line(tmp_path):
    """F3: a REFUSED stop reaches the Mac as a lost link; the row keeps when it came and what it said, and the line says the stream half ran."""
    world = World()
    world.gap_s = 0.5

    def lost(self, _silence_s):
        self.w.t += 3.0
        raise link_client.LinkLost("the console closed the connection")

    original = FakeLink.read_stream_frame
    FakeLink.read_stream_frame = lost
    try:
        code, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=1, stream_s=30.0)
    finally:
        FakeLink.read_stream_frame = original
    data = stored(folder, "sfit_c_release-fit1")
    assert code == 1 and data["stream"]["after_s"] == pytest.approx(3.0) and data["stream"]["error"] == "LinkLost: the console closed the connection"
    assert "not run yet" not in data["pass_line"] and "3.0 s after START" in data["pass_line"]


def test_row_c_a_stop_with_another_code_is_named_by_its_code_not_decoded_as_a_reason(tmp_path):
    """F4: only an IO stop carries reason and counts in its detail; for LOW_MEMORY the detail is that code's own."""
    world = stopped_world(7)
    world.stop_record = (frames.ErrorCode.LOW_MEMORY, 7)
    world.gap_s = 0.5
    _, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=1, stream_s=30.0)
    data = stored(folder, "sfit_c_release-fit1")
    stop = data["stream"]["stopped"]
    assert stop["code"] == frames.ErrorCode.LOW_MEMORY and stop["code_name"] == "LOW_MEMORY" and stop["raw"] == 7 and "reason" not in stop
    assert "LOW_MEMORY" in data["pass_line"] and "reason none" not in data["pass_line"] and "replaced" not in data["pass_line"]


def test_row_c_a_stop_after_enough_frames_is_named_in_the_pass_line(tmp_path):
    """F5: 30 or more real frames before a stop still leave "stopped" in the line, not only "judged by C-judge"."""
    world = World()
    world.stream_flags = lambda n: frames.STREAM_F_STOPPED if n == 40 else 0
    world.stop_record = (frames.ErrorCode.IO, 3 << 24)
    _, folder, _ = run(tmp_path, "C", "release-fit1", world, round_trips=1, stream_s=30.0)
    data = stored(folder, "sfit_c_release-fit1")
    assert data["stream"]["judged"] is True and data["stream"]["kinds"]["stopped"] == 1
    assert "stopped" in data["pass_line"] and "reason replaced" in data["pass_line"]


def test_c_judge_passes_inside_the_base_spread(tmp_path):
    result = c_judge(tmp_path, c_data(100, 120, 20, 50, 60), c_data(102, 125, 19.5, 52, 64), c_data(103, 128, 19.6, 52.4, 66))
    assert result["verdict"] == "PASS"


def test_c_judge_fails_slower_round_trip_and_lower_fps(tmp_path):
    result = c_judge(tmp_path / "a", c_data(100, 120, 20, 50, 60), c_data(110, 121, 20, 50, 60), c_data(102, 122, 20, 50, 60))
    assert result["verdict"] == "FAIL" and "round_trip_ms.p50" in result["pass_line"] and "round_trip_ms.p95" not in result["pass_line"]
    result = c_judge(tmp_path / "b", c_data(100, 120, 20, 50, 60), c_data(100, 120, 17, 50, 60), c_data(100, 120, 19.6, 50, 60))
    assert result["verdict"] == "FAIL" and "stream.fps" in result["pass_line"]


def test_c_judge_better_than_both_bases_is_not_a_fail(tmp_path):
    assert c_judge(tmp_path, c_data(100, 120, 20, 50, 60), c_data(90, 100, 25, 40, 50), c_data(102, 122, 20.5, 51, 62))["verdict"] == "PASS"


def test_c_judge_has_a_two_percent_floor_so_equal_base_runs_do_not_fail_on_jitter(tmp_path):
    same = c_data(100, 120, 20, 50, 60)
    inside = c_judge(tmp_path / "a", same, c_data(101.9, 121.9, 19.7, 50.9, 60.9), same)
    assert inside["verdict"] == "PASS"
    over = c_judge(tmp_path / "b", same, c_data(103, 120, 20, 50, 60), same)
    assert over["verdict"] == "FAIL" and "round_trip_ms.p50" in over["pass_line"]


def test_c_judge_is_inconclusive_when_the_base_runs_differ_by_more_than_five_percent_in_the_stream(tmp_path):
    result = c_judge(tmp_path, c_data(100, 120, 20, 50, 60), c_data(100, 120, 20, 50, 60), c_data(100, 120, 18.5, 50, 60))
    assert result["verdict"] == "INCONCLUSIVE" and result["pass"] is None and "stream.fps" in result["pass_line"]
    wide_gap = c_judge(tmp_path / "g", c_data(100, 120, 20, 50, 60), c_data(100, 120, 20, 50, 60), c_data(100, 120, 20, 53, 60))
    assert wide_gap["verdict"] == "INCONCLUSIVE" and "stream.gap_ms_p50" in wide_gap["pass_line"]


# ---- S2: a judge refuses what it cannot compare ----------------------------------------------------------------------------
def stored_set(folder: Path, name: str, **changes: object) -> None:
    data = stored(folder, name)
    data.update(changes)
    (folder / f"{name}.json").write_text(json.dumps(data))


@pytest.mark.parametrize(("name", "changes", "words"), [
    ("sfit_a_base", {"row": "B"}, "is a row B run, not row A"),
    ("sfit_a_fit", {"image_sha256": SHA_A}, "carry the same image"),
    ("sfit_a_base_try1", {"image_sha256": SHA_B + ""[:0], "label": "x"}, "carry different images"),
    ("sfit_a_fit", {"started_utc": "2000-01-01T00:00:00+00:00", "finished_utc": "2000-01-01T00:00:01+00:00"}, "must finish before FIT"),
    ("sfit_a_base_try1", {"started_utc": "2000-01-01T00:00:00+00:00", "finished_utc": "2000-01-01T00:00:01+00:00"}, "must start after FIT"),
    ("sfit_a_base_try1", {"finished_utc": "2099-01-01T00:00:00+00:00"}, "not one sitting"),
    ("sfit_a_fit", {"settings": {"shots": 3}}, "different settings"),
    ("sfit_a_fit", {"pass": False, "pass_line": "row A INCOMPLETE"}, "failed on its own"),
])
def test_a_judge_refuses_runs_it_cannot_compare(tmp_path, name, changes, words):
    folder, stems = a_files(tmp_path)
    stored_set(folder, name, **changes)
    said: list[str] = []
    assert sfit.main(["A-judge", *stems, "--run-dir", str(folder)], sfit.Env(lambda r: None, say=said.append)) == 1
    assert words in said[-1]


def test_a_judge_refuses_a_run_with_too_few_samples_and_does_not_crash_on_an_empty_one(tmp_path):
    folder, stems = a_files(tmp_path)
    data = stored(folder, "sfit_a_fit")
    data["samples"]["encode_jpeg:top"] = data["samples"]["encode_jpeg:top"][:3]        # 3 of 8 planned
    (folder / "sfit_a_fit.json").write_text(json.dumps(data))
    said: list[str] = []
    assert sfit.main(["A-judge", *stems, "--run-dir", str(folder)], sfit.Env(lambda r: None, say=said.append)) == 1
    assert "fewer than 90% of the 8 planned" in said[-1]
    data["samples"]["encode_jpeg:top"] = []
    (folder / "sfit_a_fit.json").write_text(json.dumps(data))
    assert sfit.main(["A-judge", *stems, "--run-dir", str(folder)], sfit.Env(lambda r: None, say=said.append)) == 1 and "0 samples" in said[-1]


def test_judges_pick_the_runs_by_label_and_time_so_a_rerun_needs_no_stem(tmp_path):
    folder = tmp_path / "run"
    manifest = sets_dir(tmp_path, base=SHA_A, fit=SHA_B)
    for label in ("base", "base", "fit", "base"):          # a re-run of the first base: the sheet's fixed stems would now name the wrong file
        env, _ = make_env(World(), shots=8, burst_samples=1)
        assert sfit.main(["A", label, "--run-dir", str(folder), "--manifest-dir", str(manifest)], env) == 0
    result = judge(folder, "A-judge", "base", "fit")
    assert result["inputs"] == ["sfit_a_base_try1", "sfit_a_fit", "sfit_a_base_try2"] and result["verdict"] == "PASS"
    no_fit = tmp_path / "other"
    no_fit.mkdir()
    assert sfit.main(["A-judge", "base", "fit", "--run-dir", str(no_fit)], sfit.Env(lambda r: None, say=lambda _t: None)) == 1


def test_b_judge_by_label_takes_the_newest_run_of_each(tmp_path):
    folder = tmp_path / "run"
    b_run(tmp_path, "base", SHA_A, folder)
    b_run(tmp_path, "fit", SHA_B, folder)
    result = judge(folder, "B-judge", "base", "fit")
    assert result["inputs"] == ["sfit_b_base", "sfit_b_fit"] and result["verdict"] == "PASS"


# ---- row D -------------------------------------------------------------------------------------------------------------
def d_run(tmp_path: Path, world: World, **more: object):
    return run(tmp_path, "D", "release-fit1", world, minutes=0.5, poll_s=10.0, **more)


def test_d_passes_when_idle_sane_and_bit_15_holds_after_both_restarts(tmp_path):
    world = World()
    world.restart_caps = [world.caps, world.caps]
    code, folder, said = d_run(tmp_path, world)
    data = stored(folder, "sfit_d_release-fit1")
    assert code == 0 and data["pass"] is True and data["soak"]["reads"] == 3 and len(data["restarts"]) == 2
    assert all(r["bit15"] and r["sane"] for r in data["restarts"]) and sum("Link restart" in s for s in said) == 2


def test_d_detects_a_link_drop(tmp_path):
    world = World()
    world.drop_reads = {3}
    code, folder, _ = d_run(tmp_path, world)
    data = stored(folder, "sfit_d_release-fit1")
    assert data["pass"] is False and len(data["soak"]["drops"]) == 1 and "link dropped" in data["pass_line"]


def test_d_fails_when_bit_15_is_missing_after_a_restart(tmp_path):
    world = World()
    world.restart_caps = [world.caps, link_client.CAP_RAW_SHOT]
    _, folder, _ = d_run(tmp_path, world)
    data = stored(folder, "sfit_d_release-fit1")
    assert data["pass"] is False and [r["bit15"] for r in data["restarts"]] == [True, False] and "bit 15 missing after a restart" in data["pass_line"]


def test_d_fails_when_byte_94_is_not_sane_and_never_stores_a_title(tmp_path):
    world = World()
    world.running_title = 0x0004000000ABCDEF
    _, folder, _ = d_run(tmp_path, world)
    text = (folder / "sfit_d_release-fit1.json").read_text()
    assert json.loads(text)["pass"] is False and "byte 94 not sane" in json.loads(text)["pass_line"]
    assert "ABCDEF" not in text.upper() and str(0x0004000000ABCDEF) not in text


def test_status_sane_pins_each_clause():
    carried = frozenset({"running_title"})
    ok = frames.Status(*range(19), running_title=0, carried=carried)
    assert sfit.status_sane(ok)
    assert not sfit.status_sane(frames.Status(*range(19), running_title=0, carried=carried, unread=carried))      # the "not read" all ones
    assert not sfit.status_sane(frames.Status(*range(19), running_title=0, carried=carried, anomalies=("running_title",)))
    assert not sfit.status_sane(frames.Status(*range(19), running_title=None))                                      # field not carried
    assert not sfit.status_sane(frames.Status(*range(19), running_title=12, carried=carried))                       # a title is open


# ---- S3: a stop, a crash or Ctrl-C keeps what was collected --------------------------------------------------------------
def test_a_failed_timing_read_after_a_good_shot_costs_one_sample_not_the_row(tmp_path):
    world = World()
    world.fail_timing_read = {5}
    code, folder, _ = run(tmp_path, "A", "h1b-prefit", world, shots=3, burst_samples=1)
    data = stored(folder, "sfit_a_h1b-prefit")
    assert code == 0 and data["outcome"] == "completed" and data["notes"]["shot_failures"] == 1
    assert sum(len(v) for k, v in data["samples"].items() if k.startswith("encode")) == 11      # 4 x 3 shots, one lost


def test_a_stop_mid_row_keeps_the_samples_collected_and_marks_the_run_partial(tmp_path):
    world = World()
    real = FakeLink.selftest_small

    def dies(self, selector, argument, **kw):
        if selector == frames.SELFTEST_BURST and len(self.w.burst_sizes) >= 3:
            raise link_client.ConsoleError(frames.ErrorCode.BUSY, 0)
        return real(self, selector, argument, **kw)

    FakeLink.selftest_small = dies
    try:
        code, folder, _ = run(tmp_path, "A", "h1b-prefit", world, shots=2)
    finally:
        FakeLink.selftest_small = real
    data = stored(folder, "sfit_a_h1b-prefit")
    assert code == 1 and data["outcome"].startswith("stopped: burst failed") and data["partial"] is True
    assert len(data["samples"]["copy:top"]) == 3 * 29 and data["finished_utc"]


def test_a_refused_restart_after_the_soak_keeps_the_soak(tmp_path):
    world = World()
    world.selftest = False
    env, _ = make_env(world, answers=["", "stop"], minutes=0.5, poll_s=10.0)
    code = sfit.main(["D", "release-fit1", "--run-dir", str(tmp_path / "run"),
                      "--manifest-dir", str(sets_dir(tmp_path, switches=("MCP_LAUNCH",), release_fit1=SHA_A))], env)
    data = stored(tmp_path / "run", "sfit_d_release-fit1")
    assert code == 1 and data["partial"] is True and len(data["status_reads"]) == 3 and data["soak"]["reads"] == 3


@pytest.mark.parametrize(("error", "outcome"), [(KeyboardInterrupt(), "stopped: interrupted"), (EOFError(), "stopped: input closed")])
def test_ctrl_c_and_end_of_input_still_write_the_run_file(tmp_path, error, outcome):
    world = World()
    world.selftest = False
    env, _ = make_env(world, minutes=0.5, poll_s=10.0)
    asked = []

    def ask(_text):
        asked.append(1)
        if len(asked) == 2:
            raise error
        return ""

    env.ask = ask
    code = sfit.main(["D", "release-fit1", "--run-dir", str(tmp_path / "run"),
                      "--manifest-dir", str(sets_dir(tmp_path, switches=("MCP_LAUNCH",), release_fit1=SHA_A))], env)
    data = stored(tmp_path / "run", "sfit_d_release-fit1")
    assert code == 1 and data["outcome"].startswith(outcome) and data["partial"] is True and len(data["status_reads"]) == 3


def test_the_run_file_is_saved_while_a_row_runs(tmp_path):
    world = World()
    env, _ = make_env(world, shots=9, burst_samples=1)
    saved = []

    folder = tmp_path / "run"
    manifest = sets_dir(tmp_path, h1b_prefit=SHA_A)
    real = sfit.runenv.write_json

    def spy(path, data):
        saved.append(json.loads(json.dumps(data)).get("outcome"))
        return real(path, data)

    sfit.runenv.write_json = spy
    try:
        sfit.main(["A", "h1b-prefit", "--run-dir", str(folder), "--manifest-dir", str(manifest)], env)
    finally:
        sfit.runenv.write_json = real
    assert saved.count("running") >= 4 and saved[-1] == "completed"


# ---- run files, tries, labels, stop ---------------------------------------------------------------------------------------
def test_a_run_file_is_never_overwritten_and_try_numbers_advance(tmp_path):
    folder = tmp_path / "run"
    for _ in range(2):
        assert b_run(tmp_path, "base", SHA_A, folder) == 0
    assert b_run(tmp_path, "base", SHA_A, folder) == 0
    names = sorted(p.name for p in folder.glob("sfit_b_*.json"))
    assert names == ["sfit_b_base.json", "sfit_b_base_try1.json", "sfit_b_base_try2.json"]
    env, _ = make_env(World())
    sfit.main(["B", "base", "--try", "1", "--run-dir", str(folder), "--manifest-dir", str(sets_dir(tmp_path / "x", base=SHA_A))], env)
    assert (folder / "sfit_b_base_try3.json").exists()


def test_a_label_with_another_sha_is_refused(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "h1b-fit1", SHA_A, folder) == 0
    code = b_run(tmp_path / "other", "h1b-fit1", SHA_B, folder)
    data = stored(folder, "sfit_b_h1b-fit1_try1")
    assert code == 1 and data["outcome"].startswith("stopped: label h1b-fit1 was recorded with another image") and "frames" not in data


def test_a_label_with_another_build_number_is_refused(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "h1b-fit1", SHA_A, folder) == 0
    assert b_run(tmp_path / "o", "h1b-fit1", SHA_A, folder, build=5001) == 1


def test_a_console_on_the_wrong_build_is_refused_before_anything_runs(tmp_path):
    """B2: a missed install leaves the base image running; HELLO's build number must be the label's manifest's."""
    folder = tmp_path / "run"
    assert b_run(tmp_path, "h1b-fit1", SHA_B, folder, build=5000, _sets_build=5001) == 1
    data = stored(folder, "sfit_b_h1b-fit1")
    assert "console runs build 5000" in data["outcome"] and "wrong image" in data["outcome"] and "frames" not in data


def test_a_label_change_needs_a_reboot_in_between(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "h1b-prefit", SHA_A, folder, boot_count=7) == 0
    assert b_run(tmp_path, "h1b-prefit", SHA_A, folder, boot_count=7) == 0                 # same label: no reboot needed
    assert b_run(tmp_path / "o", "h1b-fit1", SHA_B, folder, boot_count=7) == 1
    assert "not restarted its link" in stored(folder, "sfit_b_h1b-fit1")["outcome"]
    assert b_run(tmp_path / "p", "h1b-fit1", SHA_B, folder, boot_count=8) == 0
    assert stored(folder, "sfit_b_h1b-fit1_try1")["boot_count"] == 8


def test_a_release_label_checks_capability_bit_15_against_mcp_launch(tmp_path):
    folder = tmp_path / "run"
    launch = link_client.CAP_APP_LAUNCH | link_client.CAP_RAW_SHOT
    # release-fit1 has MCP_LAUNCH: bit 15 must be set; release-prefit has not: bit 15 must be clear
    assert b_run(tmp_path, "release-fit1", SHA_B, folder, caps=link_client.CAP_RAW_SHOT, _switches=("MCP_LAUNCH",)) == 1
    assert "MCP_LAUNCH on" in stored(folder, "sfit_b_release-fit1")["outcome"]
    assert b_run(tmp_path / "a", "release-fit1", SHA_B, folder, caps=launch, _switches=("MCP_LAUNCH",)) == 0
    assert b_run(tmp_path / "b", "release-prefit", SHA_A, folder, _switches=(), caps=launch) == 1
    assert "MCP_LAUNCH off" in stored(folder, "sfit_b_release-prefit")["outcome"]
    assert b_run(tmp_path / "c", "release-prefit", SHA_A, folder, _switches=(), caps=link_client.CAP_RAW_SHOT) == 0


def test_a_missing_sets_folder_is_named(tmp_path):
    env, said = make_env(World())
    assert sfit.main(["B", "base", "--run-dir", str(tmp_path / "run"), "--manifest-dir", str(tmp_path / "gone")], env) == 1
    assert "set SFIT_SETS" in stored(tmp_path / "run", "sfit_b_base")["outcome"]


def test_no_manifest_means_no_run(tmp_path):
    env, _ = make_env(World())
    assert sfit.main(["B", "base", "--run-dir", str(tmp_path / "run")], env) == 1
    assert "no --manifest-dir" in stored(tmp_path / "run", "sfit_b_base")["outcome"]


def test_stop_at_the_first_prompt_ends_the_row_before_anything_is_sent(tmp_path):
    world = World()
    env, _ = make_env(world, answers=["stop"])
    code = sfit.main(["A", "base", "--run-dir", str(tmp_path / "run"), "--manifest-dir", str(sets_dir(tmp_path, base=SHA_A))], env)
    assert code == 1 and stored(tmp_path / "run", "sfit_a_base")["outcome"] == "stopped: the user said stop"
    assert [e for e in world.log if e[0] in ("shot", "selftest")] == []


def test_a_bad_label_is_refused(tmp_path):
    env, said = make_env(World())
    assert sfit.main(["A", "Bad Label", "--run-dir", str(tmp_path / "run")], env) == 1 and "image label" in said[-1]


# ---- the shell wrapper ------------------------------------------------------------------------------------------------
def test_the_shell_wrapper_fills_the_long_command_and_refuses_bad_input(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "SFIT_RUN": str(tmp_path / "r"), "SFIT_SETS": str(tmp_path / "s"), "PY": "py", "HOME": str(tmp_path)}
    good = subprocess.run(["sh", str(ROOT / "probe/scripts/sfit.sh"), "--dry-run", "A", "h1b-fit1", "2"], env=env, capture_output=True, text=True, check=False)
    assert good.returncode == 0 and f"-m probe.scripts.sfit A h1b-fit1 --run-dir {tmp_path / 'r'} --manifest-dir {tmp_path / 's'} --try 2" in good.stdout
    for bad in (["A", "BAD"], ["Z", "x"], ["A", "x", "y"], ["B-judge", "one"], ["A-judge", "a"], ["new", "x"]):
        done = subprocess.run(["sh", str(ROOT / "probe/scripts/sfit.sh"), "--dry-run", *bad], env=env, capture_output=True, text=True, check=False)
        assert done.returncode == 2, bad


def test_a_new_sitting_gets_its_own_run_folder_and_the_wrapper_refuses_without_one(tmp_path):
    """S4: the run folder is per sitting (sfit-<date>-<n>); a row with no sitting folder says to run `new` first."""
    env = {"PATH": "/usr/bin:/bin", "THREEDS_MCP_STATE_DIR": str(tmp_path / "state"), "SFIT_SETS": str(tmp_path / "s"), "PY": "py", "HOME": str(tmp_path)}
    sh = str(ROOT / "probe/scripts/sfit.sh")
    lone = subprocess.run(["sh", sh, "--dry-run", "A", "h1b-prefit"], env=env, capture_output=True, text=True, check=False)
    assert lone.returncode == 2 and "sfit.sh new" in lone.stderr
    first = subprocess.run(["sh", sh, "new"], env=env, capture_output=True, text=True, check=False)
    second = subprocess.run(["sh", sh, "new"], env=env, capture_output=True, text=True, check=False)
    assert first.returncode == 0 and second.returncode == 0
    folders = sorted(p.name for p in (tmp_path / "state" / "runs").glob("sfit-2*"))
    assert len(folders) == 2 and folders[0].endswith("-1") and folders[1].endswith("-2")
    current = (tmp_path / "state" / "runs" / "sfit-current").read_text().strip()
    assert current.endswith(folders[1])
    row = subprocess.run(["sh", sh, "--dry-run", "A", "h1b-prefit"], env=env, capture_output=True, text=True, check=False)
    assert f"--run-dir {current}" in row.stdout


def test_a_row_names_a_missing_sets_folder_and_the_wrapper_has_no_sibling_fallback(tmp_path):
    env = {"PATH": "/usr/bin:/bin", "SFIT_RUN": str(tmp_path / "r"), "SFIT_SETS": str(tmp_path / "gone"), "PY": "true", "HOME": str(tmp_path)}
    done = subprocess.run(["sh", str(ROOT / "probe/scripts/sfit.sh"), "A", "h1b-prefit"], env=env, capture_output=True, text=True, check=False)
    assert done.returncode == 2 and "sets folder" in done.stderr and "SFIT_SETS" in done.stderr
    assert "../fit2" not in (ROOT / "probe/scripts/sfit.sh").read_text()


# ---- the re-check's changes (SFIT-RUN-FIX2) ----------------------------------------------------------------------------------
def test_ns1_a_debug_image_under_a_release_label_is_refused_naming_the_expected_image(tmp_path):
    """NS1: h1b-prefit and release-prefit are both build 5000 without MCP_LAUNCH; only SELFTEST 6 tells them apart."""
    world = World()
    world.selftest = True                                   # the console still runs the debug image
    world.caps = link_client.CAP_RAW_SHOT                   # neither image has MCP_LAUNCH: bit 15 cannot tell them apart
    sets = sets_dir(tmp_path, switches=(), release_prefit=SHA_A)
    env, said = make_env(world, shots=1, burst_samples=1)
    code = sfit.main(["A", "release-prefit", "--run-dir", str(tmp_path / "run"), "--manifest-dir", str(sets)], env)
    outcome = stored(tmp_path / "run", "sfit_a_release-prefit")["outcome"]
    assert code == 1 and "is UNSUPPORTED, the console answers" in outcome and "the expected one is release-prefit" in outcome
    assert SHA_A[:12] in outcome and not any(e[0] == "shot" for e in world.log)       # refused before anything ran


def test_ns1_a_release_image_under_an_h1b_label_is_refused_and_each_right_image_runs(tmp_path):
    world = World()
    world.selftest = False                                  # the console runs the release image
    env, _ = make_env(world, shots=1, burst_samples=1)
    code = sfit.main(["A", "h1b-prefit", "--run-dir", str(tmp_path / "run"), "--manifest-dir", str(sets_dir(tmp_path, h1b_prefit=SHA_A))], env)
    assert code == 1 and "answers, the console says UNSUPPORTED" in stored(tmp_path / "run", "sfit_a_h1b-prefit")["outcome"]
    world.selftest = True
    assert b_run(tmp_path / "a", "h1b-prefit", SHA_A, tmp_path / "r2") == 0                         # h1b image, h1b label
    assert b_run(tmp_path / "b", "release-prefit", SHA_A, tmp_path / "r3", _switches=(), caps=link_client.CAP_RAW_SHOT) == 0       # release image, release label


def test_nn1_the_boot_count_refusal_is_worded_as_a_link_restart(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "h1b-prefit", SHA_A, folder, boot_count=7) == 0
    assert b_run(tmp_path / "o", "h1b-fit1", SHA_B, folder, boot_count=7) == 1
    outcome = stored(folder, "sfit_b_h1b-fit1")["outcome"]
    assert "not restarted its link" in outcome and "rebooted" not in outcome.replace("install the image and reboot", "")


def test_nn2_burst_phases_are_tagged_with_the_lever_mask_only(tmp_path):
    world = World()
    world.mode_seq = lambda n: 1                            # the sizing shot's rung is not the burst's: the record says rung 1 everywhere
    _, folder, _ = run(tmp_path, "A", "h1b-prefit", world, shots=2, burst_samples=1)
    modes = stored(folder, "sfit_a_h1b-prefit")["modes"]
    assert modes["copy:top"] == modes["hash:bottom"] == ["burst/0x0"] and modes["encode_jpeg:top"] == ["1/0x0"]


def test_nn3_the_accepted_fallback_screen_is_carried_into_the_later_b_runs(tmp_path):
    folder = tmp_path / "run"
    world = World()
    world.moving = True
    env, said = make_env(world)
    plain_ask = env.ask

    def ask(text: str) -> str:
        if "Open another screen" in said[-1]:
            world.moving = False                            # the person found a still screen
        return plain_ask(text)

    env.ask = ask
    assert sfit.main(["B", "base", "--run-dir", str(folder), "--manifest-dir", str(sets_dir(tmp_path, base=SHA_A))], env) == 0
    assert stored(folder, "sfit_b_base")["still"] is True and stored(folder, "sfit_b_base")["attempts"] == 2
    assert sum("Use this same screen for every other B run" in t for t in said) == 1
    world2 = World()
    env2, said2 = make_env(world2)
    assert sfit.main(["B", "fit", "--run-dir", str(folder), "--manifest-dir", str(sets_dir(tmp_path / "x", fit=SHA_B))], env2) == 0
    assert any("An earlier B run of this sitting needed another still screen" in t for t in said2)
    env3, said3 = make_env(World())                         # a sitting whose B runs all used Settings carries no such note
    assert sfit.main(["B", "base", "--run-dir", str(tmp_path / "clean"), "--manifest-dir", str(sets_dir(tmp_path / "y", base=SHA_A))], env3) == 0
    assert not any("An earlier B run" in t for t in said3)


def test_nn4_the_round_trip_p50_has_the_five_percent_spread_ceiling(tmp_path):
    result = c_judge(tmp_path, c_data(100, 120, 20, 50, 60), c_data(100, 120, 20, 50, 60), c_data(106, 120, 20, 50, 60))
    assert result["verdict"] == "INCONCLUSIVE" and "round_trip_ms.p50" in result["pass_line"]
    narrow = c_judge(tmp_path / "n", c_data(100, 120, 20, 50, 60), c_data(100, 120, 20, 50, 60), c_data(104, 150, 20, 50, 90))
    assert narrow["verdict"] == "PASS"                      # p95 stays out of the ceiling


def test_nn5_a_failed_newest_run_makes_the_label_judge_fail_naming_it(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "base", SHA_A, folder) == 0 and b_run(tmp_path, "fit", SHA_B, folder) == 0       # an older passing FIT run
    assert b_run(tmp_path / "w", "fit", SHA_B, folder, lossless_wrong=True) == 0                            # the newest one failed
    result = judge(folder, "B-judge", "base", "fit")
    assert result["verdict"] == "FAIL" and result["pass"] is False and "sfit_b_fit_try1" in result["pass_line"]
    assert "sfit_b_fit_try1" not in result.get("inputs", []) or result["inputs"][-1] == "sfit_b_fit_try1"


def test_nn5_a_failed_run_is_not_reported_as_no_run(tmp_path):
    folder = tmp_path / "run"
    assert b_run(tmp_path, "base", SHA_A, folder) == 0 and b_run(tmp_path / "w", "fit", SHA_B, folder, lossless_wrong=True) == 0
    result = judge(folder, "B-judge", "base", "fit")
    assert result["verdict"] == "FAIL" and "failed on its own" in result["pass_line"]
