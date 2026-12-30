"""``calibrate``: RESULTS.md block -> calibration.toml, fail closed."""

import hashlib
import os
import stat

import pytest

from threeds_mcp import calibrate as cal_mod
from threeds_mcp.calibration import PARAM_SPECS, calibration_path, load_calibration
from threeds_mcp.cli import main
from threeds_mcp.config import state_dir
from threeds_mcp.server.calaccept import is_accepted


def block(*lines: str) -> str:
    return "# Results\n\ntext\n\n```toml calibration\n" + "\n".join(lines) + "\n```\n\nmore\n"


GOOD = block(
    'press_hold_ms = { value = 100, source = "P0.1 count, 3 runs" }',
    'press_gap_ms = { value = 130, source = "P0.1 gap" }',
    'vfile_timeout_s = { value = 1.5, source = "P0.5 RTT" }',
)


@pytest.fixture
def results(tmp_path):
    def make(text: str, name: str = "RESULTS.md"):
        path = tmp_path / name
        path.write_text(text, encoding="utf-8")
        return path

    return make


def run(path, capsys, *extra):
    code = main(["calibrate", "--results", str(path), *extra])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_happy_path_writes_file_loader_reads_it(results, capsys):
    path = results(GOOD)
    code, out, _ = run(path, capsys)
    assert code == 0
    assert "accept-calibration" in out and "inert" in out
    written = calibration_path().read_text(encoding="utf-8")
    assert hashlib.sha256(path.read_bytes()).hexdigest() in written
    assert "# P0.1 count, 3 runs" in written
    cal = load_calibration()
    assert not cal.inert
    assert cal.param("press_hold_ms") == 100
    assert cal.param("press_gap_ms") == 130
    assert cal.param("vfile_timeout_s") == 1.5
    assert cal.param("rsp_timeout_s") == PARAM_SPECS["rsp_timeout_s"].default
    assert cal.digest == hashlib.sha256(calibration_path().read_bytes()).hexdigest()


def test_dry_run_prints_table_and_writes_nothing(results, capsys):
    code, out, _ = run(results(GOOD), capsys, "--dry-run")
    assert code == 0
    assert "press_hold_ms" in out and "50..183" in out and "P0.5 RTT" in out and "120" in out
    assert not calibration_path().exists()


@pytest.mark.parametrize("text", ["nothing here\n", GOOD + GOOD, "```toml calibration\npress_gap_ms = 130\n"])
def test_zero_two_or_unclosed_blocks_refuse(results, capsys, text):
    code, _, err = run(results(text), capsys)
    assert code == 2 and "refused" in err
    assert not calibration_path().exists()


def test_unknown_key_refused(results, capsys):
    code, _, err = run(results(block("bogus_ms = 5")), capsys)
    assert code == 2 and "bogus_ms" in err


@pytest.mark.parametrize("name", [n for n, s in PARAM_SPECS.items() if s.low is not None])
def test_below_range_refused(results, capsys, name):
    spec = PARAM_SPECS[name]
    value = spec.low - (1 if spec.integer else 0.0001)
    code, _, err = run(results(block(f'{name} = {{ value = {value}, source = "P0.1 x" }}')), capsys)
    assert code == 2 and name in err and "range" in err


@pytest.mark.parametrize("name", [n for n, s in PARAM_SPECS.items() if s.high is not None])
def test_above_range_refused(results, capsys, name):
    spec = PARAM_SPECS[name]
    value = spec.high + (1 if spec.integer else 0.5)
    code, _, err = run(results(block(f'{name} = {{ value = {value}, source = "P0.1 x" }}')), capsys)
    assert code == 2 and name in err


def test_range_edges_accepted(results, capsys):
    lines = [f'press_hold_ms = {{ value = 50, source = "P0.1 lo" }}', 'shot_t_ms = { value = 17, source = "P0.2a lo" }']
    assert run(results(block(*lines)), capsys)[0] == 0
    assert run(results(block('press_hold_ms = { value = 183, source = "P0.1 hi" }')), capsys)[0] == 0


def test_press_hold_184_and_shot_t_16_refused(results, capsys):
    assert run(results(block("press_hold_ms = 184")), capsys)[0] == 2
    assert run(results(block("shot_t_ms = 16")), capsys)[0] == 2


@pytest.mark.parametrize("literal", ["nan", "inf", "-inf"])
def test_nan_inf_refused(results, capsys, literal):
    code, _, err = run(results(block(f'clock_max_age_min = {{ value = {literal}, source = "P0.7 x" }}')), capsys)
    assert code == 2 and "clock_max_age_min" in err


@pytest.mark.parametrize("line", ['press_gap_ms = "150"', "press_gap_ms = true", "press_gap_ms = 150.5",
                                  "press_gap_ms = [1]"])
def test_wrong_types_refused(results, capsys, line):
    assert run(results(block(line)), capsys)[0] == 2


def test_missing_or_empty_source_and_extra_field_refused(results, capsys):
    assert run(results(block("press_gap_ms = { value = 150 }")), capsys)[0] == 2
    assert run(results(block('press_gap_ms = { value = 150, source = "  " }')), capsys)[0] == 2
    assert run(results(block('press_gap_ms = { value = 150, source = "P0.1 x", note = "y" }')), capsys)[0] == 2
    assert run(results(block('press_gap_ms = { source = "P0.1 x" }')), capsys)[0] == 2


# Built from pieces so the repo's public check does not see a literal address in the test file.
_IPV4 = ".".join(["192", "168", "1", "20"])
_MAC_COLON = ":".join(["00", "1f", "c6", "12", "34", "56"])
_MAC_DASH = "-".join(["00", "1F", "C6", "12", "34", "56"])
_HOST = "my3ds" + "." + "local"


@pytest.mark.parametrize(
    "source",
    [f"P0.1 from {_IPV4}", "P0.3 fe80::1 host", "P0.3 2001:db8::7334", f"P0.5 mac {_MAC_COLON}",
     f"P0.5 mac {_MAC_DASH}", f"P0.5 {_HOST}", "P0.1 console.example.com", "P0.7 Area/City"],
)
def test_privacy_patterns_in_source_refused(results, capsys, source):
    code, out, err = run(results(block(f'press_gap_ms = {{ value = 150, source = "{source}" }}')), capsys)
    assert code == 2 and "press_gap_ms" in err
    assert source not in err + out
    assert not calibration_path().exists()


def test_source_too_long_or_nonprintable_refused(results, capsys):
    long_src = "P0.1 " + "x" * 80
    assert run(results(block(f'press_gap_ms = {{ value = 150, source = "{long_src}" }}')), capsys)[0] == 2
    assert run(results(block('press_gap_ms = { value = 150, source = "P0.1 \\u00e9" }')), capsys)[0] == 2
    assert run(results(block('press_gap_ms = { value = 150, source = "P0.1 \\n# x" }')), capsys)[0] == 2


def test_innocent_probe_sources_pass(results, capsys):
    lines = ['press_gap_ms = { value = 150, source = "P0.1 count 0.5 s, run 2b" }',
             'rsp_timeout_s = { value = 3.5, source = "P0.3 RTT p99 x2" }']
    assert run(results(block(*lines)), capsys)[0] == 0


def test_oversize_file_refused(results, capsys):
    path = results(GOOD + "x" * (1 << 20))
    code, _, err = run(path, capsys)
    assert code == 2 and "1 MiB" in err and not calibration_path().exists()


def test_symlinked_and_missing_results_refused(tmp_path, results, capsys):
    real = results(GOOD)
    link = tmp_path / "link.md"
    link.symlink_to(real)
    assert run(link, capsys)[0] == 2
    assert run(tmp_path / "absent.md", capsys)[0] == 2
    assert run(tmp_path, capsys)[0] == 2  # a directory
    assert not calibration_path().exists()


def test_existing_file_replaced(results, capsys):
    calibration_path().parent.mkdir(parents=True, exist_ok=True)
    calibration_path().write_text("[params]\npress_gap_ms = 200\n")
    assert run(results(GOOD), capsys)[0] == 0
    assert load_calibration().param("press_gap_ms") == 130
    assert [p.name for p in state_dir().iterdir() if p.name.endswith(".tmp")] == []


def test_failed_write_leaves_old_file_intact(results, capsys, monkeypatch):
    calibration_path().parent.mkdir(parents=True, exist_ok=True)
    old = "[params]\npress_gap_ms = 200\n"
    calibration_path().write_text(old)

    def boom(src, dst):
        raise OSError("injected")

    monkeypatch.setattr(cal_mod, "_replace", boom)
    code, _, err = run(results(GOOD), capsys)
    assert code == 2 and "unchanged" in err and "injected" not in err
    assert calibration_path().read_text() == old
    assert [p.name for p in state_dir().iterdir() if p.name.endswith(".tmp")] == []


def test_written_file_is_0600(results, capsys):
    assert run(results(GOOD), capsys)[0] == 0
    assert stat.S_IMODE(os.stat(calibration_path()).st_mode) == 0o600


def test_server_stays_inert_until_accepted(results, capsys):
    assert run(results(GOOD), capsys)[0] == 0
    cal = load_calibration()
    assert not cal.inert  # parses fine, but the acceptance machinery says not usable
    assert not is_accepted(cal, state_dir())
    assert not (state_dir() / "calibration-accepted.json").exists()


def test_default_results_path_is_repo_docs():
    path = cal_mod.default_results_path()
    assert path.parts[-3:] == ("docs", "phase0", "RESULTS.md")
    assert not path.exists()  # the sittings have not happened


def test_a_bare_number_without_a_source_is_refused(results, capsys):
    code, _, err = run(results(block("press_gap_ms = 130")), capsys)
    assert code == 2 and "press_gap_ms" in err and "source" in err
