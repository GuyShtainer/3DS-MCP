"""MC-3: the pure parts of n3ds_group (fit, times, keep awake, run file, evidence reader, verdict)."""

from __future__ import annotations

import json

import pytest

from threeds_mcp.link.frames import TICKS_PER_SECOND
from threeds_mcp.run import group as g

SCRIPT = g.parse_script(["echo 200 64", "hold 30"])


def sample(sent, back, ticks, boot=7):
    return g.StatusSample(sent, back, ticks, boot)


def test_fit_keeps_the_shortest_round_trip_and_its_middle():
    fit = g.fit_clock([sample(0, 0.5, 1000), sample(10, 10.02, 5_000_000), sample(20, 20.3, 9)])
    assert fit.mac_s == pytest.approx(10.01) and fit.fit_tick == 5_000_000 and fit.round_trip_s == pytest.approx(0.02)
    assert fit.tick_at(11.01) == 5_000_000 + TICKS_PER_SECOND
    assert fit.mac_at(5_000_000 - TICKS_PER_SECOND) == pytest.approx(9.01)


def test_fit_refuses_a_reboot_during_it_and_no_samples():
    with pytest.raises(g.GroupError):
        g.fit_clock([sample(0, 1, 1, boot=1), sample(2, 3, 2, boot=2)])
    with pytest.raises(g.GroupError):
        g.fit_clock([])
    fit = g.fit_clock([sample(0, 1, 1)])
    assert g.boot_changed(fit, 8) and not g.boot_changed(fit, 7)


def test_keep_awake_length_and_the_largest_minutes():
    assert g.keep_awake_minutes(25, 6, 15, 5, 60) == 29  # the plan's worked figure
    assert g.keep_awake_minutes(5, 2, 15, 5, 60) == 5 + 2 + 1
    assert g.largest_minutes(6, 15, 5, 60) == 25
    assert g.largest_minutes(6, 30, 15, 120) < 25


def test_times_two_members_at_defaults_leave_135_seconds():
    t = g.plan_times(transport="uds", members=2, minutes=5, p_s=15, b_s=5, gap_s=60, t_write_s=1000.0, script_min_s=10)
    assert t.session_s == pytest.approx(135)
    assert t.t0_s == 1000 + 2 * 20 + 60 + 20 and t.end_s == 1000 + 300 - 45
    assert t.release_deadline_s == 1000 + 2 * 15 + 60 and t.keep_awake_min == 5 + 2 + 1


def test_times_six_members_leave_55_and_sock_has_no_release():
    t = g.plan_times(transport="uds", members=6, minutes=5, p_s=15, b_s=5, gap_s=60, t_write_s=0, script_min_s=10)
    assert t.session_s == pytest.approx(55)
    s = g.plan_times(transport="sock", members=3, minutes=2, p_s=15, b_s=5, gap_s=60, t_write_s=0, script_min_s=10)
    assert s.t0_s == 3 * 15 + 20 and s.release_deadline_s is None and s.keep_awake_min is None


def test_window_short_is_refused_naming_the_minutes_that_fit():
    with pytest.raises(g.GroupError) as err:
        g.plan_times(transport="uds", members=6, minutes=5, p_s=15, b_s=5, gap_s=60, t_write_s=0, script_min_s=200)
    assert err.value.reason == "WINDOW_SHORT" and "minutes would fit" in err.value.text


def test_a_group_passing_30_awake_minutes_is_refused_naming_the_largest():
    with pytest.raises(g.GroupError) as err:
        g.plan_times(transport="uds", members=6, minutes=25, p_s=30, b_s=15, gap_s=120, t_write_s=0, script_min_s=10)
    assert err.value.reason == "BAD_ARGUMENT" and "largest minutes that fits is" in err.value.text


@pytest.mark.parametrize("field,value", [("p_s", 4), ("p_s", 31), ("b_s", 1), ("gap_s", 19), ("gap_s", 121), ("minutes", 0), ("minutes", 26)])
def test_argument_bounds(field, value):
    args = dict(transport="uds", members=2, minutes=5, p_s=15, b_s=5, gap_s=60, t_write_s=0, script_min_s=1)
    args[field] = value
    with pytest.raises(g.GroupError):
        g.plan_times(**args)


def test_late_release_and_late_start():
    t = g.plan_times(transport="uds", members=2, minutes=5, p_s=15, b_s=5, gap_s=60, t_write_s=0, script_min_s=1)
    assert not g.is_late_release(90, t) and g.is_late_release(90.1, t)
    assert not g.is_late_start(t.t0_s - 10, t) and g.is_late_start(t.t0_s - 9, t)


def test_budgets_match_the_plan_for_six_members():
    assert g.prepare_budget_s(6, 15) == 180 and g.release_budget_s(6, 5) == 90 and g.verdict_budget_s(6, 20) == 150


def test_script_checks():
    assert g.script_total_messages(SCRIPT) == 200 and g.script_min_seconds(SCRIPT) == pytest.approx(33)
    for bad in (["echo 0 64"], ["echo 5 15"], ["hold 0"], ["jump"], [], ["hold 1"] * 9, [5]):
        with pytest.raises(g.GroupError):
            g.parse_script(bad)


def _fit():
    return g.ClockFit(100, 0.0, 7, 0.01)


def test_run_file_keys_and_privacy():
    text = g.run_file_text(role="join", transport="sock", gid="g-20261214-120000-ab12", fit=_fit(), start_tick=200, end_tick=900, steps=SCRIPT,
                           peer="192.0.2.9", port=40500)  # fmt: skip
    body = json.loads(text)
    assert body["script"] == ["echo 200 64", "hold 30"] and body["peer"] and "loss_pct" not in body and "n1" not in text
    host = json.loads(g.run_file_text(role="host", transport="uds", gid="gid1", fit=_fit(), start_tick=200, end_tick=900, steps=SCRIPT, joins=2))
    assert "peer" not in host and host["joins"] == 2


@pytest.mark.parametrize("kw", [dict(role="x"), dict(transport="tcp"), dict(gid="bad gid"), dict(start_tick=900), dict(start_tick=50),
                                dict(role="host"), dict(peer="192.0.2.1", transport="uds", role="join")])  # fmt: skip
def test_run_file_refusals(kw):
    args = dict(role="join", transport="sock", gid="gid1", fit=_fit(), start_tick=200, end_tick=900, steps=SCRIPT)
    args.update(kw)
    if kw.get("role") == "host":
        args["joins"] = None
    with pytest.raises(g.GroupError):
        g.run_file_text(**args)


def lines(*objs):
    return ("\n".join(json.dumps(o) for o in objs) + "\n").encode()


def test_evidence_caps():
    assert g.read_evidence(None).state is g.EvidenceState.MISSING
    ok = g.read_evidence(lines({"ev": "start"}, {"ev": "verdict", "result": "PASS"}))
    assert ok.state is g.EvidenceState.OK and ok.last("verdict")["result"] == "PASS"
    assert g.read_evidence(b"x" * (256 * 1024 + 1)).state is g.EvidenceState.TORN
    assert g.read_evidence(b'{"a":"' + b"y" * 4096 + b'"}\n').state is g.EvidenceState.TORN
    just = b'{"a":"' + b"y" * (4096 - 8 - 1) + b'"}\n'
    assert len(just) == 4096 and g.read_evidence(just).state is g.EvidenceState.OK
    for torn in (b"not json\n", b"[1]\n", b"\n"):
        assert g.read_evidence(torn).state is g.EvidenceState.TORN


def test_peer_bad_is_trusted_only_inside_the_tick_range():
    data = lines({"ev": "verdict", "tick": 150, "result": "MISSED", "reason": "run file refused"})
    assert g.read_bad_reason(data, 100, 900) == "run file refused"
    assert g.read_bad_reason(data, 200, 900) == "" and g.read_bad_reason(None, 1, 2) == ""


GID = "gid1"


def ev(role, *, sent=0, recv=0, lost=0, seen=0, result="PASS", over=0, gid=GID):
    return g.read_evidence(lines(
        {"ev": "start", "gid": gid, "role": role, "tick": 1},
        {"ev": "closed", "gid": gid, "role": role, "tick": 2, "what": "udsExit", "over_ms": over},
        {"ev": "summary", "gid": gid, "role": role, "tick": 3, "sent": sent, "recv": recv, "lost": lost, "joins_seen": seen},
        {"ev": "verdict", "gid": gid, "role": role, "tick": 4, "result": result, "reason": "script done"}))


def good(**over):
    members = {"n1": g.MemberEvidence("n1", "host", ev("host", recv=400, seen=2)),
               "n2": g.MemberEvidence("n2", "join", ev("join", sent=200, recv=200)),
               "n3": g.MemberEvidence("n3", "join", ev("join", sent=200, recv=200))}  # fmt: skip
    members.update(over)
    return list(members.values())


def run(members, **kw):
    return g.group_verdict(members, gid=GID, transport="uds", script=SCRIPT, **kw)


def test_pass_when_everything_agrees():
    v = run(good())
    assert v.result is g.GroupResult.PASS and v.reasons == ()


def test_missing_or_torn_member_is_unproven_not_fail():
    v = run(good(n3=g.MemberEvidence("n3", "join", g.read_evidence(None))))
    assert v.result is g.GroupResult.UNPROVEN and "n3" in v.reasons[0]
    v = run(good(n3=g.MemberEvidence("n3", "join", g.Evidence(g.EvidenceState.MISSING, why="no evidence file", peer_bad="run file refused"))))
    assert "run file refused" in v.reasons[0]


def test_other_gid_boot_change_missed_and_over_ms_are_unproven():
    assert run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=200, recv=200, gid="other")))).result is g.GroupResult.UNPROVEN
    assert run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=200, recv=200), boot_changed=True))).result is g.GroupResult.UNPROVEN
    assert run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=200, recv=200, result="MISSED")))).result is g.GroupResult.UNPROVEN
    assert run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=200, recv=200, over=30_001)))).result is g.GroupResult.UNPROVEN
    assert run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=200, recv=200, over=30_000)))).result is g.GroupResult.PASS
    assert run(good(), late_start=True).result is g.GroupResult.UNPROVEN
    assert run(good(), late_put=True).result is g.GroupResult.UNPROVEN


def test_a_members_own_fail_is_fail():
    v = run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=200, recv=200, result="FAIL"))))
    assert v.result is g.GroupResult.FAIL and v.per_member["n2"] == "FAIL"


def test_host_must_count_every_join():
    v = run(good(n1=g.MemberEvidence("n1", "host", ev("host", recv=400, seen=1))))
    assert v.result is g.GroupResult.FAIL and "counted 1 joins" in v.reasons[0]


def test_a_join_that_sent_less_than_the_script_total_fails_even_with_both_pass():
    """MC-4 B1's defence in depth: two PASS lines with agreeing counts, but the join stopped early."""
    v = run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=100, recv=100)),
                 n1=g.MemberEvidence("n1", "host", ev("host", recv=300, seen=2))))  # fmt: skip
    assert v.result is g.GroupResult.FAIL and "script's total" in v.reasons[0]


def test_loss_limit_defaults_zero_for_sock_two_percent_for_uds():
    lossy = good(n1=g.MemberEvidence("n1", "host", ev("host", recv=398, seen=2)),
                 n2=g.MemberEvidence("n2", "join", ev("join", sent=200, recv=198, lost=2)))  # fmt: skip
    assert g.group_verdict(lossy, gid=GID, transport="uds", script=SCRIPT).result is g.GroupResult.PASS  # 1 % of 200 on n2, 0.5 % host
    assert g.group_verdict(lossy, gid=GID, transport="sock", script=SCRIPT).result is g.GroupResult.FAIL
    assert g.group_verdict(lossy, gid=GID, transport="sock", script=SCRIPT, loss_pct=1.0).result is g.GroupResult.PASS
    with pytest.raises(g.GroupError):
        g.group_verdict(lossy, gid=GID, transport="uds", script=SCRIPT, loss_pct=101)


def test_host_receiving_more_than_was_sent_is_a_fail():
    v = run(good(n1=g.MemberEvidence("n1", "host", ev("host", recv=401, seen=2))))
    assert v.result is g.GroupResult.FAIL


def test_unproven_wins_over_fail():
    v = run(good(n2=g.MemberEvidence("n2", "join", ev("join", sent=200, result="FAIL")), n3=g.MemberEvidence("n3", "join", g.read_evidence(None))))
    assert v.result is g.GroupResult.UNPROVEN and len(v.reasons) >= 2


def test_needs_one_host():
    with pytest.raises(g.GroupError):
        run([m for m in good() if m.role == "join"])
