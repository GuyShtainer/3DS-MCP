"""The guard app's own acts (GUI-SITTING-PLAN rows A2, A3, A4, A5, A8): a real host with real cards and engines.

The switch, the password window and the rules check are fakes; the console is a UDP socket on this machine.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from tests.link.waitclock import WaitClock
from tests.rosalina.approve import list_builds
from tests.rosalina.test_install import pinned_cap  # noqa: F401 - autouse
from tests.rosalina.test_update_run import FROZEN, NEW_BUILD, OLD4, OLD_BUILD, OLD_SHA, write_new_build
from tests.rosalina.update_console import SCALE, Sim
from threeds_mcp import config
from threeds_mcp.config import guard_socket_path
from threeds_mcp.guard import GuardServer, make_udp_sender
from threeds_mcp.guardapp import flows, host, sign
from threeds_mcp.link import client as link
from threeds_mcp.rosalina import install
from threeds_mcp.rosalina.ledger import BuildRow, LedgerStore
from threeds_mcp.script import Step
from threeds_mcp.unattended import controlcmd, windowlock
from threeds_mcp.unattended.switch import Result

RULES = ["Titles: two apps.", "full_control is not set.", "SHA-256: 0"]


def wait_until(check: Any, timeout: float = 5.0) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        got = check()
        if got:
            return got
        time.sleep(0.01)
    return check()


class Unattended:
    """A stand-in for the switch and the keeper: "starts", "refused" or "silent"."""

    def __init__(self) -> None:
        self.mode = "starts"
        self.wanted = False
        self.calls: list[bool] = []
        self.release = threading.Event()
        self.release.set()
        self._server: GuardServer | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def switch(self, on: bool) -> Result:
        self.calls.append(on)
        self.release.wait(20)
        if not on:
            self.wanted = False
            return Result(0, ["off"], "")
        if self.mode == "refused":
            return Result(3, ["switch: the rules do not load"], "policy")
        self.wanted = True
        return Result(0, ["on"], "")

    # -- the fake keeper: it listens as "unattended" whenever wanted and the window lock is free --
    def keeper(self) -> None:
        from tests.test_guardapp_host import Listener  # the same fake the host tests use

        running: Any = None
        while not self._stop.is_set():
            path = sock_path()
            held = windowlock.held(windowlock.lock_path(path))
            if running is None and self.wanted and self.mode == "starts" and not held:
                running = Listener("unattended")
            elif running is not None and (held or not self.wanted):
                running.close()
                running = None
            time.sleep(0.02)
        if running is not None:
            running.close()

    def start(self) -> None:
        self._thread = threading.Thread(target=self.keeper)
        self._thread.start()

    def close(self) -> None:
        self.release.set()
        self._stop.set()
        if self._thread is not None:
            self._thread.join(5)


class App:
    """The guard app's end of the pipes, with a real host in a thread."""

    def __init__(self, parts: host.HostParts) -> None:
        in_read, self._in = os.pipe()
        out_read, out_write = os.pipe()
        self.stop = threading.Event()
        self.lines: list[dict[str, Any]] = []
        self.host: host.Host | None = None
        self.code: int | None = None

        def serve() -> None:
            try:
                self.host = host.Host(parts, in_read, out_write, self.stop)
                self.code = self.host.run()
            finally:
                os.close(out_write)

        def read() -> None:
            rest = b""
            while chunk := os.read(out_read, 65536):
                *done, rest = (rest + chunk).split(b"\n")
                self.lines += [json.loads(line) for line in done]

        def beat() -> None:
            while not self.stop.wait(1):
                self.send({"t": "alive"})

        self._threads = [threading.Thread(target=each, daemon=True) for each in (serve, read, beat)]
        for each in self._threads:
            each.start()

    def send(self, line: dict[str, Any]) -> None:
        try:
            os.write(self._in, json.dumps(line).encode() + b"\n")
        except OSError:
            pass

    def state(self) -> dict[str, Any]:
        return next((line for line in reversed(self.lines) if line["t"] == "state"), {})

    def card(self) -> dict[str, Any]:
        return self.state().get("card") or {}

    def ids(self) -> list[str]:
        return [button["id"] for button in self.card().get("buttons", [])]

    def shows(self, button: str, timeout: float = 5.0) -> bool:
        return wait_until(lambda: button in self.ids(), timeout)

    def click(self, button: str, card: int | None = None) -> dict[str, Any]:
        """Click ``button`` (after the second a yes needs); return the result line."""
        number = self.card()["id"] if card is None else card
        time.sleep(1.1)
        before = len(self.lines)
        self.send({"t": "click", "card": number, "button": button})
        found = wait_until(lambda: [r for r in self.lines[before:] if r["t"] == "result" and r["button"] == button])
        assert found, f"no result for {button}"
        return found[0]

    def end(self) -> None:
        self.send({"t": "quit"})
        self._threads[0].join(8)
        self.stop.set()


class Console:
    def __init__(self) -> None:
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]


@pytest.fixture
def unattended():
    fake = Unattended()
    fake.start()
    yield fake
    fake.close()


@pytest.fixture
def make(tmp_path, unattended):
    apps: list[App] = []
    consoles: list[Console] = []

    def build(*, installed=(True, False), checked=None, install=None, off=None, senders=None, names=("n1",), acts=None, **parts):
        consoles.extend(Console() for _ in names)
        served = [(name, f"127.0.0.{i + 1}", consoles[i].port, tmp_path / name) for i, name in enumerate(names)]
        steps = flows.FlowParts(
            switch=unattended.switch,
            check=lambda path: checked or sign.Checked(True, RULES, b"x", "0"),
            install=install or (lambda checked, run=None: sign.Outcome(True, "installed", "The rules are installed.")),
            off=off or (lambda run=None: sign.Outcome(True, "off", "Full control is off.")),
            doctor=lambda: ["doctor: rules ok"],
            installed=lambda: installed,
            draft=lambda: tmp_path / "draft.toml",
            **(acts or {}),
        )
        app = App(host.HostParts(consoles=lambda: served, sender=senders or make_udp_sender, parent_ok=lambda: True,
                                 wanted=lambda: unattended.wanted, keep_awake=lambda: None, flows=steps, **parts))  # fmt: skip
        apps.append(app)
        assert wait_until(lambda: app.state())
        return app

    yield build
    for app in apps:
        app.end()
    for each in consoles:
        each.sock.close()


def claimed(app: App) -> bool:
    return app.host is not None and app.host._claim_now.claimed


def sock_path() -> Path:
    return Path(guard_socket_path())


def asking_chat() -> list[socket.socket]:
    """A chat that asks for time: a server's second hello is a question."""
    hello = {"op": "hello", "pid": os.getpid(), "name": "3ds-mcp serve", "code": "KQZT"}
    chats = []
    for _ in range(2):
        chat = socket.socket(socket.AF_UNIX)
        chat.connect(str(sock_path()))
        chat.sendall(json.dumps(hello).encode() + b"\n")
        with chat.makefile("rb") as replies:
            reply = json.loads(replies.readline())
        assert reply["ok"], reply
        chats.append(chat)
    return chats


# -- A2, A3 ---------------------------------------------------------------------------


def test_a_bad_draft_gives_no_sign_button_and_its_id_is_refused(make):
    ran: list[bool] = []
    bad = sign.Checked(False, ["a proof row is not allowed"], b"", "")
    app = make(checked=bad, install=lambda checked, run=None: ran.append(True))
    assert app.shows("check_rules")
    assert app.click("check_rules")["ok"]
    assert wait_until(lambda: "cannot be signed" in app.card().get("title", ""))
    assert "sign" not in app.ids()
    assert not app.click("sign")["ok"]
    assert ran == []


def test_quit_is_refused_while_the_password_window_is_open(make):
    done = threading.Event()

    def install(checked, run=None):
        done.wait(10)
        return sign.Outcome(False, "cancelled", "Nothing was changed.")

    app = make(install=install)
    assert app.shows("check_rules")
    app.click("check_rules")
    assert app.shows("sign")
    app.click("sign")
    assert wait_until(lambda: "password window" in app.card().get("title", "").lower())
    app.send({"t": "quit"})
    assert wait_until(lambda: any(line["t"] == "stay" for line in app.lines))
    said = [line for line in app.lines if line["t"] == "result" and line["button"] == "quit"]
    assert said[-1]["text"] == "Close the password window first."
    assert not any(line["t"] == "bye" for line in app.lines)
    done.set()
    assert wait_until(lambda: app.card().get("title") == "Nothing was changed.")


# -- A4 -------------------------------------------------------------------------------


def test_switch_on_give_back_and_a_second_claim(make, unattended):
    app = make()
    assert app.shows("switch_on")
    assert app.card()["body"] == "Installed: rules, without full control."  # said at every start
    first_engine, old_card = app.host.engine, app.card()["id"]
    assert app.click("switch_on")["ok"]
    assert app.shows("take_over"), app.state()
    assert not claimed(app) and unattended.calls == [True]
    assert app.card()["id"] > old_card
    assert not app.click("allow_30")["ok"]  # an unknown button is never read as Take over
    assert not claimed(app)
    assert not app.click("take_over", card=old_card)["ok"]  # an old card's click does not match
    assert app.click("take_over")["ok"]
    assert claimed(app) and app.host.engine is not first_engine
    assert app.host._claim_now.ticker is not None
    assert app.shows("give_back")
    second = app.card()["id"]
    assert second > old_card
    assert app.click("give_back")["ok"]
    assert app.shows("take_over") and not claimed(app)
    again = app.click("take_over")  # take over again
    assert again["ok"], (again["text"], again["card"], app.card())
    assert claimed(app) and app.shows("give_back")
    assert app.card()["id"] > second
    chats = asking_chat()
    assert app.shows("allow_30")
    assert app.click("allow_30")["ok"]
    assert app.shows("more") and "give_back" in app.ids(), app.card()  # the card of a chat whose time runs
    assert app.host.engine.lease_remaining() is not None
    ticker_engine = app.host.engine
    assert ticker_engine.start_play([Step(("A",), 100)])[1] == ""  # one play that ends by itself, in the second claim
    assert wait_until(lambda: not ticker_engine.status()["playing"])
    assert app.click("give_back")["ok"]  # give back with time running
    assert app.shows("take_over") and not claimed(app)
    assert ticker_engine.lease_remaining() is None
    for chat in chats:
        chat.close()


@pytest.mark.parametrize("mode", ["refused", "silent"])
def test_a_switch_on_that_fails_says_why(make, unattended, monkeypatch, mode):
    monkeypatch.setattr(flows, "WAIT_KEEPER_S", 1.0)
    unattended.mode = mode
    app = make()
    assert app.shows("switch_on")
    app.click("switch_on")
    if mode == "refused":
        assert wait_until(lambda: app.card().get("title") == flows.NOT_ON)
        assert claimed(app) and "switch: the rules do not load" in app.card()["list"]
        return
    assert wait_until(lambda: app.card().get("title") == flows.KEEPER_SILENT)
    assert app.ids() == ["try_again", "switch_off"] and not claimed(app)
    assert app.click("switch_off")["ok"]
    assert wait_until(lambda: app.card().get("title") == "Unattended mode is off.")
    assert claimed(app) and unattended.calls == [True, False]


# -- A5 -------------------------------------------------------------------------------


def test_off_and_stop_never_wait_for_the_worker(make, unattended):
    off_at: list[float] = []

    def off(run=None):
        off_at.append(time.monotonic())
        return sign.Outcome(True, "off", "Full control is off.")

    app = make(installed=(True, True), off=off)
    assert app.shows("switch_on")
    unattended.release.clear()  # the worker is held in the switch-on
    app.click("switch_on")
    assert wait_until(lambda: unattended.calls == [True])
    began = time.monotonic()
    app.send({"t": "stop"})
    assert wait_until(lambda: any(r["t"] == "result" and r["button"] == "stop" for r in app.lines), 2)
    assert wait_until(lambda: app.card().get("title") == flows.STOPPED and claimed(app), 2)
    assert time.monotonic() - began < 2
    assert app.ids() == ["go_on", "full_off"]
    assert flows.SENT_RESTART in app.card()["body"]
    began = time.monotonic()
    app.send({"t": "click", "card": app.card()["id"], "button": "full_off"})
    assert wait_until(lambda: off_at, 2)
    assert off_at[0] - began < 2
    unattended.release.set()


def test_after_stop_no_time_can_be_given_until_go_on(make, unattended):
    unattended.wanted = True
    app = make()
    assert app.shows("take_over")
    app.send({"t": "stop"})
    assert wait_until(lambda: app.card().get("title") == flows.STOPPED and claimed(app))
    assert app.host.engine.lease_remaining() is None
    chats = asking_chat()
    assert wait_until(lambda: app.state().get("more") == 1), app.state()  # it asks, behind the stopped card
    assert app.card().get("title") == flows.STOPPED and app.ids() == ["go_on"]  # no Allow button while it stands
    for chat in chats:
        chat.close()
    assert app.click("go_on")["ok"]
    assert app.shows("take_over") and not claimed(app)


# -- A8 -------------------------------------------------------------------------------


def test_one_console_that_fails_is_named_and_the_line_goes_by_itself(make):
    broken = {"127.0.0.2"}

    def senders(address: str, port: int):
        send, udp = make_udp_sender("127.0.0.1", port)

        def maybe(packet: bytes) -> None:
            if address in broken:
                raise OSError(65, "no route")
            send(packet)

        return maybe, udp

    app = make(names=("n1", "n2"), senders=senders, retry_s=0.3, installed=(False, False))
    assert wait_until(lambda: app.state().get("note") == "Sending to n2 fails.", 8), app.state()
    assert app.state()["headline"] != "Nothing reaches the network."
    broken.clear()
    assert wait_until(lambda: "fails" not in app.state().get("note", ""), 8), app.state()
    broken.update({"127.0.0.1", "127.0.0.2"})
    app.send({"t": "stop"})
    assert wait_until(lambda: app.state().get("headline") == "Nothing reaches the network.", 8), app.state()


# ------------------------------------------------------------------------------------------------------------ T17
@pytest.fixture
def built(isolated_env, tmp_path, monkeypatch):
    """One approved build in ``out/sets``, and scripted consoles that run it or the old one."""
    monkeypatch.setattr(install, "DEFAULT_BUILD_DIR", tmp_path / "out")
    build = write_new_build(tmp_path / "out" / "sets" / "auto-pack")
    list_builds(monkeypatch, tmp_path, build)
    sims: list[Sim] = []

    def console(*, new: bool):
        running = bytes.fromhex(build.sha256[:8]) if new else OLD4
        sim = Sim(running=running, build=NEW_BUILD if new else OLD_BUILD)
        sims.append(sim)
        return sim

    yield build, console
    for sim in sims:
        sim.stop()


def record_app(make, sims: dict) -> App:
    acts = {"target": lambda cid: sims[cid].target() if cid in sims else None,
            "link_factory": lambda target: link.Link(target, clock=WaitClock(SCALE), io_timeout=5.0, neutral_step=lambda: 3)}
    app = make(acts=acts)
    assert app.shows("more")
    app.click("more")
    assert app.shows("record")
    app.click("record")
    return app


def ledger(cid: str = "n1"):
    return LedgerStore(config.console_state_dir(cid)).read()


def test_t17_the_record_card_writes_the_terminals_row(make, built):
    build, console = built
    LedgerStore(config.console_state_dir("n1")).add_running(BuildRow(OLD_BUILD, OLD_SHA, FROZEN, "auto-pack", 1.0))
    app = record_app(make, {"n1": console(new=True)})
    assert app.shows("yes", 20), app.card()
    card = app.card()
    assert card["title"] == f"This console now runs build {NEW_BUILD}. Record it?"
    assert any(build.sha256[:8] in line for line in card["list"]) and any("n1" in line for line in card["list"]), card
    assert ledger().running.build == OLD_BUILD  # the question alone writes nothing
    before = time.time()
    app.click("yes")
    row = wait_until(lambda: ledger().running if ledger().running.build == NEW_BUILD else None, 20)
    assert row and (row.build, row.sha256, row.frozen_key, row.set) == (NEW_BUILD, build.sha256, FROZEN, "auto-pack") and row.at >= before, row


def test_t17_the_record_card_says_that_yes_closes_an_open_update(make, built):
    build, console = built
    store = LedgerStore(config.console_state_dir("n1"))
    old = BuildRow(OLD_BUILD, OLD_SHA, FROZEN, "auto-pack", 1.0)
    store.add_running(old)
    store.open_update(new=BuildRow(NEW_BUILD, build.sha256, FROZEN, "auto-pack", 2.0), old=old, old_sha4=OLD_SHA[:8], now=2.0,
                      step="applied", sitting=False, boot_count=5, result_file=None)
    app = record_app(make, {"n1": console(new=True)})
    assert app.shows("yes", 20), app.card()
    assert any(f"build {NEW_BUILD} is still open" in line and "it worked" in line for line in app.card()["list"]), app.card()
    app.click("yes")
    assert wait_until(lambda: ledger().open is None, 20)


def test_t17_a_console_that_runs_another_build_gets_nothing_written(make, built):
    _, console = built
    LedgerStore(config.console_state_dir("n1")).add_running(BuildRow(OLD_BUILD, OLD_SHA, FROZEN, "auto-pack", 1.0))
    sim = console(new=False)
    app = record_app(make, {"n1": sim})
    assert wait_until(lambda: app.card().get("title") == "Nothing to record.", 20), app.card()
    assert "yes" not in app.ids() and ledger().running.build == OLD_BUILD


def test_t17_a_console_that_changed_under_the_card_gets_nothing_written(make, built):
    _, console = built
    LedgerStore(config.console_state_dir("n1")).add_running(BuildRow(OLD_BUILD, OLD_SHA, FROZEN, "auto-pack", 1.0))
    sim = console(new=True)
    app = record_app(make, {"n1": sim})
    assert app.shows("yes", 20), app.card()
    sim.running, sim.build = OLD4, OLD_BUILD
    app.click("yes")
    assert wait_until(lambda: app.card().get("title") == "Nothing was recorded.", 20), app.card()
    assert ledger().running.build == OLD_BUILD


def test_an_empty_approved_list_offers_no_record(make, isolated_env, tmp_path, monkeypatch):
    list_builds(monkeypatch, tmp_path)
    app = make()
    assert app.shows("more")
    app.click("more")
    assert app.shows("save_page") and "record" not in app.ids()
