"""``n3ds_3dsx_run`` end to end with fakes: order of the checks, the reasons, and that nothing is sent before the scan."""

from __future__ import annotations

import subprocess
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.elfgen import elf
from tests.fakes.netloader import FakeNetloader
from tests.test_c10_scan import Guard, Log, git_ok, make_repo
from threeds_mcp.install import hbtools
from threeds_mcp.install.hbtools import build_hb_tools
from threeds_mcp.server.facade import ProcessInfo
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


def rig(tmp_path: Path, *, services=(), probe=None, guard=None, port=1, host="127.0.0.1", events=None, time_left=100.0, **extra):
    binary = make_repo(tmp_path, image=elf(services=services))
    manifests = SimpleNamespace(names=lambda: ["demo"], get=lambda n: SimpleNamespace(repo=str(tmp_path)))
    console = SimpleNamespace(manifests=manifests, run=SimpleNamespace(record=(events if events is not None else []).append))
    session = SimpleNamespace(console=SimpleNamespace(guard=guard), marks=[], mark_effect_pending=lambda t: session.marks.append(t),
                              clear_effect_pending=lambda: session.marks.clear(), time_left_s=time_left if callable(time_left) else (lambda: time_left))
    log = Log()
    spec = build_hb_tools(console, probe=probe or Probe("netloader"), host_of=lambda: host, log=log, config_base=lambda: tmp_path, port=port, git=git_ok,
                          **extra)[0]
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
    result = await spec.fn(session, str(binary), route="hbldr")
    assert result.cls is ResultClass.REFUSED and result.reason is Reason.NOT_BUILT and untouched(fake)


async def test_a_call_without_route_takes_the_3dslink_path(tmp_path):
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port)
    result = await spec.fn(session, str(binary), ["x"])
    fake.thread.join(5)
    assert result.cls is ResultClass.OK and fake.file == b"3dsx-bytes" and fake.args[-1] == "x"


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


# ---- K4-T: the tidy (SD-LEFTOVERS-PLAN B.3, B.4) ----

class FakeRoutes:
    def __init__(self):
        self.refreshes, self.hooks, self.due = 0, [], False

    def add_lost_hook(self, hook):
        self.hooks.append(hook)

    def redetect_due(self):
        return self.due

    def mark_lost(self):
        self.due = True
        for hook in self.hooks:
            hook()


class TidyRunner:
    """Runs the call at once, as ``LinkRunner.run`` does after its connect; ``route`` is what ``decide`` answers."""

    def __init__(self, route="link", refusal=None):
        self.routes, self.grants = FakeRoutes(), SimpleNamespace(folders=[], known=True, last=None)
        self.route, self.refusal, self.decided, self.runs, self.on_run = route, refusal, 0, [], None

    async def decide(self, tool, *, link_only=False, bit=None):
        self.decided += 1
        return SimpleNamespace(refusal=self.refusal, route=self.route)

    async def run(self, session, tool, what, call, *, decision, render_with, own_budget_s, **_):
        self.runs.append(own_budget_s)
        if self.on_run:
            self.on_run()
            await anyio.sleep(0)  # a checkpoint: a cancel that came in lands here
        return render_with(call(object(), own_budget_s))


class CardOps:
    """The console's card as a dict of name -> bytes; every packet is written into ``log``."""

    def __init__(self, card, log, *, hash_delay_s=0.0, fail_delete=False, on_op=None, delete_result=None, hash_result=None):
        self.card, self.log, self.hash_delay_s, self.fail_delete = card, log, hash_delay_s, fail_delete
        self.on_op, self.delete_result, self.hash_result = on_op, delete_result, hash_result  # on_op(kind): a fake clock; *_result: a fixed Settled

    def __call__(self, lk):
        return self

    def hash(self, path, budget_s=None):
        import hashlib
        import time

        from threeds_mcp.link import client as link

        self.log.append(("hash", path, budget_s))
        if self.on_op:
            self.on_op("hash")
        if self.hash_result is not None:
            return self.hash_result
        time.sleep(self.hash_delay_s)
        data = self.card.get(path)
        if data is None:
            return link.Settled(link.ResultKind.FAILED, "not_found", "console_reply")
        return link.Settled(link.ResultKind.OK, "ok", "console_reply", value=(hashlib.sha256(data).hexdigest(), len(data)))

    def delete(self, path, budget_s=None):
        from threeds_mcp.link import client as link

        self.log.append(("delete", path, budget_s))
        if self.on_op:
            self.on_op("delete")
        if self.delete_result is not None:
            return self.delete_result
        if self.fail_delete:
            return link.Settled(link.ResultKind.FAILED, "io_error", "console_reply", "no")
        if path not in self.card:
            return link.Settled(link.ResultKind.FAILED, "not_found", "console_reply")
        del self.card[path]
        return link.Settled(link.ResultKind.OK, "ok", "console_reply")


def kit(letter):
    return f"mcp-{letter.lower()}.3dsx"


class Events(list):
    """The transcript: ``append`` raises for the phases in ``fail_phases`` (a line that cannot be written)."""

    fail_phases: tuple = ()

    def append(self, event):
        if event.get("phase") in self.fail_phases:
            raise OSError("disk full")
        super().append(event)


class Kits:
    """Sends of kits named by letter through one tool with the tidy switched on; the fake card holds what each send wrote."""

    def __init__(self, tmp_path, monkeypatch, *, route="link", time_left=100.0, **ops_kw):
        from threeds_mcp.files.tools import LinkFiles
        from threeds_mcp.install import hbtools

        self.tmp, self.time_left, self.name, self.lose_route = tmp_path, time_left, "", False
        self.runner, self.log, self.events, self.card = TidyRunner(route), [], Events(), {}
        self.ops = CardOps(self.card, self.log, **ops_kw)
        self.link_files = LinkFiles(self.runner)
        monkeypatch.setattr(hbtools, "kit_name", lambda build_id: self.name)

    async def send(self, letter, *, fake=None, on_card=True, tidy=True):
        """One send of ``mcp-<letter>.3dsx``. ``on_card``: the file lands on the card as the loader writes it."""
        self.name, fake = kit(letter), fake or FakeNetloader()
        extra = {"runner": self.runner, "link_files": self.link_files, "ops_of": self.ops} if tidy else {}
        spec, session, binary, _ = rig(self.tmp, events=self.events, time_left=self.time_left, port=fake.port, **extra)
        if self.lose_route:
            self.runner.routes.mark_lost()  # the tool is built once in life: a loss after that is seen by its watch
        result = await spec.fn(session, str(binary), route="3dslink")
        fake.thread.join(5)
        if on_card:
            self.card[f"/3ds/{self.name}"] = fake.file
        return result

    def packets(self, kind):
        return [path for op, path, _ in self.log if op == kind]

    def ledger(self):
        return {l["name"]: l["state"] for l in ledger_lines()}

    def lines(self, phase):
        return [e for e in self.events if e.get("event") == "kit_tidy" and e.get("phase") == phase]


def card_path(letter):
    return f"/3ds/{kit(letter)}"


async def test_k4t_the_fifth_send_deletes_only_the_oldest_kit_it_sent(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    assert k.packets("hash") == [] and k.packets("delete") == []  # three kits: nothing is old enough
    await k.send("D")
    assert k.packets("delete") == [card_path("A")]  # the fourth push A out of the newest 3
    result = await k.send("A")  # a resend of A: it is now the newest again, so B is the one beyond the newest 3 (B, C, D, A)
    assert k.packets("delete") == [card_path("A"), card_path("B")] and result.data["tidy"] == {"deleted": [kit("B")]}
    assert sorted(k.card) == [card_path(c) for c in "ACD"] and set(k.ledger()) == {kit(c) for c in "CDA"}


async def test_k4t_a_ledger_of_a_b_c_d_a_offers_only_b(tmp_path, monkeypatch):
    from threeds_mcp.config import state_dir
    from threeds_mcp.install.kitledger import FILE_NAME, KitLedger

    ledger = KitLedger(state_dir() / FILE_NAME)
    for letter in "ABCDA":
        ledger.record_sent(kit(letter), letter.encode(), "b", "t")
        ledger.mark_ok(kit(letter))
    assert [e.name for e in ledger.tidy_candidates(kit("A"))] == [kit("B")]  # A, B, C, D, A: B is the only name beyond the newest 3
    assert [e.name for e in ledger.tidy_candidates(kit("E"))] == [kit("B")]


async def test_k4t_three_failed_sends_push_nothing_out(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    for letter in "XYZ":
        result = await k.send(letter, fake=FakeNetloader(cut_after="name"), on_card=False)
        assert result.cls is ResultClass.FAILED
    assert k.packets("delete") == [] and sorted(k.card) == [card_path(c) for c in "ABC"]
    assert {kit(c): "ok" for c in "ABC"}.items() <= k.ledger().items()


async def test_k4t_a_mismatch_is_reported_once_then_dropped(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    k.card[card_path("A")] = b"someone else wrote these bytes"
    result = await k.send("D")
    assert result.data["tidy"] == {"kept": [kit("A")]} and k.packets("delete") == [] and card_path("A") in k.card
    assert kit("A") not in k.ledger()
    again = await k.send("E")  # A is no longer a candidate; B is
    assert "A" not in str(again.data.get("tidy", "")) and k.packets("hash").count(card_path("A")) == 1


async def test_k4t_a_zero_byte_sent_file_is_deleted(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    lost = await k.send("A", fake=FakeNetloader(cut_after="name"), on_card=False)
    assert lost.cls is ResultClass.FAILED and k.ledger() == {kit("A"): "sent"}
    k.card[card_path("A")] = b""  # hbmenu opened the file and the stream died: an empty file
    result = await k.send("B")
    assert k.packets("delete") == [card_path("A")] and result.data["tidy"] == {"deleted": [kit("A")]} and kit("A") not in k.ledger()


async def test_k4t_a_sent_file_with_bytes_is_never_deleted(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    await k.send("A", fake=FakeNetloader(cut_after="name"), on_card=False)
    k.card[card_path("A")] = b"half a file"
    result = await k.send("B")
    assert k.packets("delete") == [] and result.data["tidy"] == {"kept": [kit("A")]}


async def test_k4t_a_missing_file_just_drops_its_line(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABCD":
        await k.send(letter, on_card=letter != "A")  # A never reached the card (or was removed by hand)
    assert k.packets("delete") == [] and kit("A") not in k.ledger()


async def test_k4t_a_failed_send_tidies_nothing(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABCD":
        await k.send(letter, tidy=False)  # four ok kits, never tidied
    before = list(k.log)
    result = await k.send("E", fake=FakeNetloader(answer=-1), on_card=False)
    assert result.cls is ResultClass.FAILED and k.log == before and k.runner.decided == 0


async def test_k4t_a_deleting_line_that_fails_sends_no_delete(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    k.events.fail_phases = ("deleting",)
    result = await k.send("D")
    assert result.cls is ResultClass.OK and k.packets("delete") == [] and card_path("A") in k.card
    assert k.ledger()[kit("A")] == "ok"  # the ledger line was not moved to ``deleting`` either


async def test_k4t_the_deleting_line_is_in_the_transcript_and_the_ledger_before_the_packet(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    seen = {}
    original = k.ops.delete

    def delete(path, budget_s=None):
        seen["lines"], seen["ledger"] = [dict(e) for e in k.lines("deleting")], k.ledger()
        return original(path, budget_s)

    k.ops.delete = delete
    await k.send("D")
    assert [e["name"] for e in seen["lines"]] == [kit("A")] and seen["ledger"][kit("A")] == "deleting"


async def test_k4t_a_delete_that_fails_keeps_the_line_and_the_send_stays_ok(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch, fail_delete=True)
    for letter in "ABC":
        await k.send(letter)
    result = await k.send("D")
    assert result.cls is ResultClass.OK and "tidy" not in result.data and k.ledger()[kit("A")] == "ok" and card_path("A") in k.card
    assert k.lines("delete_failed")  # a transcript note, never in the result


async def test_k4t_the_name_just_sent_is_never_hashed(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABCDE":
        await k.send(letter)
    assert card_path("E") not in k.packets("hash") + k.packets("delete") and card_path("D") not in k.packets("hash")


async def test_k4t_a_link_that_is_down_sends_no_packet(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch, route="stock")
    for letter in "ABCD":
        await k.send(letter)
    assert k.log == [] and k.runner.runs == [] and card_path("A") in k.card
    k = Kits(tmp_path, monkeypatch)
    k.lose_route = True  # a lost link: the tidy never starts a detection
    for letter in "ABCD":
        await k.send(letter)
    assert k.log == [] and k.runner.decided == 0


async def test_k4t_a_cancel_during_the_tidy_propagates(tmp_path, monkeypatch):
    import anyio

    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    reached = []
    with anyio.CancelScope() as scope:
        k.runner.on_run = scope.cancel  # the cancel comes while the tidy is awaiting the link
        await k.send("D")
        reached.append("after the send")  # a swallowed cancel would get here
    assert scope.cancelled_caught and reached == [] and k.packets("delete") == []


async def test_k4t_a_slow_hash_stays_inside_the_tidy_budget(tmp_path, monkeypatch):
    from threeds_mcp.install import hbtools

    monkeypatch.setattr(hbtools, "TIDY_OP_S", 0.4)
    monkeypatch.setattr(hbtools, "TIDY_TOTAL_S", 0.5)
    k = Kits(tmp_path, monkeypatch, hash_delay_s=0.3)
    for letter in "ABCDEF":
        await k.send(letter, tidy=False)
    await k.send("G")
    budgets = [b for op, _, b in k.log]
    assert budgets and all(0 < b <= 0.4 for b in budgets) and len(k.packets("hash")) < 3  # the third candidate got no packet: no time left
    assert k.runner.runs == [0.5]


async def test_k4t_no_time_left_in_the_gate_means_no_tidy(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch, time_left=3.0)
    for letter in "ABCD":
        await k.send(letter)
    assert k.log == [] and k.runner.runs == []


async def test_k4t_without_a_runner_nothing_is_ever_deleted(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABCDE":
        await k.send(letter, tidy=False)
    assert k.log == []


def test_k4t_the_tool_text_says_what_it_keeps_and_deletes(tmp_path):
    spec = build_hb_tools(SimpleNamespace(manifests=None))[0]
    assert "keeps the last 3 kits it sent; older ones it sent are deleted when their bytes match" in spec.description


# ---- SDL-B2F: review fixes to the tidy ----

class FakeClock:
    """The clock of ``hbtools`` and the gate's time left, driven by hand: every op and every ledger write costs what is set."""

    def __init__(self, gate_s, *, op_s=4.0, write_s=1.5):
        self.now, self.gate_s, self.op_s, self.write_s = 0.0, gate_s, op_s, write_s

    def monotonic(self):
        return self.now

    def left(self):
        return self.gate_s - self.now

    def on_op(self, kind):
        self.now += self.op_s

    def install(self, monkeypatch):
        from threeds_mcp.install import hbtools
        from threeds_mcp.install.kitledger import KitLedger

        monkeypatch.setattr(hbtools, "time", SimpleNamespace(monotonic=self.monotonic))
        write = KitLedger._write

        def charged(ledger, entries):
            self.now += self.write_s
            write(ledger, entries)

        monkeypatch.setattr(KitLedger, "_write", charged)


async def test_b2f_the_tidy_leaves_the_gate_its_slack_even_when_ledger_writes_are_slow(tmp_path, monkeypatch):
    clock = FakeClock(gate_s=20.0)
    k = Kits(tmp_path, monkeypatch, time_left=clock.left, on_op=clock.on_op)
    for letter in "ABCDE":
        await k.send(letter, tidy=False)
    clock.install(monkeypatch)
    clock.now = 0.0
    result = await k.send("F")
    assert result.cls is ResultClass.OK
    assert clock.left() > 0 and len(k.packets("delete")) == 1  # the second candidate (needs 12 s with its slack) was not started
    assert k.lines("no_time")


async def test_b2f_a_leftover_deleting_line_is_deleted_on_the_next_tidy(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    from threeds_mcp.config import state_dir
    from threeds_mcp.install.kitledger import FILE_NAME, KitLedger

    assert KitLedger(state_dir() / FILE_NAME).set_state(kit("A"), "deleting") is not None  # the server died after this line
    result = await k.send("D")
    assert k.packets("delete") == [card_path("A")] and result.data["tidy"] == {"deleted": [kit("A")]} and kit("A") not in k.ledger()


async def test_b2f_a_failed_hash_goes_on_to_the_next_candidate(tmp_path, monkeypatch):
    from threeds_mcp.link import client as link

    k = Kits(tmp_path, monkeypatch)
    for letter in "ABCD":
        await k.send(letter, tidy=False)
    original = k.ops.hash

    def hash_(path, budget_s=None):
        if path == card_path("A"):
            k.log.append(("hash", path, budget_s))
            return link.Settled(link.ResultKind.FAILED, "deadline", "console_reply")
        return original(path, budget_s)

    k.ops.hash = hash_
    result = await k.send("E")
    assert k.packets("hash") == [card_path("A"), card_path("B")] and k.packets("delete") == [card_path("B")]
    assert result.data["tidy"] == {"deleted": [kit("B")]} and k.lines("hash_failed")[0]["name"] == kit("A") and k.ledger()[kit("A")] == "ok"


async def test_b2f_a_row_changed_between_decide_and_the_delete_is_skipped(tmp_path, monkeypatch):
    from threeds_mcp.config import state_dir
    from threeds_mcp.install.kitledger import FILE_NAME, KitLedger

    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    original = k.ops.hash

    def hash_(path, budget_s=None):
        settled = original(path, budget_s)
        KitLedger(state_dir() / FILE_NAME).record_sent(kit("A"), b"another server sent this", "b2", "t")  # a second process re-sent A
        return settled

    k.ops.hash = hash_
    result = await k.send("D")
    assert k.packets("delete") == [] and "tidy" not in result.data and k.lines("ledger_changed")
    assert k.ledger()[kit("A")] == "sent"  # the other process's row is as it wrote it


async def test_b2f_same_size_other_bytes_is_not_deleted(tmp_path, monkeypatch):
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    k.card[card_path("A")] = bytes(len(k.card[card_path("A")]))  # the same size, other bytes
    result = await k.send("D")
    assert result.data["tidy"] == {"kept": [kit("A")]} and k.packets("delete") == [] and card_path("A") in k.card


async def test_b2f_a_delete_that_ends_unknown_keeps_the_send_ok_and_leaves_a_note(tmp_path, monkeypatch):
    from threeds_mcp.link import client as link

    unknown = link.Settled(link.ResultKind.UNKNOWN, "lost", "console_reply", "cut")
    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    k.ops.delete_result = unknown
    result = await k.send("D")
    assert result.cls is ResultClass.OK and "tidy" not in result.data and k.packets("delete") == [card_path("A")]
    assert k.ledger()[kit("A")] == "ok" and k.lines("delete_failed")[0]["code"] == "lost"


async def test_b2f_a_walled_candidate_is_noted_and_nothing_is_hashed(tmp_path, monkeypatch):
    from threeds_mcp.files.tools import LinkFiles
    from threeds_mcp.link import client as link

    k = Kits(tmp_path, monkeypatch)
    for letter in "ABC":
        await k.send(letter)
    monkeypatch.setattr(LinkFiles, "wall", lambda self, *a, **kw: link._refused("path_policy", "walled"))
    result = await k.send("D")
    assert result.cls is ResultClass.OK and k.log == [] and k.lines("refused")[0]["why"] == "walled"


async def test_b2f_a_gate_deadline_far_off_is_never_reached_by_the_tidy(tmp_path, monkeypatch):
    clock = FakeClock(gate_s=60.0, op_s=2.0, write_s=0.5)
    k = Kits(tmp_path, monkeypatch, time_left=clock.left, on_op=clock.on_op)
    for letter in "ABCDEF":
        await k.send(letter, tidy=False)
    clock.install(monkeypatch)
    clock.now = 0.0
    await k.send("G")
    assert len(k.packets("delete")) == 3 and clock.left() >= 2.0  # the full 3-delete tidy, with the gate's slack left


# ---- M2: the save check is told which process holds the app that was sent ------------------------------------------------------
class Saves:
    """``SdFiles`` as the tool sees it: the lists it reads, one per call, and what it is told."""

    def __init__(self, *lists):
        self.lists, self.told = list(lists), []

    async def processes_or_none(self):
        got = self.lists.pop(0) if len(self.lists) > 1 else self.lists[0]
        return None if got is None else frozenset(got)

    def note_started(self, apps, processes):
        self.told.append((list(apps), set(processes)))


MENU, APP_PROC = ProcessInfo(11, "menu"), ProcessInfo(60, "takeover")


@pytest.mark.parametrize("later", [[[MENU, APP_PROC]], [[MENU], [MENU, APP_PROC]]], ids=["at_once", "a_look_later"])
async def test_the_new_process_after_a_send_is_told_to_the_save_check(tmp_path, monkeypatch, later):
    monkeypatch.setattr(hbtools, "PID_LOOK_PAUSE_S", 0.0)
    fake, saves = FakeNetloader(), Saves([MENU], *later)
    spec, session, binary, _ = rig(tmp_path, port=fake.port, saves=saves)
    result = await spec.fn(session, str(binary), [], route="3dslink")
    fake.thread.join(5)
    assert result.cls is ResultClass.OK and saves.told == [(["demo"], {APP_PROC})] and result.data["pids"] == [60], result.text
    assert hbtools.NOT_SEEN_NOTE not in result.text


@pytest.mark.parametrize("lists", [([MENU],), (None,)], ids=["no_new_process", "unreadable"])
async def test_a_process_that_cannot_be_told_apart_is_said_in_the_answer(tmp_path, monkeypatch, lists):
    monkeypatch.setattr(hbtools, "PID_LOOK_PAUSE_S", 0.0)
    fake = FakeNetloader()
    spec, session, binary, _ = rig(tmp_path, port=fake.port, saves=Saves(*lists))
    result = await spec.fn(session, str(binary), [], route="3dslink")
    fake.thread.join(5)
    assert result.cls is ResultClass.OK and hbtools.NOT_SEEN_NOTE in result.text and "pids" not in result.data, result.text
