"""MC-3: n3ds_group's orchestration over fake members: every outcome of R2-B2 (OK, REFUSED, FAILED, no reply within B), GROUP_LATE, late
put, late start, a boot change, the verdict, and that no step is sent when any member is refused at the pre-check."""

from __future__ import annotations

import asyncio
import contextlib
import json

import pytest

from threeds_mcp.run import group as g
from threeds_mcp.run.grouptool import Busy, GroupTool, ReleaseOutcome
from threeds_mcp.server.results import APP_MAY_STILL_RUN_TEXT, Reason, ResultClass, failed, ok, refused, unknown

GID = "g-20261214-120000-ab12"
SCRIPT = ["echo 10 64"]


class Fake:
    def __init__(self, cid, log, **kw):
        self.console_id, self.log, self.kw = cid, log, kw
        self.files: dict[str, bytes] = {}
        self.boot = kw.get("boot", 7)
        self.latched: list[str] = []

    def _do(self, what):
        self.log.append((self.console_id, what))

    async def precheck(self):
        return self.kw.get("precheck")

    async def status_sample(self):
        self._do("status")
        return g.StatusSample(100.0, 100.01, 5_000_000, self.boot)

    async def boot_count(self):
        return self.kw.get("boot_now", self.boot)

    async def clear_stale(self):
        self._do("clear")
        if "clear_advance" in self.kw:
            self.kw["clock"].t += self.kw["clear_advance"]

    async def _step(self, name):
        self._do(name)
        return self.kw.get(f"{name}_result", ok(name))

    async def put_run_file(self, text):
        self.files["run"] = text.encode()
        self.put_at = self.kw["clock"].t
        if "put_raises" in self.kw:
            raise self.kw["put_raises"]
        return await self._step("put")

    async def launch(self):
        return await self._step("launch")

    async def detach(self):
        return await self._step("detach")

    async def keep_awake(self, minutes):
        self.awake = minutes
        return await self._step("awake")

    async def close_app(self):
        self._do("close")

    async def delete_run_file(self):
        self._do("delete_run")
        self.files.pop("run", None)

    async def peer_address(self):
        return "192.0.2.5"

    async def release_send(self, minutes, bound_s):
        self._do(f"release:{bound_s:g}")
        if "advance" in self.kw:
            self.kw["clock"].t += self.kw["advance"]
        return self.kw.get("release", ReleaseOutcome.OK)

    async def latch(self, text):
        self.latched.append(text)
        self._do("latch")

    async def latch_reason(self):
        return self.kw.get("latched_reason")

    async def is_away(self):
        return self.kw.get("away", False)

    async def read_file(self, name):
        self._do(f"read:{name}")
        return self.files.get(name)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


def make(**per):
    log, clock = [], Clock()
    fakes = {cid: Fake(cid, log, clock=clock, **per.get(cid, {})) for cid in ("n1", "n2")}

    @contextlib.asynccontextmanager
    async def hold(ids):
        if "busy" in per.get("hold", {}):
            raise Busy(per["hold"]["busy"])
        yield

    tool = GroupTool(members=lambda gid: (GID, list(fakes.values())), hold=hold, now=clock,
                     bound=lambda s: _Bound(per.get("over_p"), s))  # fmt: skip
    return tool, fakes, log, clock


class _Bound:
    """A bound that fails the call at once when the member named in ``over_p`` is the one in flight."""

    def __init__(self, over, seconds):
        self.over, self.seconds = over, seconds

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def call(tool, action, **kw):
    return asyncio.run(tool.call(action, GID, **kw))


PREP = dict(transport="uds", minutes=5, script=SCRIPT, roles={"n1": "host", "n2": "join"})


def acts(log, what):
    return [c for c, w in log if w == what]


def test_prepare_then_release_ok_sends_in_id_order_with_the_send_bound():
    tool, fakes, log, clock = make()
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.OK and got.data["release_deadline_in_s"] == 90.0 and got.data["keep_awake_min"] == 8
    assert acts(log, "put") == ["n1", "n2"] and acts(log, "awake") == ["n1", "n2"] and fakes["n1"].awake == 8
    run = json.loads(fakes["n2"].files["run"])
    assert run["role"] == "join" and run["gid"] == GID and "loss_pct" not in run and "n1" not in json.dumps(run)
    clock.t += 80
    got = call(tool, "release")
    assert got.cls is ResultClass.OK and [c for c, w in log if w == "release:5"] == ["n1", "n2"]


def test_release_after_the_deadline_is_group_late_and_closes_the_waiting_apps():
    tool, fakes, log, clock = make()
    call(tool, "prepare", **PREP)
    clock.t += 91
    got = call(tool, "release")
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.GROUP_LATE
    assert APP_MAY_STILL_RUN_TEXT in got.text  # D: a close is never claimed
    assert not [w for _, w in log if w.startswith("release:")] and sorted(acts(log, "close")) == ["n1", "n2"]
    assert call(tool, "verdict").data["verdict"] == "UNPROVEN"


def test_no_reply_within_b_is_unknown_latches_that_member_stops_and_closes_the_rest():
    tool, fakes, log, clock = make(n1={"release": ReleaseOutcome.NO_REPLY})
    call(tool, "prepare", **PREP)
    got = call(tool, "release")
    assert got.cls is ResultClass.UNKNOWN and got.latch and fakes["n1"].latched
    assert acts(log, "latch") == ["n1"] and not acts(log, "release:5")[1:]  # n2 was never sent a release
    assert acts(log, "close") == ["n2"]  # the member not yet released has its waiting app closed
    assert call(tool, "verdict").data["verdict"] == "UNPROVEN"


@pytest.mark.parametrize("outcome,cls", [(ReleaseOutcome.REFUSED, ResultClass.REFUSED), (ReleaseOutcome.FAILED, ResultClass.FAILED)])
def test_refused_or_failed_release_stops_the_sequence_without_a_latch(outcome, cls):
    tool, fakes, log, _ = make(n1={"release": outcome})
    call(tool, "prepare", **PREP)
    got = call(tool, "release")
    assert got.cls is cls and not fakes["n1"].latched and acts(log, "close") == ["n1", "n2"]  # m3-3: the member whose release failed is closed too
    assert len(acts(log, "release:5")) == 1


def test_a_boot_change_stops_before_that_members_release():
    tool, fakes, log, _ = make(n2={"boot_now": 8})
    call(tool, "prepare", **PREP)
    got = call(tool, "release")
    assert got.cls is ResultClass.FAILED and "boot count" in got.text
    assert acts(log, "release:5") == ["n1"]  # n1 was released, n2 never
    assert call(tool, "verdict").data["verdict"] == "UNPROVEN"


def test_a_late_last_ok_is_unproven_late_start():
    tool, _, _, clock = make(n1={"advance": 60}, n2={"advance": 60})  # each release takes 60 s: T0 = t_write + 120, so T0 - 10 = 1110
    call(tool, "prepare", **PREP)
    clock.t += 5  # the release call is inside the deadline (t_write + 90)
    got = call(tool, "release")
    assert got.cls is ResultClass.FAILED and "late start" in got.text
    assert call(tool, "verdict").data["verdict"] == "UNPROVEN"


def test_one_refused_member_sends_nothing_to_anyone():
    tool, fakes, log, _ = make(n2={"precheck": "n2 has input armed by hand"})
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.REFUSED and not [w for _, w in log if w in ("put", "launch", "status", "clear")]


def test_window_short_is_refused_before_anything_is_sent():
    tool, _, log, _ = make()
    got = call(tool, "prepare", **{**PREP, "script": ["hold 200"]})
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.WINDOW_SHORT and not acts(log, "put")


def test_a_member_refused_at_launch_after_others_were_sent_to_is_failed_never_refused_and_the_earlier_apps_are_closed():
    tool, fakes, log, _ = make(n2={"launch_result": refused(Reason.BUSY, "x")})
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.FAILED and "UNPROVEN" in got.text and acts(log, "close") == ["n1"] and acts(log, "delete_run") == ["n2"]  # Q2 on the stop path
    assert "run" not in fakes["n2"].files
    assert call(tool, "release").cls is ResultClass.REFUSED  # nothing is released after a stopped prepare


def test_a_member_unknown_in_prepare_is_passed_through_and_stops_the_group():
    tool, _, log, _ = make(n1={"put_result": unknown(Reason.LINK_UNSETTLED, "lost", latch="lost")})
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.UNKNOWN and got.latch and not acts(log, "launch")


def test_over_p_closes_the_apps_and_marks_late_put(monkeypatch):
    tool, _, log, _ = make()

    class Over(_Bound):
        def __enter__(self):
            raise TimeoutError

    tool._bound = lambda s: Over(None, s)  # noqa: SLF001
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.FAILED and got.reason is Reason.DEADLINE and "late put" in got.text
    assert APP_MAY_STILL_RUN_TEXT in got.text
    assert call(tool, "verdict").data["reasons"][0] == "late put"


def test_the_mutex_is_all_or_nothing_and_names_the_busy_member():
    tool, _, log, _ = make(hold={"busy": "n2"})
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.BUSY and "n2" in got.text and not log


def test_launch_false_puts_and_launches_nothing():
    tool, _, log, _ = make()
    got = call(tool, "prepare", **PREP, launch=False)
    assert got.cls is ResultClass.OK and not acts(log, "put") and not acts(log, "launch")


def test_sock_has_no_release_and_the_host_address_goes_only_into_the_join_file():
    tool, fakes, log, clock = make()
    got = call(tool, "prepare", **{**PREP, "transport": "sock"})
    assert got.cls is ResultClass.OK and got.data["release_deadline_in_s"] is None and not acts(log, "awake")
    assert json.loads(fakes["n2"].files["run"])["peer"] == "192.0.2.5" and "peer" not in json.loads(fakes["n1"].files["run"])
    assert "192.0.2.5" not in json.dumps(got.data) + got.text
    assert call(tool, "release").cls is ResultClass.REFUSED


def test_bad_arguments_roles_and_unknown_action():
    tool, *_ = make()
    assert call(tool, "prepare", **{**PREP, "roles": {"n1": "host", "n2": "host"}}).cls is ResultClass.REFUSED
    assert call(tool, "prepare", **{**PREP, "roles": {"n1": "host"}}).cls is ResultClass.REFUSED
    assert call(tool, "prepare", **{**PREP, "minutes": 99}).cls is ResultClass.REFUSED
    assert call(tool, "prepare", **{**PREP, "gap_s": 1}).cls is ResultClass.REFUSED
    assert call(tool, "prepare", **{**PREP, "script": ["bad"]}).cls is ResultClass.REFUSED
    assert call(tool, "dance").cls is ResultClass.REFUSED
    assert call(tool, "prepare", transport="uds").cls is ResultClass.REFUSED  # a missing argument


def evidence(role, **counts):
    lines = [{"ev": "start", "gid": GID, "role": role, "tick": 1}, {"ev": "closed", "gid": GID, "role": role, "tick": 2, "over_ms": 0},
             {"ev": "summary", "gid": GID, "role": role, "tick": 3, **counts},
             {"ev": "verdict", "gid": GID, "role": role, "tick": 4, "result": "PASS", "reason": "script done"}]
    return ("\n".join(json.dumps(x) for x in lines) + "\n").encode()


def test_verdict_pass_closes_the_apps_after_reading_and_needs_the_run_to_have_ended():
    tool, fakes, log, clock = make()
    call(tool, "prepare", **PREP)
    call(tool, "release") if False else None
    assert call(tool, "verdict").reason is Reason.BUSY  # before the end
    clock.t += 400
    fakes["n1"].files[f"peer-{GID}.jsonl"] = evidence("host", recv=10, joins_seen=1, sent=0, lost=0)
    fakes["n2"].files[f"peer-{GID}.jsonl"] = evidence("join", sent=10, recv=10, lost=0)
    got = call(tool, "verdict")
    assert got.cls is ResultClass.OK and got.data["verdict"] == "PASS"
    assert "close the test app from HOME on each console before the next launch" in got.text  # LF-CLOSE: a close from here is refused
    assert log.index(("n1", f"read:peer-{GID}.jsonl")) < log.index(("n1", "close"))


def test_verdict_refuses_while_a_member_is_away_and_a_missing_file_is_unproven():
    tool, fakes, log, clock = make(n2={"away": True})
    call(tool, "prepare", **PREP)
    clock.t += 400
    got = call(tool, "verdict")
    assert got.reason is Reason.MEMBER_AWAY and not acts(log, "close")
    fakes["n2"].kw["away"] = False
    got = call(tool, "verdict")
    assert got.data["verdict"] == "UNPROVEN"


# ------------------------------------------------------------------------------------------------ MC-FIX-F3G (review MC-23-ASBUILT)
def test_m3_4_a_first_member_refused_before_anything_was_sent_stays_refused():
    tool, _, log, _ = make(n1={"put_result": refused(Reason.BUSY, "x")})
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.REFUSED and not acts(log, "launch")


def test_m3_4_an_oserror_from_a_put_runs_the_stop_sequence_and_is_failed_unproven():
    tool, fakes, log, _ = make(n2={"put_raises": PermissionError("EACCES")})
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.FAILED and "UNPROVEN" in got.text
    assert acts(log, "close") == ["n1"] and "PermissionError" in got.text
    assert APP_MAY_STILL_RUN_TEXT in got.text
    assert call(tool, "release").cls is ResultClass.REFUSED  # the sequence is UNPROVEN: nothing is released


def test_m3_4_arguments_are_bound_before_the_hold_and_a_bug_inside_an_action_is_not_a_bad_argument():
    tool, fakes, log, _ = make()
    held: list[str] = []

    @contextlib.asynccontextmanager
    async def hold(ids):
        held.append("hold")
        yield

    got = asyncio.run(tool.call("prepare", GID, hold=hold, transport="uds"))  # a missing argument
    assert got.cls is ResultClass.REFUSED and got.reason is Reason.BAD_ARGUMENT and not held and not log

    async def boom():
        raise TypeError("a bug")

    fakes["n1"].status_sample = boom
    with pytest.raises(TypeError):
        asyncio.run(tool.call("prepare", GID, hold=hold, **PREP))


def test_m3_1_t_write_is_taken_after_clear_stale():
    tool, fakes, log, clock = make(n1={"clear_advance": 25}, n2={"clear_advance": 25})
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.OK
    session = tool.sessions[GID]
    assert session.times.t_write_s == fakes["n1"].put_at == 1050.0, "the clear_stale time is counted before T0 and the deadline are fixed"


def test_m3_2_a_late_put_that_latched_the_member_is_unknown_with_the_latch(monkeypatch):
    tool, _, log, _ = make(n1={"latched_reason": "put cancelled, effect pending"})

    class Over(_Bound):
        def __enter__(self):
            raise TimeoutError

    tool._bound = lambda s: Over(None, s)  # noqa: SLF001
    got = call(tool, "prepare", **PREP)
    assert got.cls is ResultClass.UNKNOWN and got.latch == "put cancelled, effect pending"
    assert APP_MAY_STILL_RUN_TEXT in got.text
    assert call(tool, "verdict").data["reasons"][0] == "late put"


def test_m3_2_a_late_put_without_a_latch_stays_failed_deadline():
    tool, _, _, _ = make()

    class Over(_Bound):
        def __enter__(self):
            raise TimeoutError

    tool._bound = lambda s: Over(None, s)  # noqa: SLF001
    assert call(tool, "prepare", **PREP).cls is ResultClass.FAILED


def test_m3_3_a_boot_change_or_a_failed_release_closes_that_members_own_waiting_app():
    tool, fakes, log, _ = make(n1={"boot_now": 8})
    call(tool, "prepare", **PREP)
    got = call(tool, "release")
    assert got.cls is ResultClass.FAILED and sorted(acts(log, "close")) == ["n1", "n2"]


def test_the_shared_hand_sentence_is_in_the_tool_text_and_names_home():
    from threeds_mcp.server.groupslots import group_spec  # noqa: PLC0415

    flat = " ".join(group_spec().description.split())
    assert "may still run on each console: press HOME, tap Close, confirm" in flat
    assert APP_MAY_STILL_RUN_TEXT == "the test app may still run on each console: press HOME, tap Close, confirm"
