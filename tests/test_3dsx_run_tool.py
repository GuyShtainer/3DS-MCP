"""``n3ds_3dsx_run`` end to end with fakes: order of the checks, the reasons, and that nothing is sent before the scan."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.elfgen import elf
from tests.fakes.netloader import FakeNetloader
from tests.test_c10_scan import Guard, Log, git_ok, make_repo
from threeds_mcp.install.hbtools import build_hb_tools
from threeds_mcp.server.results import Reason, ResultClass, Unknown

pytestmark = pytest.mark.anyio


class Probe:
    def __init__(self, *states):
        self.states, self.pressed = list(states), 0

    async def state(self, session):
        return self.states.pop(0) if len(self.states) > 1 else self.states[0]

    async def press_y(self, session):
        self.pressed += 1
        return True


def rig(tmp_path: Path, *, services=(), probe=None, guard=None, port=1, host="127.0.0.1"):
    binary = make_repo(tmp_path, image=elf(services=services))
    manifests = SimpleNamespace(names=lambda: ["demo"], get=lambda n: SimpleNamespace(repo=str(tmp_path)))
    console = SimpleNamespace(manifests=manifests)
    session = SimpleNamespace(console=SimpleNamespace(guard=guard), marks=[], mark_effect_pending=lambda t: session.marks.append(t),
                              clear_effect_pending=lambda: session.marks.clear())
    log = Log()
    spec = build_hb_tools(console, probe=probe or Probe("netloader"), host_of=lambda: host, log=log, config_base=lambda: tmp_path, port=port, git=git_ok)[0]
    return spec, session, binary, log


async def test_a_clean_build_is_sent_and_started(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary), ["x"], route="3dslink")
    fake.thread.join(5)
    assert result.cls is ResultClass.OK and fake.file == b"3dsx-bytes" and fake.args[-1] == "x"


def untouched(fake: FakeNetloader) -> bool:
    """True when nothing ever connected to the fake loader (it counts a connection when it accepts one)."""
    fake.thread.join(0.3)
    fake.close()
    fake.thread.join(2)
    return fake.connections == 0


async def test_hbldr_is_not_built_and_opens_no_socket(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary))
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.NOT_BUILT and untouched(fake)


async def test_a_file_outside_any_manifest_repo_is_untracked(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    stray = tmp_path.parent / "stray.3dsx"
    stray.write_bytes(b"x")
    result = await spec.fn(session, str(stray), route="3dslink")
    assert result.reason is Reason.C10_UNTRACKED and untouched(fake)


async def test_a_scan_hit_without_a_yes_is_refused_before_the_screen_is_looked_at(tmp_path):
    probe, fake = Probe("netloader"), FakeNetloader()
    spec, session, binary, log = rig(tmp_path, services=("am:u",), probe=probe, guard=Guard(yes=False), port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.reason is Reason.C10_SCAN_HIT and "not a proof" in result.text and probe.pressed == 0 and untouched(fake)


async def test_a_secure_value_build_is_refused_with_its_own_reason_and_no_guard_question(tmp_path):
    probe, fake, guard = Probe("hbmenu"), FakeNetloader(), Guard(yes=True)  # a yes is ready, and must never be asked for
    image = elf(code=(0x08650140).to_bytes(4, "little"))  # a header word of the set-secure-value call, in a code pool
    binary = make_repo(tmp_path, image=image)
    manifests = SimpleNamespace(names=lambda: ["demo"], get=lambda n: SimpleNamespace(repo=str(tmp_path)))
    session = SimpleNamespace(console=SimpleNamespace(guard=guard, manifests=manifests), marks=[], mark_effect_pending=lambda t: None,
                              clear_effect_pending=lambda: None)
    spec = build_hb_tools(session.console, probe=probe, host_of=lambda: "127.0.0.1", log=Log(), config_base=lambda: tmp_path, port=fake.port,
                          git=git_ok)[0]
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.C10_SECURE_VALUE
    assert "Remove the call and build again." in result.text
    assert guard.asked == [] and probe.pressed == 0 and untouched(fake)
    assert Reason.C10_SECURE_VALUE in spec.reasons


async def test_a_yes_lets_it_go_on_and_is_logged(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, log = rig(tmp_path, services=("am:u",), guard=Guard(yes=True), port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.cls is ResultClass.OK and log.rows and result.data["hits"]


async def test_the_menu_screen_gets_a_y_press_then_goes_on(tmp_path):
    fake = FakeNetloader()
    probe = Probe("hbmenu", "netloader")
    spec, session, binary, _ = rig(tmp_path, probe=probe, port=fake.port)
    assert (await spec.fn(session, str(binary), route="3dslink")).cls is ResultClass.OK and probe.pressed == 1


async def test_a_menu_that_stays_a_menu_after_the_y_press_is_failed_not_refused(tmp_path):
    fake = FakeNetloader()
    probe = Probe("hbmenu", "other")
    spec, session, binary, _ = rig(tmp_path, probe=probe, port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert probe.pressed == 1 and result.cls is ResultClass.FAILED and result.reason is Reason.CONTEXT_UNKNOWN
    assert "pressed Y" in result.text and untouched(fake)


async def test_another_screen_is_refused_and_nothing_is_sent(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, probe=Probe("other"), port=fake.port)
    assert (await spec.fn(session, str(binary), route="3dslink")).reason is Reason.CONTEXT_UNKNOWN and untouched(fake)


async def test_a_missing_host_is_refused_first_before_the_human_is_asked_and_nothing_is_sent(tmp_path):
    fake, guard = FakeNetloader(), Guard(yes=True)
    spec, session, binary, _ = rig(tmp_path, services=("am:u",), guard=guard, port=fake.port, host=None)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.reason is Reason.LINK_UNREACHABLE and guard.asked == [] and untouched(fake)


async def test_the_file_goes_by_a_kit_name_not_the_users_own(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    fake.thread.join(5)
    kit = "mcp-k4atestb.3dsx"  # the test build id "k4a-test-build": its first 8 letters and digits
    assert result.cls is ResultClass.OK and fake.name == kit.encode() and fake.args[0] == "sdmc:/3ds/" + kit
    assert "app.3dsx" not in kit and result.data["sd_path"] == "sdmc:/3ds/" + kit


async def test_a_refused_send_says_the_console_is_still_on_its_loader(tmp_path):
    fake = FakeNetloader(answer=-1)
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.cls is ResultClass.FAILED and result.reason is Reason.LINK_ERROR and "error screen" in result.text and "press B" not in result.text


async def test_a_closed_netloader_is_failed_netloader_absent(tmp_path):
    spec, session, binary, _ = rig(tmp_path, port=1)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.cls is ResultClass.FAILED and result.reason is Reason.NETLOADER_ABSENT


async def test_a_cut_after_the_file_is_unknown_and_latches(tmp_path):
    fake = FakeNetloader(cut_after="file")
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    with pytest.raises(Unknown) as raised:
        await spec.fn(session, str(binary), route="3dslink")
    assert raised.value.reason is Reason.LINK_UNSETTLED


async def test_a_cut_after_the_file_keeps_its_reason_through_the_gate(isolated_env, tmp_path):
    from tests.server_helpers import build

    fake = FakeNetloader(cut_after="file")
    spec, _, binary, _ = rig(tmp_path, port=fake.port)
    h = build(specs=[spec])
    text = await h.text("n3ds_3dsx_run", local_file=str(binary), route="3dslink")
    assert text.startswith("LATCH SET") and "link_unsettled" in text and "probe_marker_unsure" not in text, text
    assert h.rig.guard.latch_reason


@pytest.mark.parametrize("kwargs", [{"route": "ftp"}, {"args": ["a"] * 17}, {"args": ["é"]}, {"args": ["x" * 129]}])
async def test_bad_arguments_are_refused(tmp_path, kwargs):
    spec, session, binary, _ = rig(tmp_path)
    kwargs.setdefault("route", "3dslink")
    assert (await spec.fn(session, str(binary), **kwargs)).reason is Reason.BAD_ARGUMENT


async def test_a_cia_is_refused(tmp_path):
    spec, session, _, _ = rig(tmp_path)
    assert (await spec.fn(session, str(tmp_path / "a.cia"), route="3dslink")).reason is Reason.BAD_ARGUMENT


async def test_a_gate_cut_during_the_file_phase_ends_unknown_and_latches(isolated_env, tmp_path):
    """The send thread outlives the gate's deadline and ends fine: without the mark that is FAILED deadline, with it UNKNOWN."""
    import dataclasses

    from tests.server_helpers import build
    from threeds_mcp.server.deadlines import ToolBudget

    fake = FakeNetloader(stall_s=1.0)
    spec, _, binary, _ = rig(tmp_path, port=fake.port)
    h = build(specs=[dataclasses.replace(spec, budget=ToolBudget(0.3, 0.8))])
    text = await h.text("n3ds_3dsx_run", local_file=str(binary), route="3dslink")
    assert text.startswith("LATCH SET") and "UNKNOWN" in text and "FAILED deadline" not in text, text
    assert h.rig.guard.latch_reason


async def test_the_menu_check_takes_its_picture_over_the_link_when_the_stock_shot_refuses(tmp_path):
    from threeds_mcp.install.hbtools import ScreenMenuProbe
    from threeds_mcp.screens.image import Pixels, Region
    from threeds_mcp.screens.templates import TemplateStore
    from threeds_mcp.server.results import Refused

    shown = Pixels(8, 8, bytes(range(192)))
    TemplateStore(tmp_path / "t").save("hbmenu-netloader", "bottom", Region(0, 0, 8, 8), shown)

    class Screens:
        async def shot(self, session, which):
            raise Refused(Reason.CONTEXT_UNKNOWN, "the Homebrew Menu is not a verified context")

    console = SimpleNamespace(screens=Screens())
    stock = ScreenMenuProbe(console, lambda: tmp_path / "t", link_target=lambda: None)
    with pytest.raises(Refused):
        await stock.state(SimpleNamespace())
    linked = ScreenMenuProbe(console, lambda: tmp_path / "t", link_shot=lambda: shown)
    assert await linked.state(SimpleNamespace()) == "netloader"


async def test_the_default_link_shot_on_a_closed_port_fails_closed(tmp_path):
    import socket

    from threeds_mcp.install.hbtools import ScreenMenuProbe

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        closed = sock.getsockname()[1]  # freed on exit: nothing listens
    target = SimpleNamespace(host="127.0.0.1", port=closed, key=b"\0" * 32)
    probe = ScreenMenuProbe(SimpleNamespace(), lambda: tmp_path / "t", link_target=lambda: target)
    assert await probe.state(SimpleNamespace()) == "other"


def ledger_lines(tmp_path_unused=None) -> list[dict]:
    """The kit ledger's lines under the isolated state folder (empty when there is none)."""
    import json

    from threeds_mcp.config import state_dir

    path = state_dir() / "kits.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


async def test_k4l_an_ok_send_leaves_an_ok_line_with_the_hash_of_the_sent_bytes(tmp_path):
    import hashlib

    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    fake.thread.join(5)
    (line,) = ledger_lines()
    assert result.cls is ResultClass.OK and line["state"] == "ok" and line["name"] == "mcp-k4atestb.3dsx"
    assert line["sha256"] == hashlib.sha256(fake.file).hexdigest() and line["size"] == len(fake.file)


async def test_k4l_a_lost_send_leaves_a_sent_line_not_ok(tmp_path):
    fake = FakeNetloader(cut_after="name")
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.cls is ResultClass.FAILED
    assert [(l["name"], l["state"]) for l in ledger_lines()] == [("mcp-k4atestb.3dsx", "sent")]


async def test_k4l_a_refused_send_leaves_a_sent_line_and_a_resend_keeps_one_line(tmp_path):
    bad = FakeNetloader(answer=-1)
    spec, session, binary, _ = rig(tmp_path, port=bad.port)
    await spec.fn(session, str(binary), route="3dslink")
    assert [l["state"] for l in ledger_lines()] == ["sent"]
    good = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=good.port)
    await spec.fn(session, str(binary), route="3dslink")
    good.thread.join(5)
    assert [l["state"] for l in ledger_lines()] == ["ok"]


async def test_k4l_the_line_is_written_before_the_first_socket(tmp_path):
    seen: list[list[dict]] = []

    class Spy(FakeNetloader):
        def _read(self, conn, n):  # the first read happens after the Mac connected: the first socket
            if not seen:
                seen.append(ledger_lines())
            return super()._read(conn, n)

    fake = Spy()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    await spec.fn(session, str(binary), route="3dslink")
    fake.thread.join(5)
    assert seen and [l["state"] for l in seen[0]] == ["sent"]


async def test_k4l_a_refused_call_writes_no_ledger_line(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, probe=Probe("other"), port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    assert result.cls is ResultClass.REFUSED and ledger_lines() == [] and untouched(fake)


async def test_k4l_an_unwritable_ledger_never_blocks_the_send_and_says_so(tmp_path, monkeypatch):
    from threeds_mcp.install import kitledger

    def boom(self, *a, **k):
        raise OSError("disk")

    monkeypatch.setattr(kitledger.KitLedger, "record_sent", boom)
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary), route="3dslink")
    fake.thread.join(5)
    assert result.cls is ResultClass.OK and "ledger" in result.data
