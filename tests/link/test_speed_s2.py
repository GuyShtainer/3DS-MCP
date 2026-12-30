"""SPEED-PLAN S2: a look that proves it is new. The look clock on made record lists and a made clock (T7, T8), then its two
ends: a press notes its send times and STATUS the anchor, and ``n3ds_screen`` says the word over ``fakeconsole``'s stream."""

import json
from types import SimpleNamespace

import pytest

from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.link.test_speed_s1 import press, scripted  # noqa: F401 - fixture
from tests.link.test_stream import wait_until
from tests.link.test_stream_views import rig  # noqa: F401 - fixture
from threeds_mcp.link.frames import TICKS_PER_SECOND
from threeds_mcp.link.stream import StreamRecord
from threeds_mcp.screens import lookclock
from threeds_mcp.screens.lookclock import CHANGED, MOVING, UNCHANGED, UNPROVEN, LookClock, judge

pytestmark = pytest.mark.anyio
S, E = 100.0, 100.2  # the press: its first and last step sent, Mac seconds


def tick(mac_s: float) -> int:
    return round((mac_s - 90.0) * TICKS_PER_SECOND)


def real(seq: int, at: float, jpeg: bytes) -> StreamRecord:
    return StreamRecord(seq, "real", 0, at, headers=(SimpleNamespace(screen=0, tick=tick(at)),), jpegs=(jpeg,))


def same(seq: int, at: float, ref: int = 1) -> StreamRecord:
    return StreamRecord(seq, "same", 0, at, ref_seq=ref, tick=tick(at))


def pressed(anchored: bool = True) -> LookClock:
    clock = LookClock()
    clock.note_press([E, S])
    if anchored:
        clock.note_anchor(0, 90.0, 0.01, 7)
    return clock


def word(records, now, *, quiet=0.0, first=None, clock=None):
    newest = [r for r in records if r.kind == "real"]
    return judge(clock or pressed(), records, {"top": newest[-1]} if newest else {}, first, ("top",), now, quiet)


OLD = real(1, 99.5, b"a")


def test_the_four_words():
    """T7. Red when a picture from before S counts, when E is used for S, or when one "same" record is enough."""
    changed = [OLD, real(2, 100.1, b"b")]  # after S and before E: a menu may react while the button is held
    assert word(changed, 100.3, quiet=0.1) is None  # something newer may still come
    assert word(changed, 100.4, quiet=0.2) == CHANGED
    assert word(changed, 100.7, quiet=0.05) == MOVING
    still = [OLD, same(2, 101.0), same(3, 101.5)]
    assert word(still, 101.6) == UNCHANGED
    early = [OLD, same(2, 100.5), same(3, 101.0)]  # the record before the newest is not later than E + 0.4
    assert word(early, 101.0) is None and word(early, 101.2) == UNPROVEN
    assert word([OLD, same(2, 101.0)], 101.0) is None and word([OLD, same(2, 101.0)], 101.3) == UNPROVEN
    before = [real(1, 99.5, b"a"), real(2, 99.9, b"b")]
    assert word(before, 100.3, quiet=0.4) is None and word(before, 101.3, quiet=1.4) == UNPROVEN
    started_late = [real(1, 100.6, b"a"), same(2, 101.0), same(3, 101.5)]  # the stream's first picture is no change
    assert word(started_late, 101.6, quiet=1.0, first=1) == UNPROVEN
    assert word([OLD, real(2, 100.1, b"a"), same(3, 101.0, 2), same(4, 101.5, 2)], 101.6) == UNCHANGED  # sent again, byte equal


def test_no_anchor_or_another_boot_proves_nothing():
    """T8. Red when a tick is compared with no anchor of this boot."""
    changed = [OLD, real(2, 100.1, b"b")]
    assert word(changed, 100.3, clock=pressed(anchored=False)) is None
    assert word(changed, 100.7, quiet=0.6, clock=pressed(anchored=False)) == UNPROVEN
    clock = pressed()
    clock.saw_boot(7)
    assert word(changed, 100.7, quiet=0.6, clock=clock) == CHANGED
    clock.saw_boot(8)
    assert word(changed, 100.7, quiet=0.6, clock=clock) == UNPROVEN


async def test_a_press_notes_its_send_times_and_the_anchor(scripted):  # noqa: F811
    """Red when the press or the STATUS does not reach the look clock."""
    _console, home = scripted()
    assert (await press(home)).startswith("OK")
    context = home.gate.console.context
    clock = lookclock.look_clock(context)
    assert clock.press is not None and clock.press[0] <= clock.press[1]
    assert clock.anchor is not None and clock.anchor.asked <= clock.press[0]  # the proof's STATUS comes before the send
    assert clock.mark == lookclock.inputs_seen(context)


async def test_the_live_screen_says_the_word_only_when_the_proof_is_on(rig, monkeypatch):  # noqa: F811
    """Red when the constant off still changes the answer, or a picture older than the press is called changed."""
    r = rig("--stream", "--stream-still", "3")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    assert wait_until(lambda: r.hub.session.counts["real"] >= 2 and r.hub.session.counts["same"] >= 1)
    r.rig.clock.advance(5.0)
    now, context = r.rig.clock.mono(), r.rig.screens.context
    clock = lookclock.look_clock(context)
    clock.note_press([now - 2.0], lookclock.inputs_seen(context))
    clock.note_anchor(-(10**15), now - 3.0, 0.0, 7)  # every picture is after the press
    assert lookclock.PROOF_ON is False and "since_press" not in await r.text("n3ds_screen")
    monkeypatch.setattr(lookclock, "PROOF_ON", True)
    assert f'"since_press": "{CHANGED}"' in await r.text("n3ds_screen")
    clock.drop_anchor()
    clock.note_anchor(10**15, now - 3.0, 0.0, 7)  # every picture is before the press
    assert f'"since_press": "{UNPROVEN}"' in await r.text("n3ds_screen")
    clock.note_press([now - 2.0], -1)  # input went out since, by a way that notes no times
    clock.drop_anchor()
    clock.note_anchor(-(10**15), now - 3.0, 0.0, 7)
    assert f'"since_press": "{UNPROVEN}"' in await r.text("n3ds_screen")


async def test_a_mac_that_tries_the_proof_gets_the_word_and_a_note_of_the_clocks(rig, monkeypatch, tmp_path):  # noqa: F811
    """Red when the trial file does not switch the proof on, or its line lacks how late the records came."""
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(tmp_path))
    r = rig("--stream", "--stream-still", "3")
    assert (await r.text("n3ds_stream_start")).startswith("OK")
    assert wait_until(lambda: r.hub.session.counts["real"] >= 2 and r.hub.session.counts["same"] >= 1)
    r.rig.clock.advance(5.0)
    now, context = r.rig.clock.mono(), r.rig.screens.context
    clock = lookclock.look_clock(context)
    clock.note_press([now - 2.0], lookclock.inputs_seen(context))
    clock.note_anchor(-(10**15), now - 3.0, 0.0, 7)
    assert "since_press" not in await r.text("n3ds_screen") and not (tmp_path / lookclock.TRIAL_NOTES).exists()
    (tmp_path / lookclock.TRIAL).touch()
    assert f'"since_press": "{CHANGED}"' in await r.text("n3ds_screen")
    line = json.loads((tmp_path / lookclock.TRIAL_NOTES).read_text().splitlines()[0])
    assert line["word"] == CHANGED and line["records"] and {"kind", "late_ms", "after_press_ms"} <= set(line["records"][0])
