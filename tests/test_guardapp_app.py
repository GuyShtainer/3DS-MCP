"""The guard app itself (GUARD-APP-PLAN 6 part 3, tests 15 to 17). The two Swift files are compiled once per run into a
temporary folder. No test shows a window: ``--events``, ``--run`` and ``--picture`` draw nothing on the screen. The
engine host and ``neutral`` are a stand-in that writes down how it was run."""

from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import pwd
import signal
import subprocess
import sys
import types
from pathlib import Path

import pytest

from threeds_mcp import cli
from threeds_mcp.guardapp import build
from threeds_mcp.menubar import build as apps

ADDRESS = "MADE-UP-CONSOLE-ADDRESS"
FIVE_VARIABLES = {"HOME", "USER", "LOGNAME", "PATH", "LANG"}
ADDED_BY_THE_SYSTEM = {"__CF_USER_TEXT_ENCODING", "LC_CTYPE", "__PYVENV_LAUNCHER__"}


def _have_swiftc() -> bool:
    if sys.platform != "darwin":
        return False
    done = subprocess.run([apps.XCRUN, "--find", "swiftc"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=60, check=False)  # fmt: skip
    return done.returncode == 0


@pytest.fixture(scope="session")
def testing(tmp_path_factory) -> Path:
    if not _have_swiftc():
        pytest.skip("no swiftc here (xcode-select --install): the Swift app cannot be tried")
    exe = tmp_path_factory.mktemp("guardapp-test") / "guard-test"
    subprocess.run(apps.compile_argv(exe, "-D", "GUARD_TEST", spec=build.SPEC), stdin=subprocess.DEVNULL,
                   stdout=subprocess.PIPE, timeout=300, check=True)  # fmt: skip
    return exe


def run(exe: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    """The app, started as an agent would start it: with variables no child of the app may see."""
    env = {**os.environ, "LANG": "en_US.UTF-8", "CLAUDECODE": "1", "SECRET_TOKEN": "x"}
    return subprocess.run([str(exe), *arguments], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=60, text=True, check=False)  # fmt: skip


# --- only a real press counts (test 15) ------------------------------------------


def press(button: int, do: str, **more) -> dict:
    return {"button": button, "do": do, **more}


def test_only_a_press_by_hand_on_a_blue_button_counts(testing, tmp_path):
    """Red when a posted event, an early press, a used event or an accessibility press gives a yes."""
    steps = [
        # by hand
        press(0, "blue"), press(0, "down", number=1), press(0, "up", number=1),
        # posted by a program
        press(1, "blue"), press(1, "down", number=2, source=123), press(1, "up", number=2, source=123),
        # the mouse went down before the button was blue
        press(2, "grey"), press(2, "down", number=3), press(2, "blue"), press(2, "up", number=3),
        # as above, but told late: only the event's own time says so
        press(3, "blue"), press(3, "down", number=4, button_time="before"), press(3, "up", number=4),
        # the same event number again, on another button
        press(4, "blue"), press(4, "down", number=1), press(4, "up", number=1),
        # an accessibility press right after a real click on that spot
        press(5, "blue"), press(5, "down", number=5), press(5, "up", number=5), press(5, "ax"),
        # dragged off
        press(6, "blue"), press(6, "down", number=6), press(6, "up", number=6, inside=False),
    ]  # fmt: skip
    events = tmp_path / "events.json"
    events.write_text(json.dumps(steps))
    done = run(testing, "--events", str(events))
    assert done.returncode == 0, done.stdout + done.stderr
    said = done.stdout.splitlines()
    assert len(said) == len(steps), done.stdout
    ends: dict[int, list[str]] = {}
    for step, word in zip(steps, said, strict=True):
        if word != "nothing":
            ends.setdefault(step["button"], []).append(word)
    assert ends == {
        0: ["pressed"],
        1: ["notByHand"],
        2: ["tooEarly"],
        3: ["tooEarly"],
        4: ["usedTwice"],
        5: ["pressed", "notByHand"],
        6: ["draggedOff"],
    }


def test_a_window_that_does_not_show_takes_no_yes(testing, tmp_path):
    """Red when a yes counts on a button in no window, hidden at the press, or hidden by the time of the release."""
    steps = [
        # in no window: the button asks for itself
        press(0, "blue", window="none"), press(0, "down", number=1), press(0, "up", number=1),
        # hidden at the press, showing again at the release
        press(1, "blue"), press(1, "down", number=2, seen=False), press(1, "up", number=2, seen=True),
        # showing at the press, hidden at the release
        press(2, "blue"), press(2, "down", number=3), press(2, "up", number=3, seen=False),
    ]  # fmt: skip
    events = tmp_path / "events.json"
    events.write_text(json.dumps(steps))
    done = run(testing, "--events", str(events))
    assert done.returncode == 0, done.stdout + done.stderr
    said = [word for word in done.stdout.splitlines() if word != "nothing"]
    assert said == ["notSeen", "notSeen", "notSeen"], done.stdout


def test_the_installed_app_does_not_take_its_home_from_the_environment(testing, tmp_path, monkeypatch):
    """Red when a made-up HOME picks the settings file that names the Python to run, or reaches the app's children."""
    monkeypatch.setenv("HOME", str(tmp_path))
    home = pwd.getpwuid(os.getuid()).pw_dir
    done = run(testing, "--where")
    assert done.stdout.splitlines() == [f"{home}/.local/state/3ds-mcp/guardapp.json", home], done.stderr


# --- the host and the board (test 16) --------------------------------------------


STAND_IN = """#!{python}
import json, os, sys, time
with open({log!r}, "a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "env": sorted(os.environ)}}) + "\\n")
if sys.argv[-1] == "neutral":
    print("neutral sent to {address}")
    print("{address}", file=sys.stderr)
    sys.exit({code})
for line in {lines!r}:
    if "wait" in line:
        time.sleep(line["wait"])
        continue
    print(json.dumps(line), flush=True)
if {end!r} == "die":
    sys.exit(1)
for line in sys.stdin:
    said = json.loads(line)
    if said["t"] != "alive":
        with open({log!r}, "a") as log:
            log.write(json.dumps({{"said": said}}) + "\\n")
    if said["t"] == "click" and {end!r} == "slow":
        time.sleep(3)  # as long as a take over may take
        print(json.dumps({{"t": "result", "card": said["card"], "button": said["button"], "ok": True,
                          "text": "DONE."}}), flush=True)
    if said["t"] == "quit":
        break
if {end!r} != "die":
    print(json.dumps({{"t": "bye", "neutral_sent": True}}), flush=True)
"""


class StandIn:
    """The program the app runs instead of Python: a host that says ``lines`` and then dies or listens, and a
    ``neutral`` that ends with ``code``."""

    def __init__(self, folder: Path, lines: list[dict], end: str, code: int = 0) -> None:
        self.log = folder / "runs.jsonl"
        root = folder / "root"
        root.mkdir()
        program = folder / "python"
        program.write_text(STAND_IN.format(python=sys.executable, log=str(self.log), address=ADDRESS, code=code,
                                           lines=lines, end=end))  # fmt: skip
        program.chmod(0o700)
        self.config = folder / "guardapp.json"
        self.config.write_text(json.dumps({"v": 1, "python": str(program), "root": str(root), "source_sha": "x"}))

    def written(self, key: str) -> list:
        lines = self.log.read_text().splitlines() if self.log.exists() else []
        return [entry[key] for entry in map(json.loads, lines) if key in entry]


def faces(done: subprocess.CompletedProcess[str]) -> list[dict]:
    assert done.returncode == 0, done.stdout + done.stderr
    return [json.loads(line) for line in done.stdout.splitlines()]


def state(card: dict | None = None, headline: str = "A chat wants to use the console.", tone: str = "calm",
          note: str = "", more: int = 0) -> dict:  # fmt: skip
    return {"t": "state", "headline": headline, "tone": tone, "note": note, "more": more, "card": card}


def a_card(number: int = 1, *buttons: dict, title: str = "", body: str = "", list_: tuple = (),
           left: float | None = None) -> dict:  # fmt: skip
    return {"id": number, "kind": "x", "title": title, "body": body, "list": list(list_), "left_s": left,
            "ring": True, "buttons": list(buttons)}  # fmt: skip


def a_button(name: str, label: str, place: str = "main", yes: bool = True) -> dict:
    return {"id": name, "label": label, "yes": yes, "place": place}


NOT_NOW = a_button("not_now", "Not now", "second", False)
ASK = a_card(1, a_button("allow_120", "Allow 2 hours"), NOT_NOW, body="The chat opened at 17:23.")


@pytest.mark.parametrize(("code", "words"), [(0, "Neutral was sent."),
                                             (1, "Neutral could not be sent. Look at the console.")])  # fmt: skip
def test_a_host_that_dies_leaves_no_button_held(testing, tmp_path, code, words):
    """Red when a host ends without its goodbye and ``neutral`` is not run once, or its words reach the owner."""
    stand_in = StandIn(tmp_path, [state(ASK)], "die", code)
    done = run(testing, "--run", str(stand_in.config), "5")
    last = faces(done)[-1]
    assert (last["headline"], last["body"], last["buttons"]) == ("The guard stopped.", words, ["Start again"])
    assert stand_in.written("argv") == [["-m", "threeds_mcp", "guardapp", "host"], ["-m", "threeds_mcp", "neutral"]]
    assert ADDRESS not in done.stdout + done.stderr
    for child in stand_in.written("env"):
        assert FIVE_VARIABLES - {"USER", "LOGNAME"} <= set(child) <= FIVE_VARIABLES | ADDED_BY_THE_SYSTEM
    for path in Path(os.environ["HOME"]).rglob("*"):
        assert not path.is_file() or ADDRESS.encode() not in path.read_bytes(), path


def test_a_click_reaches_the_host_and_silence_is_not_a_yes(testing, tmp_path):
    """Red when a click carries another card or button, or a host that never answers looks like a yes; a host that
    says goodbye needs no ``neutral``."""
    stand_in = StandIn(tmp_path, [state(ASK)], "listen")
    done = run(testing, "--run", str(stand_in.config), "8", "press:allow_120", "stop", "quit")
    said = faces(done)
    assert [face["sending"] for face in said if face["sending"]][:1] == ["allow_120"]
    assert stand_in.written("said") == [{"t": "click", "card": 1, "button": "allow_120"}, {"t": "stop"},
                                        {"t": "quit"}]  # fmt: skip
    assert stand_in.written("argv") == [["-m", "threeds_mcp", "guardapp", "host"]]


def test_no_answer_in_two_seconds_is_not_counted(testing, tmp_path):
    stand_in = StandIn(tmp_path, [state(ASK)], "listen")
    done = run(testing, "--run", str(stand_in.config), "5", "press:allow_120")
    results = [face["result"] for face in faces(done) if face["result"]]
    assert results == ["NOT COUNTED. The guard did not answer."]


def test_a_take_over_may_take_three_seconds(testing, tmp_path):
    """Red when the app calls the click lost while the host still waits for unattended mode to let go."""
    card = a_card(13, a_button("take_over", "Take over"))
    stand_in = StandIn(tmp_path, [state(card, headline="Unattended mode has the console.")], "slow")
    done = run(testing, "--run", str(stand_in.config), "7", "press:take_over")
    said = faces(done)
    assert [face["result"] for face in said if face["result"]] == ["DONE."]
    assert [face["buttons"] for face in said if face["sending"]] == [["Take over"]]


# --- the cards draw whole (test 17) ----------------------------------------------


def clicked(button: str, ok: bool, text: str) -> list[dict]:
    return [{"t": "picture", "do": f"press:{button}"}, {"t": "result", "card": 1, "button": button, "ok": ok,
                                                        "text": text}]  # fmt: skip


QUESTION = a_card(7, a_button("yes", "Yes"), a_button("no", "No", "second", False),
                  title="The chat opened at 17:23 asks:", body="Run the test app once?", left=100)  # fmt: skip
LONG = ("These files may be written. " + "/3ds-mcp/fixtures/level.sav (32 768 bytes), " * 30)[:1000]
TWO_TIMES = (a_button("allow_120", "Allow 2 hours"), a_button("allow_30", "Allow 30 minutes", "second"))
PICTURES = {
    "nothing-asked": [state(headline="Ready. Nobody has time on the console.", note="Tell Claude you are ready.")],
    "a-chat-asks": [state(ASK)],
    "another-chat-has-time": [state(a_card(2, a_button("give_120", "Give it to this chat for 2 hours"), NOT_NOW,
                                           body="This takes it from the chat opened at 16:02."), tone="warn")],
    "another-chat-holds-it": [state(ASK, note="The chat opened at 16:02 still holds the console.")],
    "a-helper-asks": [state(a_card(3, a_button("let_ask", "Let it ask"), NOT_NOW, body="It gets no time."))],
    "time-running": [state(a_card(4, a_button("allow_120", "Back to 2 hours", "second"), body="Now: nothing"),
                           headline="The chat opened at 17:23 has the console until 19:40.", tone="run")],
    "bound-no-time": [state(a_card(5, *TWO_TIMES, body="The chat opened at 17:23 had it last."),
                            headline="Nobody has time on the console.")],
    "question-open": [state(QUESTION, headline="The chat opened at 17:23 asks:", tone="run")],
    "question-ran-out": [state(a_card(8, a_button("again", "I am here. Ask me again"),
                                      a_button("leave", "Leave it at no", "second", False),
                                      body="Nothing was approved."),
                               headline="Nobody answered. So the answer was no.", tone="warn")],
    "locked": [state(a_card(9, a_button("unlock", "I looked. Unlock", "alone"),
                            a_button("not_yet", "Not yet", "second", False), body="Look at the console first.",
                            list_=("A packet could not be sent.", "Unclear: a title install at 17:31.")),
                     headline="Locked. Something on the console is not clear.", tone="locked", more=3)],
    "locked-by-update": [state(a_card(10, body="Nothing to click. Claude settles it."),
                               headline="Locked until the console's update is settled.", tone="locked")],
    "nothing-reaches-the-network": [state(a_card(11, body="macOS may be blocking this app."),
                                          headline="Nothing reaches the network.", tone="locked")],
    "terminal-guard-open": [state(a_card(12, body="Close it. This app goes on by itself."),
                                  headline="An old guard window is open in a terminal.", tone="warn")],
    "unattended": [state(a_card(13, a_button("take_over", "Take over"),
                                a_button("quit", "Quit", "second", False)),
                         headline="Unattended mode has the console.", tone="warn")],
    "guard-stopped-neutral-sent": [{"t": "picture", "do": "lost"}],
    "guard-stopped-neutral-failed": [{"t": "picture", "do": "lost_failed"}],
    "longest-question": [state(a_card(14, a_button("yes", "Yes"), title="The chat asks:", body=LONG, left=120))],
    "not-counted": [state(ASK), {"t": "picture", "do": "refuse"}],
    "result-done": [state(ASK), *clicked("allow_120", True, "DONE. The chat has the console until 19:40.")],
}  # fmt: skip


def test_the_cards_draw_whole(testing, tmp_path):
    """Red when a state draws nothing, or two states draw the same. How they look is read by eye."""
    drawn = {}
    for name, lines in PICTURES.items():
        source = tmp_path / f"{name}.jsonl"
        source.write_text("".join(json.dumps(line) + "\n" for line in lines))
        picture = tmp_path / f"{name}.png"
        done = run(testing, "--picture", str(source), str(picture))
        assert done.returncode == 0, (name, done.stderr)
        data = picture.read_bytes()
        assert data.startswith(b"\x89PNG") and len(data) > 3000, name
        drawn[data] = name
    assert len(drawn) == len(PICTURES)


def test_a_keeper_card_with_two_locks_keeps_stop_on_the_smallest_screen(testing, tmp_path):
    """A7. Red when the card grows with its lines so far that the red Stop leaves a 13 inch screen."""
    locks = ("n3dsxl is locked since 17:31: a title install is not clear.", "n3ds is locked since 17:40: a packet could not be sent.")
    buttons = (a_button("take_over", "Take over"), a_button("tests", "Tests", "second", False),
               a_button("full_off", "Turn full control off", "alone", False), a_button("quit", "Quit", "second", False))  # fmt: skip
    card = a_card(15, *buttons, body="Full control is on until 28 March.", list_=locks)
    source = tmp_path / "keeper.jsonl"
    lines = [state(card, headline="Unattended mode has the console.", tone="warn", more=2), {"t": "picture", "do": "low_screen"}]
    source.write_text("".join(json.dumps(line) + "\n" for line in lines))
    width, height = drawn_size(testing, source, tmp_path / "keeper.png")
    assert height * 640 / width <= 775  # a 1440 x 900 screen, less the menu bar, the title bar and the Dock


def test_a_card_with_a_picture_draws_it(testing, tmp_path):
    """Red when the card's picture is not drawn: the saved wireless page could not be checked by eye."""
    shown = tmp_path / "shown.png"
    first = tmp_path / "first.jsonl"
    first.write_text(json.dumps(state(ASK)) + "\n")
    drawn_size(testing, first, shown)
    sizes = []
    for extra in ({}, {"picture": str(shown)}):
        source = tmp_path / f"card{len(sizes)}.jsonl"
        source.write_text(json.dumps(state({**a_card(16, NOT_NOW, title="Saved."), **extra})) + "\n")
        sizes.append(drawn_size(testing, source, tmp_path / f"card{len(sizes)}.png")[1])
    assert sizes[1] > sizes[0] + 100


def drawn_size(exe: Path, source: Path, picture: Path) -> tuple[int, int]:
    done = run(exe, "--picture", str(source), str(picture))
    assert done.returncode == 0, done.stderr
    head = picture.read_bytes()[:24]
    return int.from_bytes(head[16:20], "big"), int.from_bytes(head[20:24], "big")


# --- building and starting it (plan 5) -------------------------------------------


class Mac:
    """Every program the build would run is a fake."""

    def __init__(self, root: Path, table: str = "") -> None:
        (root / ".git").mkdir(parents=True)
        self.root = root
        self.table = table
        self.calls: list[list[str]] = []
        self.killed: list[int] = []
        self.out = io.StringIO()

    def run(self, argv, *, timeout, env=None):
        self.calls.append(argv)
        if "-o" in argv:
            Path(argv[argv.index("-o") + 1]).write_text("program")
        return subprocess.CompletedProcess(argv, 0, self.table.encode() if argv[0].endswith("ps") else b"")

    def parts(self) -> apps.Parts:
        return apps.Parts(run=self.run, system="darwin", env={"HOME": "/made/up", "CLAUDECODE": "1"}, root=self.root,
                          python="/made/up/python", kill=lambda pid, _number: self.killed.append(pid),
                          alive=lambda _pid: False, clock=lambda: 0.0, sleep=lambda _s: None, out=self.out)  # fmt: skip


def test_the_build_makes_a_dock_app_of_all_its_files(tmp_path):
    """Red when the guard app gets the icon's names, loses a source file, or has no Dock icon."""
    mac = Mac(tmp_path / "checkout")
    assert build.main("build", mac.parts()) == 0
    info = plistlib.loads((build.app_dir() / "Contents" / "Info.plist").read_bytes())
    # the engine host accepts exactly this program as its parent
    assert info["CFBundleIdentifier"] == "org.threeds-mcp.guard" and info["CFBundleExecutable"] == "3ds-mcp-guard"
    assert build.app_exe() == Path.home() / "Applications/3ds-mcp guard.app/Contents/MacOS/3ds-mcp-guard"
    assert "LSUIElement" not in info and "NSLocalNetworkUsageDescription" in info
    compiled = next(argv for argv in mac.calls if "-o" in argv)
    assert compiled[-3:] == [str(path) for path in build.source_files()]
    settings = json.loads(build.config_file().read_bytes())
    assert settings["python"] == "/made/up/python"
    baked = build.baked_source("/made/up/python", str(mac.root))
    assert settings["source_sha"] == hashlib.sha256(build.source_sha().encode() + baked.encode()).hexdigest()
    assert compiled[-4].endswith(build.BAKED_NAME)  # the two paths are compiled in
    assert build.config_file().stat().st_mode & 0o777 == 0o600
    assert not any(argv[0] == apps.OPEN for argv in mac.calls), "build opens nothing"


def test_build_and_open_end_no_running_app_without_a_change(tmp_path):
    """Red when a running guard, which may hold time on the console, is ended for nothing."""
    mac = Mac(tmp_path / "checkout")
    assert build.main("build", mac.parts()) == 0
    mac.table, mac.calls = f"  4242 {build.app_exe()}\n", []
    assert build.main("build", mac.parts()) == 0
    assert build.main("open", mac.parts()) == 0
    assert mac.killed == []
    assert [argv for argv in mac.calls if argv[0] == apps.OPEN] == [[apps.OPEN, "-g", str(build.app_dir())]]


def test_a_worktree_builds_nothing(tmp_path):
    mac = Mac(tmp_path / "checkout")
    (mac.root / ".git").rmdir()
    (mac.root / ".git").write_text("gitdir: elsewhere")
    assert build.main("build", mac.parts()) == 1
    assert mac.calls == [] and not build.app_dir().exists()


@pytest.mark.parametrize(("word", "module"), [("wait", "waitcmd"), ("host", "host")])
def test_the_command_loads_only_its_own_module(monkeypatch, word, module):
    """Parts 1 and 2 are stand-ins here: each word calls its module's ``main``."""
    stand_in = types.ModuleType(f"threeds_mcp.guardapp.{module}")
    stand_in.main = lambda: 7
    monkeypatch.setitem(sys.modules, stand_in.__name__, stand_in)
    monkeypatch.setattr(sys.modules["threeds_mcp.guardapp"], module, stand_in, raising=False)
    assert cli.main(["guardapp", word]) == 7


def test_the_paths_are_built_in_as_swift_words():
    """Red when a quote or a backslash in a path ends the Swift string, or a line break is built in."""
    text = build.baked_source('/a b/"py"', "/c\\(d)")
    assert text == 'let bakedPython = "/a b/\\"py\\""\nlet bakedRoot = "/c\\\\(d)"\n'
    with pytest.raises(apps.BuildError):
        build.baked_source("/py\n", "/root")


def test_a_quit_by_signal_ends_the_app(testing, tmp_path):
    """Red when the SIGTERM handler calls ``terminate`` from a block of the main queue: the quit's own loop then
    never gets the host's lines and the app stays (row A6)."""
    stand_in = StandIn(tmp_path, [state(ASK)], "listen")
    app = subprocess.Popen([str(testing), "--run", str(stand_in.config), "60"], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)  # fmt: skip
    try:
        assert app.stdout is not None and app.stdout.readline()
        app.send_signal(signal.SIGTERM)
        app.wait(timeout=10)
    finally:
        app.kill()
        app.wait()
    assert {"t": "quit"} in stand_in.written("said")


# --- the switches page (item mcp-357) ---------------------------------------------


def test_a_click_on_the_switches_page_goes_to_the_host_and_more_waits(testing, tmp_path):
    """Red when a page button sends no click, sends a card's number, or a "more" button counts before it is blue."""
    rows = [{"kind": "switch", "text": "Press buttons and touch", "buttons": [
        {"id": "sw:press:ask", "label": "Ask me", "yes": False, "picked": False, "off": False},
        {"id": "sw:press:on", "label": "On", "yes": True, "picked": False, "off": False},
    ]}]  # fmt: skip
    line = {**state(None), "page": {"id": 2_000_000_000, "note": "", "rows": rows}}
    stand_in = StandIn(tmp_path, [line], "listen")
    faces(run(testing, "--run", str(stand_in.config), "8", "page:sw:press:ask", "page:sw:press:on", "quit"))
    assert stand_in.written("said") == [{"t": "click", "card": 2_000_000_000, "button": "sw:press:ask"},
                                        {"t": "click", "card": 2_000_000_000, "button": "sw:press:on"},
                                        {"t": "quit"}]  # fmt: skip


def test_a_page_click_with_no_answer_in_two_seconds_is_not_counted(testing, tmp_path):
    """Red when a click on the switches page shows no word while the guard hangs (m21)."""
    rows = [{"kind": "big", "text": "Full control is ON", "buttons": [
        {"id": "full_off", "label": "Turn it off", "yes": False, "picked": False, "off": False}]}]  # fmt: skip
    line = {**state(None), "page": {"id": 2_000_000_000, "note": "", "rows": rows}}
    stand_in = StandIn(tmp_path, [line], "listen")
    said = faces(run(testing, "--run", str(stand_in.config), "5", "page:full_off"))
    assert "NOT COUNTED. The guard did not answer." in [face["page_note"] for face in said]
