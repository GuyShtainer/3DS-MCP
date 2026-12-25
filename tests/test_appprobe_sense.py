"""ABI 1.5 (mcp-356): lid, sleep and headset through ``n3ds_probe_override``, against the fake app on virtual time."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.test_appprobe_service import Rig, classify
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe.tools import build_probe_tools
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

TAG = "inputs overridden"
NOTE = "the app was told; the console did not sleep"


def sent(rig: Rig) -> list[tuple[int, int]]:
    return [(c, a) for c, a, _ in rig.app.commands]


async def test_sense_alone_sends_cmd_14_tags_the_run_and_clear_ends_it() -> None:
    rig = Rig(minor=5)
    data = await rig.service.override("testapp", rig.effect(), {"lid": "sleep", "lid_seconds": 10})
    assert sent(rig) == [(14, 0x0A02)]
    assert data["active_mask"] == 0x100 and data["note"] == NOTE and data["tags"] == [TAG]
    assert rig.service.overrides_left() == ["testapp"]
    counters = await rig.service.counters("testapp", rig.effect())
    assert counters["overrides_active"] == 0x100
    await rig.service.override_clear("testapp", rig.effect())
    assert rig.service.overrides_left() == []


async def test_old_and_new_keys_go_as_cmd_6_then_cmd_14() -> None:
    rig = Rig(minor=5)
    data = await rig.service.override("testapp", rig.effect(), {"slider": 50, "headset": "in"})
    assert [c for c, _ in sent(rig)] == [6, 14] and data["active_mask"] == 0x204 and data["overrides"] == ["headset", "slider"]
    assert rig.app.commands[0][2] == rq.encode_override_fields({"slider": 50})


async def test_old_keys_alone_get_no_note() -> None:
    rig = Rig(minor=5)
    data = await rig.service.override("testapp", rig.effect(), {"slider": 50})
    assert [c for c, _ in sent(rig)] == [6] and "note" not in data


@pytest.mark.parametrize("values", [{"lid": "sleep"}, {"slider": 5, "headset": "in"}])
async def test_an_app_at_minor_4_is_refused_probe_abi_and_nothing_is_sent(values) -> None:
    rig = Rig(minor=4)
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), values))
    assert (kind, reason) == ("REFUSED", Reason.PROBE_ABI)
    assert rig.app.commands == [] and [c for _, _, c in rig.app.accepted] == [0]


async def test_seconds_121_are_refused_bad_argument_with_zero_packets() -> None:
    rig = Rig(minor=5)
    kind, reason, _ = await classify(rig, rig.service.override("testapp", rig.effect(), {"lid": "sleep", "lid_seconds": 121}))
    assert (kind, reason) == ("REFUSED", Reason.BAD_ARGUMENT)
    assert rig.writes() == []


async def test_the_second_half_failing_names_the_part_that_is_on() -> None:
    rig = Rig(minor=5)
    rig.app.sense_status = 1  # UNSUPPORTED: built without MCPPROBE_SENSES
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"slider": 50, "lid": "closed"}))
    assert (kind, reason) == ("FAILED", Reason.PROBE_ABI)
    assert "The first part IS on: slider (active_mask" in exc.text and "the lid part has no OK answer" in exc.text
    assert exc.data["tags"] == [TAG]


async def test_sense_alone_unsupported_says_why_and_claims_no_part() -> None:
    rig = Rig(minor=5)
    rig.app.sense_status = 1
    kind, reason, exc = await classify(rig, rig.service.override("testapp", rig.effect(), {"lid": "sleep"}))
    assert (kind, reason) == ("FAILED", Reason.PROBE_ABI)
    assert "MCPPROBE_SENSES" in exc.text and "first part" not in exc.text


def test_two_halves_are_priced_as_two_requests() -> None:
    rig = Rig(minor=5)
    specs = {s.name: s for s in build_probe_tools(SimpleNamespace(calibration=rig.cal), rig.service)[0]}
    budget = specs["n3ds_probe_override"].budget
    one, two = budget({"values": {"slider": 5}}), budget({"values": {"slider": 5, "lid": "open"}})
    assert two.deadline_s == pytest.approx(2 * one.deadline_s) and budget({"values": {"lid": "open"}}).deadline_s == one.deadline_s
