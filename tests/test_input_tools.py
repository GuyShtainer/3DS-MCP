"""Lane I tools through the real gate and registry, against the fakes (PLAN 3.4)."""

import anyio
import pytest

from tests.fakes.input_helpers import EDGES, input_harness
from tests.server_helpers import build
from threeds_mcp.input import tools as input_tools
from threeds_mcp.server.facade import ShotResult

pytestmark = pytest.mark.anyio

TOOLS = ["n3ds_press", "n3ds_sequence", "n3ds_touch", "n3ds_swipe", "n3ds_circle", "n3ds_cstick", "n3ds_home",
         "n3ds_ir_health"]  # fmt: skip


async def test_the_eight_tools_are_registered_console_tools_without_hold_or_release(isolated_env):
    h = input_harness()
    names = h.registry.names()
    for name in TOOLS:
        assert name in names
    assert not [n for n in names if "hold" in n or "release" in n.replace("n3ds_release", "")]
    listed = {t.name: t for t in (await h.mcp.list_tools())}
    for name in TOOLS:
        assert listed[name].annotations.read_only_hint is False


async def test_press_plays_one_bounded_script_ending_neutral_and_notes_the_input(isolated_env):
    h = input_harness()
    text = await h.text("n3ds_press", buttons=["A", "B"])
    assert text.startswith("OK")
    (script,) = h.rig.guard.plays
    assert script[0].buttons == ("A", "B") and script[0].ms == 120  # the calibrated default
    assert script[-1].buttons == () and script[-1].touch is None and script[-1].cpad is None
    assert h.rig.context.noted == [("A", "B")]


@pytest.mark.parametrize("buttons", [["L", "Y"], ["Y", "L", "A"], ["L", "DOWN", "SELECT"], ["SELECT", "L", "DOWN", "X"]])
async def test_press_refuses_the_configured_and_the_default_combo(isolated_env, buttons):
    h = input_harness("L+Y")
    text = await h.text("n3ds_press", buttons=buttons)
    assert text.startswith("REFUSED bad_argument") and "menu combo" in text
    assert h.rig.guard.plays == [] and h.rig.context.noted == []


async def test_combo_comes_from_console_toml(isolated_env):
    h = input_harness("R+Y", via_config=True)
    assert "menu combo" in await h.text("n3ds_press", buttons=["R", "Y"])
    assert "menu combo" in await h.text("n3ds_press", buttons=["L", "DOWN", "SELECT"])
    assert (await h.text("n3ds_press", buttons=["L", "Y"])).startswith("OK")  # not this console's combo
    assert len(h.rig.guard.plays) == 1


async def test_missing_console_toml_refuses_every_input_tool(isolated_env):
    h = input_harness()
    h.gate.lock.release()
    h2 = build(specs=input_tools.input_specs())  # default source: no console.toml
    text = await h2.text("n3ds_press", buttons=["A"])
    assert text.startswith("REFUSED bad_argument") and "combo is unknown" in text
    assert h2.rig.guard.plays == [] and h.rig.guard.plays == []


async def test_every_tool_refuses_a_combo_it_could_carry(isolated_env):
    """sequence is the only tool that takes buttons plus other fields; the rest never hold a button."""
    h = input_harness("L+Y")
    step = {"buttons": ["L", "Y"], "ms": 100}
    assert "menu combo" in await h.text("n3ds_sequence", steps=[step])
    assert "menu combo" in await h.text("n3ds_sequence", steps=[{"buttons": ["A"], "ms": 100}, {**step, "cpad": [1, 0]}])
    assert h.rig.guard.plays == []


async def test_hold_limit_and_calibration(isolated_env):
    h = input_harness()
    assert (await h.text("n3ds_press", buttons=["A"], hold_ms=120)).startswith("OK")
    for bad in (121, 200, 2000, 5, -3):
        assert (await h.text("n3ds_press", buttons=["A"], hold_ms=bad)).startswith("REFUSED bad_argument")
    assert len(h.rig.guard.plays) == 1
    h.gate.lock.release()  # one machine lock per process: hand it to the second rig
    wide = input_harness(calibration_body="[params]\npress_hold_ms = 190\n")  # the widest the file may say
    assert (await wide.text("n3ds_press", buttons=["A"], hold_ms=183)).startswith("OK")
    assert (await wide.text("n3ds_press", buttons=["A"], hold_ms=190)).startswith("REFUSED")  # 12 ticks = 200 ms
    assert (await wide.text("n3ds_press", buttons=["A"])).startswith("REFUSED")  # default hold = the cap = 190
    assert len(wide.rig.guard.plays) == 1


async def test_sequence_rules(isolated_env):
    h = input_harness()
    ok_steps = [{"buttons": ["A"], "ms": 100}, {"buttons": [], "ms": 500}, {"cpad": [0, 0.4], "ms": 1500}]  # under half: not a d-pad hold
    assert (await h.text("n3ds_sequence", steps=ok_steps)).startswith("OK")
    (script,) = h.rig.guard.plays
    assert script[-1].buttons == () and script[-1].cpad is None  # a neutral tail was added
    for bad in ([{"buttons": ["A"], "ms": 200}],                      # too long a hold
                [{"buttons": ["A"], "ms": 100}, {"buttons": ["A"], "ms": 100}],  # one 200 ms hold
                [{"buttons": ["POWER"], "ms": 100}],
                [{"buttons": ["TOUCH"], "ms": 100}],
                [{"buttons": [], "ms": 100, "touch": [3, 3]}],         # touch only via touch/swipe
                [{"buttons": [], "ms": 2001}], [{"buttons": [], "ms": 16}], [],
                [{"buttons": [], "ms": 2000}] * 6,                      # over 10 s
                [{"buttons": [], "ms": "x"}], [{"nope": 1, "ms": 100}]):
        text = await h.text("n3ds_sequence", steps=bad)
        assert text.startswith("REFUSED bad_argument"), (bad, text)
    assert len(h.rig.guard.plays) == 1


@pytest.mark.parametrize("x, y, good", [
    (0, 0, True), (319, 239, True), (0, 239, True), (319, 0, True),
    (-1, 0, False), (0, -1, False), (320, 0, False), (0, 240, False), (320, 240, False),
])
async def test_touch_edges_both_sides(isolated_env, x, y, good):
    h = input_harness()
    text = await h.text("n3ds_touch", x=x, y=y)
    assert text.startswith("OK" if good else "REFUSED bad_argument"), text
    assert len(h.rig.guard.plays) == int(good)
    if good:
        (script,) = h.rig.guard.plays
        assert script[0].touch == (x, y) and script[0].buttons == () and script[-1].touch is None
        assert h.rig.context.noted == [("TOUCH",)]


@pytest.mark.parametrize("args, good", [
    ((0, 0, 319, 239), True), ((319, 239, 0, 0), True), ((0, 0, 320, 0), False), ((0, 0, 0, 240), False),
    ((-1, 0, 5, 5), False), ((5, 5, 5, -1), False),
])
async def test_swipe_edges_and_bounds(isolated_env, args, good):
    h = input_harness()
    x0, y0, x1, y1 = args
    text = await h.text("n3ds_swipe", x0=x0, y0=y0, x1=x1, y1=y1, ms=500)
    assert text.startswith("OK" if good else "REFUSED bad_argument"), text
    assert len(h.rig.guard.plays) == int(good)


async def test_swipe_and_stick_time_bounds(isolated_env):
    h = input_harness()
    for ms, good in ((99, False), (100, True), (9800, True), (9801, False), (60000, False)):
        swipe = await h.text("n3ds_swipe", x0=0, y0=0, x1=100, y1=100, ms=ms)
        circle = await h.text("n3ds_circle", dx=0.4, dy=0.0, ms=ms)  # past half it is a <= 183 ms d-pad hold
        cstick = await h.text("n3ds_cstick", dx=0.0, dy=-1.0, ms=ms)
        for text in (swipe, circle, cstick):
            assert text.startswith("OK" if good else "REFUSED bad_argument"), (ms, text)
    for plays in h.rig.guard.plays:
        assert sum(s.ms for s in plays) <= 10_000
        assert plays[-1].buttons == () and plays[-1].touch is None and plays[-1].cpad is None
        assert plays[-1].cstick is None


@pytest.mark.parametrize("dx, dy", [(1.1, 0), (0, -1.1), (float("nan"), 0), (float("inf"), 0)])
async def test_stick_axis_bounds(isolated_env, dx, dy):
    h = input_harness()
    for tool in ("n3ds_circle", "n3ds_cstick"):
        try:
            text = await h.text(tool, dx=dx, dy=dy, ms=200)
        except Exception as exc:  # the SDK may reject a non-finite float before the tool runs
            text = f"REFUSED {exc}"
        assert text.startswith("REFUSED") or "error" in text.lower(), text
    assert h.rig.guard.plays == []


async def test_stick_moves_use_the_right_axis_and_note_directions(isolated_env):
    h = input_harness()
    await h.text("n3ds_circle", dx=0.0, dy=-1.0, ms=100)
    await h.text("n3ds_cstick", dx=1.0, dy=0.0, ms=200)
    circle, cstick = h.rig.guard.plays
    assert [s.cpad for s in circle[:-1]] == [(0.0, -1.0)] and all(s.cstick is None for s in circle)
    assert cstick[0].cstick == (1.0, 0.0) and cstick[0].cpad is None
    assert h.rig.context.noted == [("CP_DOWN",), ("CS_RIGHT",)]


async def test_home_is_press_then_release_and_there_is_no_hold_tool(isolated_env):
    h = input_harness()
    assert (await h.text("n3ds_home")).startswith("OK")
    (script,) = h.rig.guard.plays
    assert [s.buttons for s in script] == [("HOME",), ()] and script[0].ms <= 183
    assert h.rig.context.noted == [("HOME",)]
    assert (await h.text("n3ds_press", buttons=["POWER"])).startswith("REFUSED")


# ---- ir_health
def run_edges(h, line_delay=0.0, lines=b"123,40,X,down\n123,41,X,up\n"):
    async def on_play(guard, number):
        if line_delay:
            await anyio.sleep(line_delay)
        h.rig.files.files[EDGES] = h.rig.files.files.get(EDGES, b"") + lines

    h.rig.guard.on_play = on_play


async def test_ir_health_in_the_test_app_presses_an_inert_key_and_sees_the_new_line(isolated_env):
    h = input_harness()
    h.rig.context.set("test_app", "g_frame")
    h.rig.files.files[EDGES] = b"5,1,X,down\n6,2,X,up\n7,3,A,down\n"
    run_edges(h)
    text = await h.text("n3ds_ir_health")
    assert text.startswith("OK") and '"edges_before": 1' in text and '"edges_after": 2' in text
    (script,) = h.rig.guard.plays
    assert script[0].buttons == ("X",) and script[-1].buttons == ()
    assert h.rig.screens.calls == []


async def test_ir_health_waits_for_the_one_second_flush_then_gives_up(isolated_env, monkeypatch):
    monkeypatch.setattr(input_tools, "IR_HEALTH_POLL_S", 0.01)
    monkeypatch.setattr(input_tools, "IR_HEALTH_WAIT_S", 0.3)
    h = input_harness()
    h.rig.context.set("test_app", "g_frame")
    h.rig.files.files[EDGES] = b""

    async def late_flush():
        await anyio.sleep(0.1)
        h.rig.files.files[EDGES] = b"9,9,X,down\n"

    async with anyio.create_task_group() as tg:
        tg.start_soon(late_flush)
        assert (await h.text("n3ds_ir_health")).startswith("OK")
    h.gate.lock.release()
    h2 = input_harness()  # no edge ever appears (other keys, a half line, a missing file)
    h2.rig.context.set("test_app", "g_frame")
    h2.rig.files.files[EDGES] = b"9,9,A,down\n9,9,X,dow"
    text = await h2.text("n3ds_ir_health")
    assert text.startswith("FAILED play_failed") and "input is not arriving" in text
    assert len(h2.rig.guard.plays) == 1


async def test_ir_health_without_a_context_is_refused_and_elsewhere_takes_a_shot(isolated_env):
    h = input_harness()
    text = await h.text("n3ds_ir_health")
    assert text.startswith("REFUSED context_unknown") and h.rig.screens.calls == [] and h.rig.guard.plays == []
    h.rig.context.set("home", "confirm")
    assert (await h.text("n3ds_ir_health")).startswith("OK")
    assert h.rig.screens.calls == [("top", False)] and h.rig.guard.plays == []  # no key pressed outside the test app
    h.rig.screens.results.append(ShotResult("missed", note="no hit"))
    assert (await h.text("n3ds_ir_health")).startswith("FAILED play_failed")


async def test_ir_health_in_the_test_app_without_an_edge_log_is_refused(isolated_env):
    h = input_harness()
    h.rig.context.set("test_app", "g_frame")
    h.rig.manifests._by_name.clear()
    assert (await h.text("n3ds_ir_health")).startswith("REFUSED bad_argument") and h.rig.guard.plays == []


# ---- failure rows
async def test_guard_killed_mid_press_sends_direct_neutral_and_latch_pending(isolated_env):
    h = input_harness()
    h.rig.guard.lose_next_play = True
    text = await h.text("n3ds_press", buttons=["A"])
    assert "UNKNOWN guard_lost" in text and text.startswith("LATCH SET")
    assert h.rig.neutral_calls == [3] and len(h.rig.guard.pending) == 1
    assert "guard lost during n3ds_press" in h.rig.guard.pending[0]
    assert h.rig.context.noted == [("A",)]  # the input may have left: the context hears of it


async def test_cancel_mid_press_aborts_at_once(isolated_env):
    h = input_harness()
    h.rig.guard.hang = anyio.Event()
    async with anyio.create_task_group() as tg:
        async def run():
            await h.call("n3ds_press", buttons=["A"])

        tg.start_soon(run)
        while not h.rig.guard.plays:
            await anyio.sleep(0.005)
        tg.cancel_scope.cancel()
    assert h.rig.guard.aborts == 1 and h.rig.guard.sockets_closed == 1  # socket closed, abort sent, no waiting
    assert h.rig.context.noted == [("A",)]


async def test_refusals_before_the_play_do_not_touch_the_context(isolated_env):
    h = input_harness()
    h.rig.guard.reachable = False
    assert (await h.text("n3ds_press", buttons=["A"])).startswith("REFUSED guard_unreachable")
    assert h.rig.context.noted == [] and h.rig.guard.plays == []


async def test_lease_must_cover_the_script_plus_two_seconds(isolated_env):
    h = input_harness()
    h.rig.guard.lease_s = 1.0
    assert (await h.text("n3ds_swipe", x0=0, y0=0, x1=5, y1=5, ms=9000)).startswith("REFUSED lease_short")
    assert h.rig.guard.plays == []
    h.rig.guard.lease_s = 9000 / 1000 + 100 / 1000 + 2.0 + 2.0 + 2.2  # script + margin + lease margin + tail/gap slack
    assert (await h.text("n3ds_swipe", x0=0, y0=0, x1=5, y1=5, ms=9000)).startswith("OK")


async def test_I1_full_circle_pad_deflection_is_held_like_the_dpad(isolated_env):
    h = input_harness()
    text = await h.text("n3ds_circle", dx=1.0, dy=0.0, ms=3000)
    assert text.startswith("REFUSED bad_argument") and "RIGHT would be held" in text and h.rig.guard.plays == []


async def test_I4_every_duration_tool_budgets_the_real_play_time(isolated_env):
    from threeds_mcp.script import ticks_for

    specs = {s.name: s for s in input_tools.input_specs()}
    worst = {"steps": [{"buttons": [], "ms": 17}] * 300}  # 600 ticks = 10 s although sum(ms) = 5.1 s
    budget = specs["n3ds_sequence"].budget_for(worst)
    assert budget.deadline_s == pytest.approx(10.0 + 2.0) and budget.lease_required_s == pytest.approx(14.0)
    assert input_tools.play_budget([17] * 300) == budget
    # a non-neutral last step gets the 100 ms tail the tool appends (6 ticks)
    tail = specs["n3ds_sequence"].budget_for({"steps": [{"buttons": ["A"], "ms": 17}]})
    assert tail.deadline_s == pytest.approx((ticks_for(17) + 6) / 60 + 2.0)
    for ms in (100, 1234, 9800):
        sw = specs["n3ds_swipe"].budget_for({"ms": ms})
        ci = specs["n3ds_circle"].budget_for({"ms": ms})
        assert sw.deadline_s >= ms / 1000 + 2.0 and ci.deadline_s >= ms / 1000 + 0.1 + 2.0
        assert sw.lease_required_s == pytest.approx(sw.deadline_s + 2.0)
    # garbage arguments never raise (the body refuses them)
    assert specs["n3ds_sequence"].budget_for({"steps": "x"}).deadline_s > 0


# ---- I5 / I6
def _app(h, before: bytes | None = b"5,1,X,down\n6,2,A,down\n"):
    h.rig.context.set("test_app", "g_frame")
    if before is not None:
        h.rig.files.files[EDGES] = before


async def test_I5_no_test_app_manifest_is_refused_with_a_fixed_reason(isolated_env):
    from threeds_mcp.server.facade import Manifest

    h = input_harness()
    _app(h)
    h.rig.manifests._by_name = {"x": Manifest("x", "0004000000000001", "OTHERAPP", logs=("sdmc:/o/edges.csv",))}
    text = await h.text("n3ds_ir_health")
    assert text.startswith("REFUSED bad_argument") and "no test-app manifest is loaded" in text and h.rig.guard.plays == []
    h.rig.manifests._by_name = {"t": Manifest("t", "0004000000000002", "0MCPTEST", logs=(EDGES,))}  # right name, wrong title ID
    assert "no test-app manifest" in await h.text("n3ds_ir_health")


async def test_I6_missing_log_before_the_press_fails_and_presses_nothing(isolated_env):
    h = input_harness()
    _app(h, None)
    text = await h.text("n3ds_ir_health")
    assert text.startswith("FAILED play_failed") and "missing or unreadable before the press" in text
    assert h.rig.guard.plays == []


@pytest.mark.parametrize("before, after, reason", [
    (b"5,1,X,down\n6,2,X,up\n", b"5,1,X,down\n", "shrank or was replaced"),                     # shrunk
    (b"5,1,X,down\n6,2,X,up\n", b"1,1,A,down\n2,2,A,up\n9,9,X,down\n", "shrank or was replaced"),  # replaced, longer
    (b"5,1,X,down\n", b"5,1,X,down\n7,3,X,down\n8,4,X,down\n", "more than one new"),           # two new lines
    (b"5,1,X,down\n", b"5,1,X,down\n7,3,A,down\n", "input is not arriving"),                    # grew, no X
    (b"5,1,X,down\n", b"5,1,X,down\n7,3,X,dow", "input is not arriving"),                       # half line
])
async def test_I6_strict_proof(isolated_env, monkeypatch, before, after, reason):
    monkeypatch.setattr(input_tools, "IR_HEALTH_POLL_S", 0.01)
    monkeypatch.setattr(input_tools, "IR_HEALTH_WAIT_S", 0.1)
    h = input_harness()
    _app(h, before)

    async def on_play(guard, number):
        h.rig.files.files[EDGES] = after

    h.rig.guard.on_play = on_play
    text = await h.text("n3ds_ir_health")
    assert text.startswith("FAILED play_failed") and reason in text, text


async def test_I6_an_old_x_line_and_a_completed_half_line_are_judged_on_the_new_bytes_only(isolated_env):
    h = input_harness()
    _app(h, b"5,1,X,down\n6,2,X,do")  # an X,down already there and a half line at the end

    async def on_play(guard, number):
        h.rig.files.files[EDGES] += b"wn\n7,3,X,up\n"

    h.rig.guard.on_play = on_play
    text = await h.text("n3ds_ir_health")
    assert text.startswith("OK") and '"edges_before": 1' in text and '"edges_after": 2' in text
