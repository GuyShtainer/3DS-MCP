"""Three consoles at once under one keeper, on fakes (item 320): ``n1``, ``n2`` and an Old console ``o1``.

Each test starts the real keeper (``run_keeper``: its own build, ticks, router reads and latch looks) once for all three, the
server's real slots and dispatcher, and one ``fakeconsole`` per console. Each console's link traffic goes through its own
counting relay and its input arrives at its own loopback receiver, so what reached which console is the consoles' own record.
Loopback addresses and throwaway keys only.
"""

import contextlib
import errno
import json
import os
import socket
import threading
import time
from dataclasses import replace

import anyio
import pytest

from tests.conftest import UdpReceiver
from tests.fakes.calibration import loaded
from tests.fakes.console import FakeFence
from tests.server_helpers import CALIBRATED, Harness
from tests.test_guard_server import raw_request, wait_until
from tests.test_unattended_policy import TITLE_ID
from tests.test_unattended_rules import ROUTER, UID, World
from tests.test_unattended_switches import policy
from threeds_mcp import config, consoles
from threeds_mcp.config import (ENV_LINK_PORT, ConsoleConfig, console_state_dir, guard_socket_path, store_rosalina_key,  # fmt: skip
                                using_console, write_console_config)  # fmt: skip
from threeds_mcp.ir import NEUTRAL_PACKET, build_packet
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.manifests.accept import AcceptanceStore
from threeds_mcp.manifests.schema import parse_manifest
from threeds_mcp.screens.templates import Pixels, Region, TemplateStore
from threeds_mcp.server import wiring
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.latchfiles import read_latch
from threeds_mcp.server.slots import build_slots
from threeds_mcp.unattended import rules
from threeds_mcp.unattended.keeper import KeeperParts, run_keeper
from threeds_mcp.unattended.rules import Peer

pytestmark = pytest.mark.anyio

IDS = ("n1", "n2", "o1")
LOOPBACK = "127.0.0.1"
# the addresses the keeper and the server compare (digests); the sockets themselves are all on loopback
HOSTS = {"n1": "192.0.2.1", "n2": "192.0.2.2", "o1": "192.0.2.4"}
KEYS = {"n1": "11" * 32, "n2": "22" * 32, "o1": "33" * 32}
LISTED = TITLE_ID
UNLISTED = "000400000F3DE701"
RIGHT = build_packet(["RIGHT"])
A = build_packet(["A"])
LONG_PLAY = [{"buttons": ["RIGHT"], "ms": 100}, {"buttons": [], "ms": 100}] * 10  # 2 s, 10 separate holds


class Relay:
    """A loopback TCP forwarder in front of one fake console: ``received`` counts the bytes the server sent to it."""

    def __init__(self, port: int) -> None:
        self.to, self.received = port, 0
        self.sock = socket.create_server((LOOPBACK, 0))
        self.port = self.sock.getsockname()[1]
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        with contextlib.suppress(OSError):
            while True:
                near, _ = self.sock.accept()
                far = socket.create_connection((LOOPBACK, self.to))
                for source, sink, count in ((near, far, True), (far, near, False)):
                    threading.Thread(target=self._pump, args=(source, sink, count), daemon=True).start()

    def _pump(self, source: socket.socket, sink: socket.socket, count: bool) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                if count:
                    self.received += len(data)
                sink.sendall(data)
        for end in (source, sink):
            with contextlib.suppress(OSError):
                end.shutdown(socket.SHUT_RDWR)


def word(text: str) -> str:
    """The class and the reason word of a reply, exactly."""
    return " ".join(text.split()[:2]).rstrip(":")


class Three:
    """One keeper and one server over three fake consoles."""

    def __init__(self) -> None:
        self.rx = {ident: UdpReceiver() for ident in IDS}
        self.out = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.gone: set[str] = set()  # consoles the Mac can no longer send to
        self.relays: dict[str, Relay] = {}
        self.fakes: dict[str, object] = {}
        self.slots = None
        self.harness: Harness

    def sender(self, host: str):
        ident = next(i for i, h in HOSTS.items() if h == host)

        def send(packet: bytes) -> None:
            if ident in self.gone:
                raise OSError(errno.EHOSTDOWN, "the fake console is gone")
            self.out.sendto(packet, (LOOPBACK, self.rx[ident].port))

        return send, socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

    async def text(self, tool: str, console: str | None = None, **kw) -> str:
        return await self.harness.text(tool, **kw, **({} if console is None else {"console": console}))

    async def picture(self, console: str) -> None:
        text = await self.text("n3ds_screenshot", console, which="both", inline_all=True, route="link")
        assert text.startswith("OK"), text

    def packets(self, console: str) -> list[bytes]:
        """Every packet but the neutral one that reached ``console`` since the last read."""
        got = self.rx[console].drain(0.3, settle=0.05)
        self.rx[console].packets = []
        return [p for p in got if p != NEUTRAL_PACKET]

    def neutral(self, console: str):
        """The server's direct neutral for that console (stop and neutral send it past the guard)."""

        async def send() -> int:
            send_one, sock = self.sender(HOSTS[console])
            with sock:
                for _ in range(3):
                    send_one(NEUTRAL_PACKET)
            return 3

        return send

    def first_press(self, console: str) -> None:
        sock = self.rx[console].sock
        sock.settimeout(20)
        while sock.recv(64) == NEUTRAL_PACKET:
            pass

    def keeper_status(self) -> dict:
        return raw_request(guard_socket_path(), b'{"op": "status"}\n')

    def input_arm(self, console: str) -> int | None:
        """STATUS byte 110 of that fake: 0 when its input is off."""
        with using_console(console):
            lk = link.Link(link.default_link_target(console))
            try:
                got = lk.read_only(frames.ROLE_CONTROL, lambda client: client.status_info())
                return got.value.input_arm
            finally:
                lk.close()


def _loopback_only(host: str) -> None:
    assert host in HOSTS.values(), "the rehearsal speaks to nothing but this machine"


async def _menu_config(self, session) -> str:  # noqa: ANN001
    return "rosalina_menu_combo = L+Down+Select\n"


@pytest.fixture
def three(fake, isolated_env, tmp_path, monkeypatch):
    """``three(running={id: title}, hand=..., before=...)``. ``before`` runs after the consoles' files exist, before the server."""
    started: list[tuple] = []

    def make(running: dict[str, str] | None = None, *, hand: bool = True, before=None, stream: bool = False) -> Three:
        t = Three()
        world = World(tmp_path)
        served = replace(policy(), consoles=IDS, projects=(str(world.project),), network=world.policy.network)
        real_port = config.loopback_port

        def port(variable: str, host: str | None, default: int) -> int:
            if variable == ENV_LINK_PORT:  # macOS has one loopback address: each console has its own port
                return t.relays[config.current_console_id()].port
            return real_port(variable, host, default)

        monkeypatch.setattr(config, "loopback_port", port)
        monkeypatch.setattr(wiring, "loopback_port", port)
        for ident in IDS:
            options = ["--arm", *(["--arm-hand", "1"] if hand else []), *(["--stream"] if stream else [])]
            if running and ident in running:
                options += ["--running-title", running[ident]]
            t.fakes[ident] = fake(*options, key_hex=KEYS[ident])
            t.relays[ident] = Relay(t.fakes[ident].port)
            with using_console(ident):
                write_console_config(ConsoleConfig(LOOPBACK, "L+Down+Select"))
            store_rosalina_key(bytes.fromhex(KEYS[ident]), ident)
        if before is not None:
            before()
        parts = KeeperParts(
            load=lambda: served, consoles=lambda: dict(HOSTS), read_mac=lambda host: ROUTER, combo=lambda ident: "L+DOWN+SELECT",
            sender=t.sender, peer_of=lambda conn: Peer(os.getpid(), UID, str(world.project)), start_awake=lambda: None,
            notify=lambda folder, ident, argv: None,
        )  # fmt: skip
        monkeypatch.setattr(rules, "check_console_host", _loopback_only)
        codes: list[int] = []
        keeper = threading.Thread(target=lambda: codes.append(run_keeper(guard_socket_path(), parts)), name="keeper")
        keeper.start()
        started.append((t, parts, keeper, codes))
        assert wait_until(lambda: guard_socket_path().exists()), codes

        monkeypatch.setattr(wiring, "load_installed", lambda **_: served)
        monkeypatch.setattr(wiring, "load_console_calibration", lambda cid: loaded(console_state_dir(cid), CALIBRATED))
        monkeypatch.setattr(wiring.ArmLink, "menu_config", _menu_config)
        guard = AsyncGuard()
        t.slots = build_slots(guard, neutral_factory=t.neutral, identity=ServerIdentity(os.getpid(), "3ds-mcp serve", "KQZT"),
                              audit=consoles.Audit(IDS, ()), fence=FakeFence(allow_all=True))  # fmt: skip
        guard.hosts, guard.expected_ids = dict(HOSTS), IDS
        primary = t.slots.primary
        t.harness = Harness(None, primary.registry, primary.gate, primary.registry.build_mcp())
        assert wait_until(lambda: all(not c["refused"] for c in t.keeper_status()["ids"].values()), 10), t.keeper_status()
        return t

    yield make
    for t, parts, keeper, codes in started:
        parts.stop.set()
        keeper.join(5)
        for relay in t.relays.values():
            relay.sock.close()
        for receiver in t.rx.values():
            receiver.sock.close()
        t.out.close()
        assert codes == [0], codes


# ---- 1: one keeper, three consoles -----------------------------------------------


async def test_one_keeper_serves_all_three(three):
    """Red when a console is left out: by the policy's list, by the keeper's build or for having no proof rows (``o1``)."""
    t = three()
    status = t.keeper_status()
    assert status["mode"] == "unattended" and sorted(status["ids"]) == list(IDS), status
    assert {ident: c["refused"] for ident, c in status["ids"].items()} == dict.fromkeys(IDS, ""), status
    assert policy().proofs.consoles == ("n1",)  # the Old console has no proof row


# ---- 2: each call goes to its own console ----------------------------------------


async def test_a_look_and_a_press_reach_that_console_only(three):
    """Red when a picture or a press for one console goes to another."""
    t = three()
    for ident in IDS:
        before = {i: t.relays[i].received for i in IDS}
        await t.picture(ident)
        assert [i for i in IDS if t.relays[i].received > before[i]] == [ident], ident
        text = await t.text("n3ds_press", ident, buttons=["RIGHT"])
        assert text.startswith("OK"), text
        assert {i: set(t.packets(i)) for i in IDS} == {i: ({RIGHT} if i == ident else set()) for i in IDS}, ident


# ---- 3: the proofs are per console -----------------------------------------------


def _save_one_way_screens() -> None:
    """An A outside a listed app needs a saved one-way screen for that console; this one is no screen of the fakes."""
    magenta = Pixels(320, 240, bytes([255, 0, 255]) * (320 * 240))
    for ident in IDS:
        TemplateStore(console_state_dir(ident) / "oneway").save("delete-save", "bottom", Region(0, 0, 320, 240), magenta)


async def test_a_picture_of_one_console_is_no_look_at_another(three):
    """Red when the screen last shown is kept once for the server instead of once per console."""
    t = three(before=_save_one_way_screens)
    await t.picture("n1")
    text = await t.text("n3ds_press", "n2", buttons=["A"])
    assert word(text) == "REFUSED look_first" and "no picture" in text, text
    assert t.packets("n2") == []
    text = await t.text("n3ds_press", "n1", buttons=["A"])
    assert text.startswith("OK"), text
    assert set(t.packets("n1")) == {A} and t.packets("n2") == []


async def test_an_unlisted_app_refuses_its_own_console_only(three):
    """Red when the running title read on one console judges another."""
    t = three({"n1": LISTED, "n2": UNLISTED, "o1": LISTED})
    for ident in IDS:
        await t.picture(ident)
    for ident in ("n2", "n1", "o1"):
        text = await t.text("n3ds_press", ident, buttons=["RIGHT"])
        if ident == "n2":
            assert word(text) == "REFUSED app_not_listed" and t.packets(ident) == [], text
        else:
            assert text.startswith("OK") and set(t.packets(ident)) == {RIGHT}, text


# ---- 4: input while another console is mid-press ----------------------------------


def holds(packets: list[bytes], wanted: bytes) -> int:
    """How many separate holds of ``wanted`` arrived: a hold sent twice counts twice."""
    return sum(1 for before, now in zip([NEUTRAL_PACKET, *packets], packets) if now == wanted and before != wanted)


async def test_a_press_runs_while_another_console_is_mid_press(three):
    """Red when the second console waits, is told BUSY, or either script arrives short or twice."""
    t = three()
    said: dict[str, str] = {}
    async with anyio.create_task_group() as tg:

        async def long_play() -> None:
            said["n1"] = await t.text("n3ds_sequence", "n1", steps=LONG_PLAY)

        tg.start_soon(long_play)
        await anyio.to_thread.run_sync(t.first_press, "n1")
        for ident in ("n2", "o1"):
            said[ident] = await t.text("n3ds_press", ident, buttons=["RIGHT"])
        assert "n1" not in said, said  # both ran while n1 was still playing
    assert all(text.startswith("OK") for text in said.values()), said
    got = {i: t.rx[i].drain(0.3, settle=0.05) for i in IDS}
    # ``first_press`` took the packets up to n1's first RIGHT, so the first hold is put back
    assert {i: holds(([RIGHT] if i == "n1" else []) + got[i], RIGHT) for i in IDS} == {"n1": 10, "n2": 1, "o1": 1}


async def test_three_live_pictures_go_on_while_all_three_are_played(three):
    """Red when a look or a press ends a live picture, or a stream on one console is refused because another runs. A listed app
    was opened on each, as in a test of an app; at HOME an A is refused while the lower screen moves."""
    t = three(dict.fromkeys(IDS, LISTED), before=_save_one_way_screens, stream=True)
    live = {i: console_state_dir(i) / "live" / "top.jpg" for i in IDS}
    for ident in IDS:
        text = await t.text("n3ds_stream_start", ident, screens="both", quality="med", max_fps=6)
        assert text.startswith("OK"), text
    assert await anyio.to_thread.run_sync(wait_until, lambda: all(p.exists() for p in live.values()))
    for slot in t.slots.slots.values():
        slot.gate.oneway.note_launch()  # as after opening the app from the Mac: the next title read proves it in front
    missing: list[str] = []
    done = threading.Event()

    def watch() -> None:
        while not done.wait(0.02):
            missing.extend(i for i, p in live.items() if not p.exists())

    async with anyio.create_task_group() as tg:
        tg.start_soon(anyio.to_thread.run_sync, watch)

        async def play(ident: str) -> None:
            for _ in range(3):
                text = await t.text("n3ds_screen", ident, which="both")
                assert text.startswith("OK") and "from the stream" in text, text
                text = await t.text("n3ds_press", ident, buttons=["A"])
                assert text.startswith("OK"), text

        try:
            async with anyio.create_task_group() as players:
                for ident in IDS:
                    players.start_soon(play, ident)
        finally:
            done.set()
    assert missing == []  # no picture went away, not even for a moment
    was = {i: p.read_bytes() for i, p in live.items()}
    assert await anyio.to_thread.run_sync(wait_until, lambda: all(p.read_bytes() != was[i] for i, p in live.items()))
    got = {i: t.rx[i].drain(0.3, settle=0.05) for i in IDS}
    assert {i: holds(got[i], A) for i in IDS} == dict.fromkeys(IDS, 3)
    for ident in IDS:
        await t.text("n3ds_stream_stop", ident)


# ---- 5: one console goes away during a press --------------------------------------


async def test_a_console_that_goes_away_mid_press_latches_alone(three):
    """Red when the loss is not latched, or latches the consoles that stayed."""
    t = three()
    said: list[str] = []
    async with anyio.create_task_group() as tg:

        async def long_play() -> None:
            said.append(await t.text("n3ds_sequence", "o1", steps=LONG_PLAY))

        tg.start_soon(long_play)
        await anyio.to_thread.run_sync(t.first_press, "o1")
        t.gone.add("o1")
        t.fakes["o1"].stop()
    assert not said[0].startswith("OK"), said
    assert wait_until(lambda: read_latch(console_state_dir("o1")) is not None)
    assert [i for i in IDS if read_latch(console_state_dir(i)) is not None] == ["o1"]
    again = await t.text("n3ds_press", "o1", buttons=["RIGHT"])
    assert "REFUSED latch_set" in again, again
    for ident in ("n1", "n2"):
        await t.picture(ident)
        text = await t.text("n3ds_press", ident, buttons=["RIGHT"])
        assert text.startswith("OK") and set(t.packets(ident)) == {RIGHT}, text


# ---- 6: release and stop --------------------------------------------------------


async def test_release_switches_input_off_on_all_three(three):
    """Red when a release without a console leaves the input the link switched on on any of them."""
    t = three(hand=False)
    for ident in IDS:
        assert word(await t.text("n3ds_press", ident, buttons=["RIGHT"])) == "REFUSED health_due"
        await t.picture(ident)
        assert (await t.text("n3ds_press", ident, buttons=["RIGHT"])).startswith("OK")
    assert {i: t.input_arm(i) for i in IDS} == dict.fromkeys(IDS, 2)  # on, by the link
    released = await t.text("n3ds_release")
    assert released.startswith("OK"), released
    assert {i: t.input_arm(i) for i in IDS} == dict.fromkeys(IDS, 0), released


async def test_stop_ends_the_press_on_all_three(three):
    """Red when a stop without a console leaves any of them playing."""
    t = three()
    said: dict[str, str] = {}
    async with anyio.create_task_group() as tg:

        async def long_play(ident: str) -> None:
            said[ident] = await t.text("n3ds_sequence", ident, steps=LONG_PLAY)

        for ident in IDS:
            tg.start_soon(long_play, ident)
        for ident in IDS:
            await anyio.to_thread.run_sync(t.first_press, ident)
        stopped = await t.text("n3ds_stop")
    assert all(f"{ident}: OK" in stopped for ident in IDS), stopped
    assert not any(text.startswith("OK") for text in said.values()), said
    for ident in IDS:
        got = t.rx[ident].drain(1.0, settle=0.3)
        assert got and got[-1] == NEUTRAL_PACKET and holds(got, RIGHT) < 9, (ident, len(got))


# ---- 7: an app file accepted for one console only ----------------------------------

APP_FILE = f"""
title = "fake-app"
title_id = "{LISTED}"
media = "sdmc"
process_name = "fakeapp"
"""


def _accept_app_for(ident: str) -> None:
    """The app file and its acceptance as that console's state folder holds them once a person has accepted it."""
    where = console_state_dir(ident)
    (where / "manifests").mkdir(parents=True, exist_ok=True)
    (where / "manifests" / "fake-app.toml").write_text(APP_FILE, encoding="utf-8")
    AcceptanceStore(where).record(parse_manifest("fake-app", APP_FILE.encode(), may_claim_test_app=False))


async def test_an_app_file_accepted_for_n1_only(three):
    """A listed app on the consoles that have no accepted app file of their own: the tools that name the app refuse and say
    so, plain input still plays, and that console's own acceptance cures it. Red when one console's acceptance is read for
    another."""
    t = three(dict.fromkeys(IDS, LISTED), before=lambda: _accept_app_for("n1"))

    async def named(ident: str) -> str:
        return await t.text("n3ds_probe_override_clear", ident, app="fake-app")

    for ident in ("n2", "o1"):
        text = await named(ident)
        assert word(text) == "REFUSED needs_human" and "no accepted app file of this name on this console" in text, text
        await t.picture(ident)
        assert (await t.text("n3ds_press", ident, buttons=["RIGHT"])).startswith("OK")
    assert word(await named("n1")) == "REFUSED probe_absent"  # past the app check: this app file names no probe
    # the cure, on that console: its own copy of the app file, then a person's yes. The keeper cannot say that yes
    where = console_state_dir("n2") / "manifests"
    where.mkdir(parents=True, exist_ok=True)
    (where / "fake-app.toml").write_text(APP_FILE, encoding="utf-8")
    said = await t.text("n3ds_manifest_accept", "n2", name="fake-app")
    assert word(said) == "REFUSED needs_human" and "accepted later at the window" in said, said
    _accept_app_for("n2")  # what the y at the window records
    await t.text("n3ds_manifest_accept", "n2", name="fake-app")  # an accept call also makes the server read the files again
    assert word(await named("n2")) == "REFUSED probe_absent"
    assert word(await named("o1")) == "REFUSED needs_human"
