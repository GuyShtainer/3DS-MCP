"""The menu bar app itself (brief UN-SW-4; UNATTENDED-SWITCH-PLAN 5, tests 11 and 12). ``Menu.swift`` is compiled once
per run into each of its two builds, in a temporary folder. No test shows an icon: ``--dump``, ``--click`` and
``--watch`` draw nothing on the screen. The reader and the commands are a stand-in that writes down how it was run."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from threeds_mcp.menubar import build
from threeds_mcp.unattended.menuline import ALIVE, Line, Row

NOT_KNOWN = "Not known: the 3ds-mcp program does not answer. Run 3ds-mcp menubar."
FIVE_VARIABLES = {"HOME", "USER", "LOGNAME", "PATH", "LANG"}
ADDED_BY_THE_SYSTEM = {"__CF_USER_TEXT_ENCODING", "LC_CTYPE", "__PYVENV_LAUNCHER__"}  # to any child, by macOS or Python


def _have_swiftc() -> bool:
    if sys.platform != "darwin":
        return False
    done = subprocess.run([build.XCRUN, "--find", "swiftc"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, timeout=60, check=False)  # fmt: skip
    return done.returncode == 0


def _compile(folder: Path, name: str, *flags: str) -> Path:
    if not _have_swiftc():
        pytest.skip("no swiftc here (xcode-select --install): the Swift app cannot be tried")
    exe = folder / name
    subprocess.run(build.compile_argv(exe, *flags), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, timeout=300,
                   check=True)  # fmt: skip
    return exe


@pytest.fixture(scope="session")
def shipped(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("menu-ship"), "menu")


@pytest.fixture(scope="session")
def testing(tmp_path_factory) -> Path:
    return _compile(tmp_path_factory.mktemp("menu-test"), "menu-test", "-D", "MENU_TEST")


def run(exe: Path, *arguments: str, timeout: float = 60,
        more: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:  # fmt: skip
    """The app, started as an agent would start it: with variables no child of the app may see."""
    env = {**os.environ, "LANG": "en_US.UTF-8", "CLAUDE_CODE_CHILD_SESSION": "1", "CLAUDECODE": "1",
           "SECRET_TOKEN": "x", **(more or {})}  # fmt: skip
    return subprocess.run([str(exe), *arguments], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, timeout=timeout, text=True, check=False)  # fmt: skip


# --- what is drawn (plan test 11) ------------------------------------------------


def row(kind: str, text: str, tick: bool | None = None, enabled: bool = True) -> dict:
    return {"kind": kind, "text": text, "tick": tick, "enabled": enabled}


SEP = row("sep", "", enabled=False)
QUIT = row("quit", "Quit this icon (the keeper goes on)")
LINES = {
    "on": (
        Line("on", "3ds-mcp: on", (
            Row("click", "Unattended mode", True, ("unattended", "off", "--by", "menu")),
            Row("text", "On. Nothing is playing."),
            Row("note", "Not checked: whether the console is on."),
            Row("sep"),
            Row("quit", QUIT["text"]),
        )),
        [row("click", "Unattended mode", True), row("text", "On. Nothing is playing."),
         row("note", "Not checked: whether the console is on.", enabled=False), SEP, QUIT],
    ),
    "off": (
        Line("off", "3ds-mcp: off", (Row("click", "Unattended mode", False, ("unattended", "on", "--by", "menu")),)),
        [row("click", "Unattended mode", False)],
    ),
    "needs": (
        Line("needs", "3ds-mcp: needs you", (
            Row("text", "Switched on, but not running."),
            Row("click", "Agents may use this switch", True, ("unattended", "agents", "forbid", "--by", "menu")),
        )),
        [row("text", "Switched on, but not running."), row("click", "Agents may use this switch", True)],
    ),
    "busy": (
        Line("busy", "3ds-mcp: switching", (Row("text", "Switching."), Row("click", "Unattended mode", True))),
        [row("text", "Switching."), row("click", "Unattended mode", True, enabled=False)],
    ),
    "unknown": (
        Line("unknown", "3ds-mcp: not known", (Row("click", "Unattended mode"), Row("note", "Only the switch."))),
        [row("click", "Unattended mode", enabled=False), row("note", "Only the switch.", enabled=False)],
    ),
}  # fmt: skip
NOT_KNOWN_MENU = {"shape": "unknown", "says": NOT_KNOWN, "image": True,
                  "rows": [row("text", NOT_KNOWN), SEP, row("quit", "Quit")]}  # fmt: skip


@pytest.mark.parametrize("shape", list(LINES))
def test_dump_draws_what_it_is_given(shipped, tmp_path, shape):
    line, rows = LINES[shape]
    (tmp_path / "line").write_text(line.dumps() + "\n")
    done = run(shipped, "--dump", str(tmp_path / "line"))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == {"shape": shape, "says": line.says, "image": True, "rows": rows}


@pytest.mark.parametrize(
    "text",
    [
        "nonsense",
        ALIVE,
        '{"v":2,"shape":"on","says":"a","rows":[]}',
        '{"v":1,"shape":"green","says":"a","rows":[]}',
        '{"v":1,"shape":"on","says":"a","rows":[{"kind":"button","text":"b","tick":null}]}',
        '{"v":1,"shape":"on","says":"a","rows":[{"kind":"text","text":"b","tick":null,"run":["unattended","on"]}]}',
        '{"v":1,"shape":"on","says":"a","rows":[{"kind":"text","tick":null}]}',
    ],
)
def test_what_is_not_understood_is_not_known(shipped, tmp_path, text):
    """Red when a line of another version or shape is drawn as if it were understood."""
    (tmp_path / "line").write_text(text)
    done = run(shipped, "--dump", str(tmp_path / "line"))
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == NOT_KNOWN_MENU


@pytest.mark.parametrize(
    "arguments",
    [
        ["--click", "0", "--config", "c"],
        ["--watch", "1", "--config", "c"],
        ["--show", "1", "--config", "c"],
        ["--dump"],
        ["--dump", "a", "b"],
        ["--dump", "/made/up/no-such-file"],
        ["--help"],
    ],
)
def test_the_shipped_app_takes_dump_only(shipped, arguments):
    """Red when the installed app can be clicked, or shown, by argument."""
    done = run(shipped, *arguments, timeout=20)
    assert (done.returncode, done.stdout) == (2, "")


# --- the reader and the clicks (plan test 12) ------------------------------------

STAND_IN = """#!{python}
import json, os, signal, sys, time
with open({log!r}, "a") as log:
    log.write(json.dumps({{"argv": sys.argv[1:], "cwd": os.getcwd(), "env": dict(os.environ)}}) + "\\n")
if sys.argv[1:] == ["-m", "threeds_mcp", "unattended", "watch"]:
    if {deaf!r}:
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for wait, line in {script!r}:
        time.sleep(wait)
        print(line, flush=True)
    time.sleep({stays!r})
else:
    print("output that nobody reads")
    time.sleep({takes!r})
    sys.exit({code!r})
"""


class StandIn:
    """The program the app runs instead of Python. ``script``: (seconds to wait, line) pairs that its reader prints,
    after which it stays for ``stays`` seconds."""

    def __init__(self, folder: Path, script: list[tuple[float, str]], stays: float = 60, *, takes: float = 1,
                 code: int = 0, deaf: bool = False) -> None:  # fmt: skip
        self.log = folder / "runs.jsonl"
        self.root = folder / "root"
        self.root.mkdir()
        program = folder / "python"
        program.write_text(STAND_IN.format(python=sys.executable, log=str(self.log), script=script, stays=stays,
                                           takes=takes, code=code, deaf=deaf))
        program.chmod(0o700)
        self.config = folder / "menubar.json"
        self.config.write_text(json.dumps({"v": 1, "python": str(program), "root": str(self.root), "source_sha": "x"}))

    def runs(self) -> list[dict]:
        return [json.loads(line) for line in self.log.read_text().splitlines()] if self.log.exists() else []


CLICKABLE = Line("off", "off", (
    Row("click", "Unattended mode", False, ("unattended", "on", "--by", "menu")),
    Row("click", "Agents may use this switch", True, ("unattended", "agents", "forbid", "--by", "menu")),
    Row("click", "greyed", False),
    Row("text", "text"),
    Row("note", "note"),
    Row("sep"),
)).dumps()  # fmt: skip
WATCH = ["-m", "threeds_mcp", "unattended", "watch"]


def test_click_runs_the_row_with_a_clean_environment(testing, tmp_path):
    """Red when a click runs something else, or a child of the app sees the caller's variables."""
    stand_in = StandIn(tmp_path, [(0, CLICKABLE)])
    done = run(testing, "--click", "0", "--config", str(stand_in.config))
    assert done.returncode == 0, done.stdout + done.stderr
    assert "clicked [true]" in done.stdout and "output that nobody reads" not in done.stdout
    watch, command = stand_in.runs()
    assert watch["argv"] == WATCH
    assert command["argv"] == ["-m", "threeds_mcp", "unattended", "on", "--by", "menu"]
    for child in (watch, command):
        assert Path(child["cwd"]) == stand_in.root.resolve()
        assert FIVE_VARIABLES & set(os.environ) <= set(child["env"])
        assert set(child["env"]) <= FIVE_VARIABLES | ADDED_BY_THE_SYSTEM
        assert child["env"]["HOME"] == os.environ["HOME"]


def test_click_on_a_greyed_row_runs_nothing(testing, tmp_path):
    """Red when a greyed row, a text, a note or a separator can be clicked."""
    stand_in = StandIn(tmp_path, [(0, CLICKABLE)])
    done = run(testing, "--click", "2,3,4,5", "--config", str(stand_in.config))
    assert "clicked [false, false, false, false]" in done.stdout, done.stdout + done.stderr
    assert done.returncode == 1
    assert [entry["argv"] for entry in stand_in.runs()] == [WATCH]


SWITCH_AND_SETTING = Line("busy", "switching", (
    Row("click", "Unattended mode", False, ("unattended", "on", "--by", "menu")),
    Row("click", "Unattended mode", True, ("unattended", "off", "--by", "menu")),
    Row("click", "Agents may use this switch", True, ("unattended", "agents", "forbid", "--by", "menu")),
)).dumps()  # fmt: skip


@pytest.mark.parametrize(
    ("clicks", "words"),
    [("0,0", ["on"]), ("2,2", ["agents"]), ("0,2", ["agents", "on"]), ("0,1", ["off", "on"]),
     ("2,1", ["agents", "off"])],
)  # fmt: skip
def test_one_command_at_a_time(testing, tmp_path, clicks, words):
    """One of a kind at a time. Red when a second `on` or setting starts while the first runs, or `off` or the setting
    waits for another command."""
    stand_in = StandIn(tmp_path, [(0, SWITCH_AND_SETTING)])
    done = run(testing, "--click", clicks, "--config", str(stand_in.config))
    assert done.returncode == 0, done.stdout + done.stderr
    assert sorted(entry["argv"][3] for entry in stand_in.runs()[1:]) == words


@pytest.mark.parametrize(("code", "said"), [(1, True), (0, False)])
def test_a_command_that_fails_is_said(testing, tmp_path, code, said):
    """Red when a click that did nothing leaves the menu as it was."""
    stand_in = StandIn(tmp_path, [(0, CLICKABLE)], code=code)
    done = run(testing, "--click", "0", "--config", str(stand_in.config))
    last = json.loads(done.stdout.splitlines()[-1] if said else done.stdout.splitlines()[-2])
    assert (last["rows"][0]["text"] == "The last click did not work.") is said, done.stdout
    assert ("The last click did not work." in done.stdout) is said


@pytest.mark.real_time
@pytest.mark.parametrize("deaf", [False, True])
def test_a_reader_that_hangs_is_ended_and_another_started(testing, tmp_path, deaf):
    """Red when a silent reader stays: the question mark would be up for ever. ``deaf``: it ignores SIGTERM. The test
    build ends it after 3 s of silence (the shipped app: 60), and kills it 5 s after that."""
    stand_in = StandIn(tmp_path, [(0, CLICKABLE)], deaf=deaf)
    seconds = 11 if deaf else 6
    done = run(testing, "--watch", str(seconds), "--config", str(stand_in.config),
               more={"MENU_SILENCE_END_S": "3"})  # fmt: skip
    menus = drawn(done.stdout)
    assert [shape for _, shape in menus][:4] == ["unknown", "off", "unknown", "off"], done.stdout
    assert len(stand_in.runs()) >= 2
    assert menus[2][0] >= (8 if deaf else 3)


def drawn(output: str) -> list[tuple[float, str]]:
    """(seconds since the start, shape) of every menu that was drawn."""
    menus = []
    for line in output.splitlines():
        seconds, menu = line.split(" ", 1)
        menus.append((float(seconds), json.loads(menu)["shape"]))
    return menus


@pytest.mark.parametrize("config", [None, "{}", '{"v":1,"python":"/made/up/python","root":"/","source_sha":"x"}'])
def test_no_reader_is_not_known(testing, tmp_path, config):
    """No ``menubar.json``, one that is not understood, or a Python that is gone."""
    if config is not None:
        (tmp_path / "menubar.json").write_text(config)
    done = run(testing, "--watch", "2", "--config", str(tmp_path / "menubar.json"))
    assert done.returncode == 0, done.stderr
    assert [shape for _, shape in drawn(done.stdout)] == ["unknown"]
    assert json.loads(done.stdout.split(" ", 1)[1]) == NOT_KNOWN_MENU


def test_a_line_that_is_not_understood_after_a_good_one(testing, tmp_path):
    """Red when the last good menu stays up, also when a sign of life follows."""
    stand_in = StandIn(tmp_path, [(0, CLICKABLE), (0.5, '{"v":2}'), (0.5, ALIVE)])
    done = run(testing, "--watch", "3", "--config", str(stand_in.config))
    assert [shape for _, shape in drawn(done.stdout)] == ["unknown", "off", "unknown"], done.stdout


def test_one_more_copy_ends_at_once(testing, tmp_path):
    stand_in = StandIn(tmp_path, [(0, CLICKABLE)])
    first = subprocess.Popen([str(testing), "--watch", "6", "--config", str(stand_in.config)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)  # fmt: skip
    try:
        assert first.stdout is not None and first.stdout.readline()  # it runs, so it has its lock
        began = time.monotonic()
        second = run(testing, "--watch", "6", "--config", str(stand_in.config), timeout=20)
        assert (second.returncode, second.stdout) == (0, "")
        assert time.monotonic() - began < 5 and first.poll() is None
    finally:
        first.kill()
        first.communicate(timeout=20)


@pytest.mark.real_time
def test_a_dead_reader_is_started_again_after_1_and_5_s(testing, tmp_path):
    """Red when a dead reader leaves its last menu up, or is not started again, or at once and without end."""
    stand_in = StandIn(tmp_path, [(0, CLICKABLE), (0.5, ALIVE)], stays=0)
    done = run(testing, "--watch", "11", "--config", str(stand_in.config))
    menus = drawn(done.stdout)
    assert [shape for _, shape in menus] == ["unknown", "off"] + ["unknown", "off"] * 2 + ["unknown"], done.stdout
    assert len(stand_in.runs()) == 3  # at 0 s, 1 s after its end, 5 s after the next end; then 30 s
    ended, again, ended_again, third = (menus[i][0] for i in (2, 3, 4, 5))
    assert again - ended >= 1 and third - ended_again >= 5


@pytest.mark.real_time
def test_twenty_silent_seconds_are_not_known(testing, tmp_path):
    """Red when a silent reader's last menu stays up, or a sign of life does not count."""
    stand_in = StandIn(tmp_path, [(0, CLICKABLE), (10, ALIVE), (23, ALIVE)])
    done = run(testing, "--watch", "36", "--config", str(stand_in.config), timeout=90)
    menus = drawn(done.stdout)
    assert [shape for _, shape in menus] == ["unknown", "off", "unknown", "off"], done.stdout
    assert 29.5 <= menus[2][0] < 33  # 20 s after the sign of life at 10 s, not after the menu at 0 s
    assert len(stand_in.runs()) == 1
