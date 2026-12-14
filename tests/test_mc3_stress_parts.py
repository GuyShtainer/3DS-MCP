"""MC-3: the stress runner's parts (RunnerFence, TTY rule, put journal, stop rules, start checks, cleanup order). Fakes only."""

from __future__ import annotations

import asyncio
import json

import pytest

from threeds_mcp.server import dispatch
from threeds_mcp.stress import cleanup, fence, puts, stoprules
from threeds_mcp.stress.stoprules import Readings, StopRules

BUILT = sorted(n for n in (
    "n3ds_status", "n3ds_screenshot", "n3ds_get", "n3ds_put", "n3ds_rm", "n3ds_stream_start", "n3ds_stream_stop", "n3ds_neutral",
    "n3ds_press", "n3ds_install", "n3ds_launch", "n3ds_kill", "n3ds_net_release", "n3ds_group", "n3ds_run_start", "n3ds_write_memory",
    "n3ds_stop", "n3ds_wireless_off", "n3ds_keep_awake", "n3ds_reset_to", "n3ds_delete", "n3ds_mkdir"))


def consume(f, tool, **args):
    f.arm(tool, args)
    return asyncio.run(f.consume(tool, "id1"))


# ---- RunnerFence and the TTY rule (R2-S4) -----------------------------------------------------------------------------------------
@pytest.mark.parametrize("tool", [n for n in BUILT if n not in fence.ALLOWED_TOOLS])
def test_every_other_tool_is_refused_fence_no_record(tool):
    verdict = consume(fence.RunnerFence("mcstress-g1-"), tool, path="mcstress-g1-a")
    assert not verdict.allowed and "fence_no_record" in verdict.reason


def test_the_allow_list_is_frozen_and_names_what_the_plan_names():
    assert fence.ALLOWED_TOOLS == {"n3ds_status", "n3ds_screenshot", "n3ds_get", "n3ds_put", "n3ds_rm", "n3ds_stream_start",
                                   "n3ds_stream_stop", "n3ds_neutral"}  # fmt: skip
    assert isinstance(fence.ALLOWED_TOOLS, frozenset)


def test_put_and_rm_only_for_the_runners_prefix():
    f = fence.RunnerFence("mcstress-g1-")
    assert consume(f, "n3ds_put", path="/3ds-mcp/x/mcstress-g1-0001.bin").allowed
    assert consume(f, "n3ds_rm", path="mcstress-g1-0001.bin").allowed
    for bad in ("other.bin", "/3ds-mcp/x/save.sav", "mcstress-g1-/../save", "mcstress-g1-*"):
        assert not consume(f, "n3ds_rm", path=bad).allowed
    assert not consume(f, "n3ds_put").allowed  # no name at all
    f.arm("n3ds_put", {"path": "mcstress-g1-a"})
    assert not asyncio.run(f.consume("n3ds_rm", None)).allowed  # armed for another tool


def test_a_call_without_arm_and_one_arm_per_consume():
    f = fence.RunnerFence("mcstress-g1-")
    assert not asyncio.run(f.consume("n3ds_status", None)).allowed
    f.arm("n3ds_status", {})
    assert asyncio.run(f.consume("n3ds_status", None)).allowed
    assert not asyncio.run(f.consume("n3ds_status", None)).allowed


def test_no_tty_refuses_to_start_either_side():
    fence.require_tty(isatty=lambda fd: True)
    for dead in (0, 1):
        with pytest.raises(fence.NoTty):
            fence.require_tty(isatty=lambda fd, dead=dead: fd != dead)


def test_the_fence_tool_names_exist_as_real_tool_names_in_the_dispatcher_set():
    assert "n3ds_group" in dispatch.NO_CONSOLE_TOOLS  # the runner must never be able to reach it
    assert "n3ds_group" not in fence.ALLOWED_TOOLS


# ---- the put journal (R2-N12) -----------------------------------------------------------------------------------------------------
def test_the_name_is_on_disk_before_the_put_and_a_killed_runner_leaves_a_list(tmp_path):
    j = puts.PutJournal(tmp_path / "stress" / "puts.jsonl", "mcstress-g1-")
    j.record("n1", "/3ds-mcp/t", "mcstress-g1-0001.bin")
    assert j.pending() == [("n1", "/3ds-mcp/t", "mcstress-g1-0001.bin")]  # read by a NEW object: what a restart sees
    assert puts.PutJournal(tmp_path / "stress" / "puts.jsonl", "mcstress-g2-").pending() == j.pending()
    with (tmp_path / "stress" / "puts.jsonl").open("a") as handle:
        handle.write('{"console": "n1", "fol')  # a torn last line
    assert len(j.pending()) == 1


def test_the_next_start_deletes_exactly_the_recorded_names(tmp_path):
    path = tmp_path / "puts.jsonl"
    old = puts.PutJournal(path, "mcstress-old-")
    old.record("n1", "/f", "mcstress-old-1.bin")
    old.record("n2", "/f", "mcstress-old-2.bin")
    path.write_text(path.read_text() + json.dumps({"console": "n1", "folder": "/f", "name": "save.sav"}) + "\n")  # never ours
    gone: list[str] = []
    left = puts.PutJournal(path, "mcstress-new-").delete_recorded(lambda c, f, n: gone.append(n) or n != "mcstress-old-2.bin")
    assert gone == ["mcstress-old-1.bin", "mcstress-old-2.bin"] and "save.sav" in left and "mcstress-old-2.bin" in left
    assert [n for _, _, n in puts.PutJournal(path, "x-").pending()] == ["mcstress-old-2.bin", "save.sav"]


@pytest.mark.parametrize("name", ["other.bin", "mcstress-g1-/x", "mcstress-g1-*", "mcstress-g1-..", "mcstress-g2-a"])
def test_the_journal_refuses_a_name_off_the_prefix_and_writes_nothing(tmp_path, name):
    j = puts.PutJournal(tmp_path / "p.jsonl", "mcstress-g1-")
    with pytest.raises(ValueError):
        j.record("n1", "/f", name)
    assert not (tmp_path / "p.jsonl").exists()


# ---- stop rules: one fake-driven test each (MC-3) ---------------------------------------------------------------------------------
def reading(**kw):
    base = dict(now_s=0.0, load1=1.0, cores=8, pressure=1, swap_used_mb=1000.0, swap_free_mb=4000.0, server_rss_mb=200.0)
    base.update(kw)
    return Readings(**base)


def rules(pressure=1, swap=1000.0):
    return StopRules(pressure, swap)


def test_quiet_readings_do_not_stop():
    assert rules().check(reading()) is None


def test_load_over_three_quarters_of_the_cores_for_ten_seconds():
    r = rules()
    assert r.check(reading(now_s=0, load1=6.5)) is None
    assert r.check(reading(now_s=9.9, load1=6.5)) is None
    assert "load" in r.check(reading(now_s=10.0, load1=6.5))
    r2 = rules()
    r2.check(reading(now_s=0, load1=6.5))
    r2.check(reading(now_s=5, load1=1.0))  # a dip resets the count
    assert r2.check(reading(now_s=12, load1=6.5)) is None


def test_pressure_start_at_warn_runs_warn_to_critical_stops_normal_to_warn_stops():
    assert rules(pressure=2).check(reading(pressure=2)) is None
    assert "pressure" in rules(pressure=2).check(reading(pressure=4))
    assert "pressure" in rules(pressure=1).check(reading(pressure=2))
    assert "pressure" in rules(pressure=4).check(reading(pressure=4))


def test_swap_growth_swap_free_and_resident_memory():
    assert rules().check(reading(swap_used_mb=1512.0)) is None
    assert "swap grew" in rules().check(reading(swap_used_mb=1513.0))
    r = rules()
    r.new_step(9000.0)
    assert r.check(reading(swap_used_mb=9400.0)) is None
    assert "swap free" in rules().check(reading(swap_free_mb=511.0))
    assert "resident" in rules().check(reading(server_rss_mb=1025.0))


def test_watchdog_unknown_guard_link_other_heavy_and_q():
    assert "watchdog" in rules().check(reading(check_late_s=5.1))
    assert rules().check(reading(check_late_s=5.0)) is None
    assert "UNKNOWN" in rules().check(reading(unknown_seen=True))
    assert "LEASE_NONE" in rules().check(reading(result_reasons=("LEASE_NONE",)))
    assert "GUARD_NOT_BOUND" in rules().check(reading(result_reasons=("GUARD_NOT_BOUND",)))
    assert rules().check(reading(result_reasons=("DEADLINE",))) is None
    assert "n2" in rules().check(reading(link_down_s={"n1": 29.0, "n2": 31.0}))
    assert "pytest" in rules().check(reading(other_heavy="pytest pid 1"))
    assert "q" in rules().check(reading(quit_pressed=True))


def test_start_refusals():
    ok = dict(free_disk_gb=50, load1=1, cores=8, pressure=2, swap_free_mb=900)
    assert stoprules.start_refusal(**ok) is None  # warn at start runs (R2-S5)
    assert "disk" in stoprules.start_refusal(**{**ok, "free_disk_gb": 9.9})
    assert "load" in stoprules.start_refusal(**{**ok, "load1": 3.1})
    assert stoprules.start_refusal(**{**ok, "load1": 3.0}) is None
    assert "critical" in stoprules.start_refusal(**{**ok, "pressure": 4})
    assert "swap" in stoprules.start_refusal(**{**ok, "swap_free_mb": 100})
    assert "heavy" in stoprules.start_refusal(**ok, other_heavy="gate")


# ---- cleanup order ----------------------------------------------------------------------------------------------------------------
def test_cleanup_runs_in_the_plans_order_and_the_summary_is_last_even_after_a_failure():
    seen: list[str] = []

    def step(name, boom=False):
        def run():
            seen.append(name)
            if boom:
                raise OSError("card gone")
        return run

    result = cleanup.run_cleanup({n: step(n, boom=n == "neutral") for n in cleanup.STEP_ORDER})
    assert seen == ["streams", "neutral", "files", "lock", "summary"] == list(result.order)
    assert "neutral" in result.failures and "card gone" in result.failures["neutral"]
    with pytest.raises(ValueError):
        cleanup.run_cleanup({"streams": lambda: None})


# ---- the real readers, fed text ---------------------------------------------------------------------------------------------------
def test_readers_parse_sysctl_and_ps_text_and_fail_closed():
    from threeds_mcp.stress import readers

    assert readers.load1(lambda a: "{ 12.50 9.10 7.00 }\n") == 12.5
    assert readers.pressure_level(lambda a: "2\n") == 2 and readers.pressure_level(lambda a: "") == 4  # unreadable is critical
    assert readers.swap_mb(lambda a: "total = 10240.00M  used = 9420.50M  free = 819.50M  (encrypted)") == (9420.5, 819.5)
    assert readers.swap_mb(lambda a: "total = 4.00G  used = 1.00G  free = 3.00G")[1] == 3072.0
    assert readers.rss_mb(1, lambda a: " 204800\n") == 200.0
    for bad in (readers.load1, readers.swap_mb):
        with pytest.raises(ValueError):
            bad(lambda a: "")
