"""S1-3: the right eye on every route, the neutral step before DISARM, and the shot driver's levers, sendtest and burst
against the fake console. The levers, sendtest and burst tests need S1-1's SELFTEST 6 to 9 in the fake; they skip with a
reason while the fake answers those commands with an error."""

import importlib.util
import sys
from pathlib import Path

import pytest

from tests.fakes.screens import make_screen_rig
from threeds_mcp.config import state_dir
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.screens.tools import RIGHT_EYE_MAY_EXIST

pytestmark = pytest.mark.anyio

TOOL = Path(__file__).resolve().parents[2] / "tools" / "rosalina_shots.py"
_spec = importlib.util.spec_from_file_location("rosalina_shots_tool_s13", TOOL)
assert _spec is not None and _spec.loader is not None
shots = importlib.util.module_from_spec(_spec)
sys.modules["rosalina_shots_tool_s13"] = shots
_spec.loader.exec_module(shots)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def target_for(monkeypatch, port: int) -> None:
    monkeypatch.setattr(link, "default_link_target", lambda: link.LinkTarget("127.0.0.1", bytes(range(32)), port))


def spy_masks(monkeypatch) -> list[int]:
    seen: list[int] = []
    real = link.LinkClient.shot

    def shot(self, screens=3, **kw):
        seen.append(screens)
        return real(self, screens, **kw)

    monkeypatch.setattr(link.LinkClient, "shot", shot)
    return seen


# ---- the right eye on the link route ------------------------------------------------------------------------------
async def test_link_3d_default_asks_no_right_eye_and_says_one_may_exist(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    masks = spy_masks(monkeypatch)
    target_for(monkeypatch, fake("--fmt", "2", "--top-3d").port)
    text = await rig.text("n3ds_screenshot", which="both", route="link")
    assert text.startswith("OK"), text
    assert masks == [3]  # bit 2 (the right eye) is not set by default
    assert RIGHT_EYE_MAY_EXIST in text and '"right_eye_sent": false' in text and '"right_eye_may_exist": true' in text
    assert '"slider_up": false' in text  # the old key is still there until M10
    assert "top_right" not in text.split('"paths"')[1].split("}")[0]


async def test_link_3d_asked_sets_bit_2_and_sends_both_eyes(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    masks = spy_masks(monkeypatch)
    target_for(monkeypatch, fake("--fmt", "2", "--top-3d").port)
    text = await rig.text("n3ds_screenshot", which="both", right_eye=True, route="link")
    assert text.startswith("OK"), text
    assert masks == [7]
    assert '"right_eye_sent": true' in text and '"slider_up": true' in text
    assert "may exist" not in text and "top_right" in text


async def test_link_2d_default_never_says_may_exist(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2").port)
    text = await rig.text("n3ds_screenshot", which="both", route="link")
    assert text.startswith("OK") and "may exist" not in text and '"right_eye_sent": false' in text


async def test_link_2d_asked_reports_no_separate_buffer(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2").port)
    text = await rig.text("n3ds_screenshot", which="top", right_eye=True, route="link")
    assert text.startswith("OK"), text
    assert "the console reported no separate right-eye buffer" in text and "slider is down" not in text
    assert '"right_eye_sent": false' in text


async def test_link_bottom_only_3d_top_says_nothing(fake, monkeypatch, isolated_env):
    rig = make_screen_rig(state_dir())
    target_for(monkeypatch, fake("--fmt", "2", "--top-3d").port)
    text = await rig.text("n3ds_screenshot", which="bottom", route="link")
    assert text.startswith("OK") and "may exist" not in text


# ---- the right eye on the stock route -----------------------------------------------------------------------------
async def test_stock_route_default_off_and_explicit_true(isolated_env):
    rig = make_screen_rig(state_dir(), slider_up=True)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    default = await rig.text("n3ds_screenshot", which="top", route="stock")
    assert default.startswith("OK"), default
    assert '"right_eye_sent": false' in default and RIGHT_EYE_MAY_EXIST in default
    asked = await rig.text("n3ds_screenshot", which="top", right_eye=True, route="stock")
    assert asked.startswith("OK"), asked
    assert '"right_eye_sent": true' in asked and '"slider_up": true' in asked


async def test_stock_route_slider_down_asked_sends_none(isolated_env):
    rig = make_screen_rig(state_dir(), slider_up=False)
    assert (await rig.text("n3ds_context", name="test_app")).startswith("OK")
    text = await rig.text("n3ds_screenshot", which="top", right_eye=True, route="stock")
    assert text.startswith("OK") and '"right_eye_sent": false' in text and "may exist" not in text  # slider down: none exists


# ---- the neutral step before DISARM, on the real client against the fake -----------------------------------------------
def test_disarm_of_input_runs_the_neutral_step_first(fake):
    calls: list[str] = []
    console = fake("--arm")
    target = link.LinkTarget("127.0.0.1", bytes(range(32)), console.port)
    lk = link.Link(target, neutral_step=lambda: calls.append("neutral"))
    try:
        assert lk.arm(1).kind.name in ("OK", "FAILED", "UNKNOWN") and calls == []  # ARM never runs it
        lk.arm(2, disarm=True)  # the debugger alone: no input stop
        assert calls == []
        lk.arm(1, disarm=True)
        assert calls == ["neutral"]
    finally:
        lk.close()


def test_a_failing_neutral_step_does_not_keep_the_disarm_from_going(fake):
    def boom() -> None:
        raise OSError("no route")

    console = fake("--arm")
    lk = link.Link(link.LinkTarget("127.0.0.1", bytes(range(32)), console.port), neutral_step=boom)
    try:
        assert lk.arm(1, disarm=True) is not None  # returned a Settled instead of raising
    finally:
        lk.close()


# ---- the driver against the fake: needs S1-1's SELFTEST 6 to 9 ------------------------------------------------------
def require_selftest(port: int) -> None:
    try:
        with link.LinkClient("127.0.0.1", port, bytes(range(32)), io_timeout=5.0) as c:
            c.selftest_small(frames.SELFTEST_LEVERS, 0)
    except link.LinkError as exc:
        pytest.skip(f"the fake console has no SELFTEST 6 to 9 yet (S1-1 is not merged): {exc}")


def connectors(port: int):
    def make(role: int):
        return lambda: link.LinkClient("127.0.0.1", port, bytes(range(32)), role=role, io_timeout=30.0)

    return make(frames.ROLE_CONTROL), make(frames.ROLE_BULK)


def test_driver_levers_run_writes_the_ladder_row_against_the_fake(fake, tmp_path, capsys):
    console = fake("--fmt", "2")
    require_selftest(console.port)
    control, bulk = connectors(console.port)
    out = tmp_path / "o"
    code = shots.main(["shots", "3", "--out", str(out), "--levers", "5", "--sendtest", "65536", "--timing", "--label", "s2-off-1"],
                      connect=control, connect_bulk=bulk)
    text = capsys.readouterr().out
    assert code in (0, 1) and "levers: mask 5 set" in text and "sendtest:" in text
    assert (out / "levers.csv").read_text().splitlines()[0].startswith("label,mask,shots_ok")
    assert len((out / "timing-s2-off-1.csv").read_text().splitlines()) == 4


def test_driver_burst_prints_press_nothing_then_burst_sent(fake, tmp_path, capsys):
    console = fake("--fmt", "1")
    require_selftest(console.port)
    control, bulk = connectors(console.port)
    shots.main(["shots", "0", "--out", str(tmp_path), "--burst", "4"], connect=control, connect_bulk=bulk)
    text = capsys.readouterr().out
    assert text.index("press nothing until the burst is sent") < text.index("burst sent")


def test_driver_jpeg_at_every_quality_and_scale_2_against_the_fake(fake, tmp_path, capsys):
    """F1: the driver takes the JPEG SHOT at each quality (and scale 2 once); the CSV names format, quality, scale and each
    screen's header length, which is the real JPEG length, and TOO_BIG is a failed row with no step-down."""
    import csv

    console = fake("--fmt", "2", "--jpeg")
    control, _bulk = connectors(console.port)
    worked = 0
    for quality in range(4):
        out = tmp_path / f"q{quality}"
        shots.main(["shots", "1", "--out", str(out), "--format", "jpeg", "--quality", str(quality), "--timing"], connect=control)
        rows = list(csv.DictReader((out / "timing.csv").read_text().splitlines()))
        assert len(rows) == 1, rows
        assert (rows[0]["format"], rows[0]["quality"], rows[0]["scale"]) == ("jpeg", str(quality), "1")
        text = capsys.readouterr().out
        assert f"format=jpeg quality={quality} scale=1" in text
        if rows[0]["error"]:  # the best quality may not fit the 65,512-byte cap: a printed TOO_BIG, not a retry
            assert "TOO_BIG" in rows[0]["error"] and rows[0]["header_lens"] == ""
            continue
        worked += 1
        lens = dict(part.split(":") for part in rows[0]["header_lens"].split("|"))
        assert set(lens) == {"top", "bottom"} and all(1 <= int(v) <= 65512 for v in lens.values())
    assert worked >= 1
    out = tmp_path / "half"
    shots.main(["shots", "1", "--out", str(out), "--format", "jpeg", "--quality", "1", "--scale", "2", "--timing"], connect=control)
    row = next(csv.DictReader((out / "timing.csv").read_text().splitlines()))
    assert (row["format"], row["quality"], row["scale"], row["error"]) == ("jpeg", "1", "2", "")
    capsys.readouterr()
    small = fake("--fmt", "2", "--jpeg", "--jpeg-cap", "300")
    out = tmp_path / "big"
    shots.main(["shots", "1", "--out", str(out), "--format", "jpeg", "--quality", "3", "--timing"], connect=connectors(small.port)[0])
    text = capsys.readouterr().out
    row = next(csv.DictReader((out / "timing.csv").read_text().splitlines()))
    assert "TOO_BIG" in text and "TOO_BIG" in row["error"] and row["quality"] == "3"


def _selftest_scenario(payload: bytes, *, digest: bytes | None = None, total: int | None = None, err: bool = False):
    import hashlib as _h

    from tests.link.test_rules import Script

    def scenario(s: Script) -> None:
        s.read_frame()
        if err:
            s.send(frames.T_ERR, frames.encode_err(1, 0))
            return
        s.send(frames.T_OK, b"")
        s.send(frames.T_DATA, payload)
        d = _h.sha256(payload).digest() if digest is None else digest
        n = len(payload) if total is None else total
        s.send(frames.T_END, n.to_bytes(8, "little") + d, frames.END_FLAG_HASH)

    return scenario


def _selftest(scenario):
    from tests.link.test_rules import KEY, Script

    script = Script(scenario)
    with link.LinkClient("127.0.0.1", script.port, KEY, io_timeout=3.0) as c:
        return c.selftest_small(frames.SELFTEST_TIMING, 0, read_data=True)


def test_selftest_small_reads_data_and_checks_the_hash():
    reply = _selftest(_selftest_scenario(b"timing-record"))
    assert reply.body == b"timing-record" and reply.authenticated


@pytest.mark.parametrize("kw", [{"digest": bytes(32)}, {"total": 3}])
def test_selftest_small_mismatch_is_a_protocol_violation(kw):
    with pytest.raises(link.LinkProtocolError):
        _selftest(_selftest_scenario(b"abcdef", **kw))


def test_selftest_small_err_raises_console_error():
    with pytest.raises(link.ConsoleError):
        _selftest(_selftest_scenario(b"", err=True))


def test_driver_lossless_beside_raw_is_equal_and_a_mismatch_exits_nonzero(fake, tmp_path, capsys, monkeypatch):
    """S2-1 fix S5: --format lossless sends format byte 2, --beside-raw takes a raw shot after each and compares the pixels."""
    asked: list[int] = []
    real = link.LinkClient.shot

    def spy(self, screens=3, *, fmt=0, **kw):
        asked.append(fmt)
        return real(self, screens, fmt=fmt, **kw)

    monkeypatch.setattr(link.LinkClient, "shot", spy)
    console = fake("--fmt", "2", "--lossless")
    control, _bulk = connectors(console.port)
    code = shots.main(["shots", "2", "--out", str(tmp_path / "ok"), "--format", "lossless", "--beside-raw"], connect=control)
    text = capsys.readouterr().out
    assert asked == [2, 0, 2, 0]
    assert text.count("beside raw: EQUAL") == 2 and "ratio=" in text and "PASS H1c-16" in text
    assert code == 0
    # a raw shot whose pixels differ from the lossless one: the run fails
    flip = {"n": 0}

    def drift(self, screens=3, *, fmt=0, **kw):
        got = real(self, screens, fmt=fmt, **kw)
        if fmt == 0:
            flip["n"] += 1
            top = got.pixels["top"]
            got.pixels["top"] = type(top)(top.width, top.height, bytes([top.rgb[0] ^ 1]) + top.rgb[1:])
        return got

    monkeypatch.setattr(link.LinkClient, "shot", drift)
    code = shots.main(["shots", "1", "--out", str(tmp_path / "bad"), "--format", "lossless", "--beside-raw"], connect=control)
    text = capsys.readouterr().out
    assert code == 1 and "MISMATCH" in text and "FAIL H1c-16" in text
    with pytest.raises(SystemExit):
        shots.main(["shots", "1", "--beside-raw"], connect=control)  # needs --format lossless


def test_driver_beside_raw_exit_code_is_the_h1c16_verdict_alone(fake, tmp_path, capsys, monkeypatch):
    """S2-1 fix 2 NS1: a correct run exits 0 even when H1a-2's rule fails (here a median limit nothing can meet, as a strip run
    or a slow one would); a failed lossless shot gives FAIL H1c-16 and exit 1."""
    console = fake("--fmt", "2", "--lossless")
    control, _bulk = connectors(console.port)
    monkeypatch.setattr(shots, "MEDIAN_LIMIT_MS", 0.0)
    code = shots.main(["shots", "2", "--out", str(tmp_path / "ok"), "--format", "lossless", "--beside-raw"], connect=control)
    text = capsys.readouterr().out
    assert "FAIL H1a-2" in text and "PASS H1c-16" in text and code == 0
    real = link.LinkClient.shot

    def broken(self, screens=3, *, fmt=0, **kw):
        if fmt == 2:
            raise link.LinkProtocolError("lossless strip is malformed")
        return real(self, screens, fmt=fmt, **kw)

    monkeypatch.setattr(link.LinkClient, "shot", broken)
    code = shots.main(["shots", "2", "--out", str(tmp_path / "bad"), "--format", "lossless", "--beside-raw"], connect=control)
    text = capsys.readouterr().out
    assert "FAIL H1c-16" in text and "2 of 2" in text and code == 1
