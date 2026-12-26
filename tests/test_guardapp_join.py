"""The guard app joined (mcp-357): the two faults the terminal window showed, and the app, the host and the cards run
together. No window opens and no packet leaves the loopback address.

Fault a: each refused call makes the server disconnect and say hello again, and time given at that moment was lost.
Fault b: a yes given too early was dropped without a word."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from tests.test_guardapp_app import ASK, StandIn, faces, run, state, testing  # noqa: F401 - ``testing`` is a fixture
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.guard import GuardEngine
from threeds_mcp.guardapp import cards as cards_module
from threeds_mcp.guardapp.cards import Cards, ProcessInfo

ROOT = Path(__file__).resolve().parents[1]
SERVE = "3ds-mcp serve"
CHAT = 4242


class Chat:
    """One server process on the engine: ``hello`` and ``drop`` are what a reconnect is made of."""

    def __init__(self, engine: GuardEngine, code: str = "KQZT") -> None:
        self.engine, self.code, self.client = engine, code, None

    def hello(self) -> None:
        self.client = self.engine.register_hello(CHAT, SERVE, self.code)

    def drop(self) -> None:
        self.engine.drop_client(self.client)


class Seconds:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_cards(pause=None):
    engine = GuardEngine(lambda _packet: None, host="127.0.0.1", state=state_dir())
    clock = Seconds()
    table = {CHAT: ProcessInfo(100, 0.0), 100: ProcessInfo(1, 0.0)}  # a server long past its own start
    extra = {"pause": pause} if pause else {}
    cards = Cards(engine, clock=clock, processes=table.get, lock_holder=lambda _folder: None, **extra)
    chat = Chat(engine)
    chat.hello()
    return engine, cards, chat, clock


def test_a_reconnect_keeps_the_card_and_its_number(isolated_env):
    """Red when the moment between a server's two connections takes the card away, or a new hello makes a new card."""
    _engine, cards, chat, clock = make_cards()
    first = cards.snapshot()["card"]
    chat.drop()
    assert cards.snapshot()["card"] == first
    chat.hello()
    assert cards.snapshot()["card"] == first
    chat.drop()
    clock.now += cards_module.ABSENT_SHOWN_S
    assert cards.snapshot()["card"] is None  # a chat that does not come back is gone


def test_a_click_while_the_server_reconnects_gives_it_the_time(isolated_env):
    """Red when time given between the two connections is lost."""
    pending: list[Chat] = []

    def pause(_seconds: float) -> None:
        pending.pop().hello()

    engine, cards, chat, _clock = make_cards(pause)
    card = cards.snapshot()["card"]
    chat.drop()
    pending.append(chat)
    result = cards.click(card["id"], "allow_120")
    assert result["ok"], result
    assert engine.bound_client() is chat.client and engine.lease_remaining() > 7190


def test_another_program_under_the_same_pid_gets_nothing(isolated_env, monkeypatch):
    """Red when a hello with another code inherits the click (P6)."""
    monkeypatch.setattr(cards_module, "RECONNECT_WAIT_S", 0.05)
    engine, cards, chat, _clock = make_cards()
    card = cards.snapshot()["card"]
    chat.drop()
    Chat(engine, "WRNG").hello()
    result = cards.click(card["id"], "allow_120")
    assert not result["ok"] and result["text"].startswith("NOT GIVEN.")
    assert engine.bound_client() is None and engine.lease_remaining() is None


def test_not_now_holds_when_said_between_the_two_connections(isolated_env):
    """Red when the card a "Not now" was clicked on stays."""
    _engine, cards, chat, _clock = make_cards()
    card = cards.snapshot()["card"]
    chat.drop()
    assert cards.click(card["id"], "not_now")["ok"]
    assert cards.snapshot()["card"] is None


def test_a_press_that_is_too_early_says_so_and_moves_no_button(testing, tmp_path):  # noqa: F811
    """Red when a press on a grey button shows nothing, reaches the host, or the words push the buttons elsewhere."""
    stand_in = StandIn(tmp_path, [state(ASK)], "listen")
    said = faces(run(testing, "--run", str(stand_in.config), "6", "early:allow_120", "quit"))
    before = [face for face in said if face["card"] == 1 and not face["refusal"]][-1]
    refused = [face for face in said if face["refusal"]]
    assert refused and refused[0]["refusal"] == "Not counted. Click again when the button is blue."
    assert refused[0]["rows"] == before["rows"] and len(before["rows"]) == 2
    assert stand_in.written("said") == [{"t": "quit"}]


@pytest.mark.parametrize("words", [{"note": "Another chat still holds the console."}, {"more": 1}], ids=["note", "more"])
def test_a_yes_button_that_moves_is_grey_again(testing, tmp_path, words):  # noqa: F811
    """Red when new words on the same card move a blue yes-button and it stays blue, so that a click aimed elsewhere
    counts on it."""
    stand_in = StandIn(tmp_path, [state(ASK), {"wait": 2.5}, state(ASK, **words)], "listen")
    said = faces(run(testing, "--run", str(stand_in.config), "10", "blue:allow_120", "moved:allow_120", "quit"))
    of_card = [face for face in said if face["card"] == 1]
    refused = [face for face in of_card if face["refusal"]]
    assert refused and refused[0]["refusal"] == "Not counted. Click again when the button is blue.", said
    assert refused[0]["rows"]["allow_120"] > of_card[0]["rows"]["allow_120"], "the button did not move"
    assert stand_in.written("said") == [{"t": "quit"}]


# The program the app starts instead of the venv's Python: the real host and the real cards, told that its parent may
# start it, with a loopback console. A chat is one real connection to its socket.
HOST_AND_CHAT = """#!{python}
import json, os, sys, threading, time
sys.path.insert(0, {root!r})
os.environ.update({env!r})
from threeds_mcp import guardclient
from threeds_mcp.config import guard_socket_path
from threeds_mcp.guardapp import host
import socket

def chat():
    def say(connection, **request):
        connection.sendall(json.dumps(request).encode() + b"\\n")
        return json.loads(connection.makefile("rb").readline())
    deadline = time.monotonic() + 20
    hello = dict(op="hello", pid=os.getpid(), name="3ds-mcp serve", code="KQZT")
    while time.monotonic() < deadline:  # twice: a server's second hello is a question
        try:
            connection = socket.socket(socket.AF_UNIX)
            connection.connect(str(guard_socket_path()))
            say(connection, **hello)
            time.sleep(1.5)  # long enough for the app to have seen it
            connection.close()
            connection = socket.socket(socket.AF_UNIX)
            connection.connect(str(guard_socket_path()))
            say(connection, **hello)
            break
        except OSError:
            time.sleep(0.05)
    while time.monotonic() < deadline:
        status = guardclient.status(guard_socket_path())
        if status.get("lease_s"):
            open({log!r}, "w").write(json.dumps(status["lease_s"]))
            return
        time.sleep(0.05)

threading.Thread(target=chat, daemon=True).start()
sys.exit(host.main(host.HostParts(parent_ok=lambda: True, wanted=lambda: False, keep_awake=lambda: None,
                                  consoles=lambda: [("n1", "127.0.0.1", {port}, None)])))
"""


def test_the_app_the_host_and_the_cards_give_a_chat_its_time(testing, tmp_path, udp_receiver, isolated_env):  # noqa: F811
    """Red when the three parts do not understand each other: a card never arrives, its click gives no time, its result
    is not shown, or the app's end leaves no neutral."""
    log = tmp_path / "lease.json"
    env = {name: value for name, value in __import__("os").environ.items() if name.startswith("THREEDS_MCP_")}
    program = tmp_path / "python"
    program.write_text(HOST_AND_CHAT.format(python=sys.executable, root=str(ROOT), env=env, log=str(log),
                                            port=udp_receiver.port))  # fmt: skip
    program.chmod(0o700)
    config = tmp_path / "guardapp.json"
    config.write_text(json.dumps({"v": 1, "python": str(program), "root": str(ROOT), "source_sha": "x"}))
    said = faces(run(testing, "--run", str(config), "12", "hand:allow_30", "answered", "stop", "quit"))
    results = [face["result"] for face in said if face["result"]]
    assert results[0].startswith("DONE. The chat has the console until "), said
    assert results[-1] == "STOPPED. Neutral was sent.", said
    assert 1790 < json.loads(log.read_text()) <= 1800
    assert not Path(guard_socket_path()).exists()
