"""The two small scripts of the first keeper sitting (brief UN-FC3, steps 4 and 5): tools/worst_block.py and
tools/park_message_try.py.

Each test names the change that must turn it red. The link and the phone are fakes; every address and picture is made up.
"""

from __future__ import annotations

import ast
import importlib.util
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.config import console_config_dir, console_state_dir
from threeds_mcp.screens.image import Pixels
from threeds_mcp.unattended import notify, park

TOOLS = Path(__file__).resolve().parents[1] / "tools"


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name, TOOLS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


worst_tool = _load("worst_block")
park_tool = _load("park_message_try")


@pytest.fixture(autouse=True)
def two_consoles(isolated_env) -> None:
    for console_id, host in (("n1", "192.0.2.10"), ("o3", "192.0.2.11")):
        folder = console_config_dir(console_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "console.toml").write_text(f'host = "{host}"\n', encoding="utf-8")


def state_files(console_id: str) -> dict[str, bytes]:
    """Every file of the console's state folder with its bytes."""
    folder = console_state_dir(console_id)
    if not folder.is_dir():
        return {}
    return {str(path.relative_to(folder)): path.read_bytes() for path in sorted(folder.rglob("*")) if path.is_file()}


# ---- worst_block.py --------------------------------------------------------------------------------------------------
def lower(block: int = 0) -> Pixels:
    """A flat lower screen; ``block`` makes the 20 by 20 square at (40, 60) that much brighter."""
    data = bytearray([100]) * (320 * 240 * 3)
    for y in range(60, 80):
        data[(y * 320 + 40) * 3 : (y * 320 + 60) * 3] = bytes([100 + block]) * 60
    return Pixels(320, 240, bytes(data))


class FakeLink:
    """A link whose ``shot_exact`` hands out ``pictures`` in turn; ``opened`` holds the console ids it was opened for."""

    def __init__(self, *pictures: Pixels, torn: bool = False) -> None:
        self.pictures, self.torn = list(pictures), torn
        self.opened: list[str] = []

    def __call__(self, console_id: str) -> "FakeLink":
        self.opened.append(console_id)
        return self

    def __enter__(self) -> "FakeLink":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def shot_exact(self, _screens: int):
        header = SimpleNamespace(torn=self.torn)
        return SimpleNamespace(pixels={"bottom": self.pictures.pop(0)}, headers={"bottom": header}, late_torn=False)


@pytest.mark.parametrize(
    ("block", "line"),
    [
        (0, "o3: worst block 0.0, limit 12.0: a look passes\n"),
        (12, "o3: worst block 12.0, limit 12.0: a look passes\n"),
        (13, "o3: worst block 13.0, limit 12.0: a look will ask again\n"),
    ],
)
def test_the_worst_block_of_two_pictures(capsys, block, line):
    """W1. Red when: the mean of the whole screen is printed, or the limit itself counts as over."""
    link, slept = FakeLink(lower(), lower(block)), []
    assert worst_tool.main(["--console", "o3"], connect=link, sleep=slept.append) == 0
    assert capsys.readouterr().out == line
    assert slept == [5] and link.opened == ["o3", "o3"]


@pytest.mark.parametrize("seconds", ["0", "61"])
def test_the_pause_stays_between_1_and_60_seconds(seconds):
    """W1. Red when: a pause outside the range is taken."""
    link = FakeLink()
    with pytest.raises(SystemExit) as stopped:
        worst_tool.main(["--console", "o3", "--seconds", seconds], connect=link, sleep=lambda _s: None)
    assert stopped.value.code == 2 and link.opened == []


def test_the_worst_block_reads_only(capsys):
    """W2. Red when: a picture is saved, a torn picture gives a number, or a link is opened for an unknown id."""
    park.save_park(console_state_dir("o3"), park.ParkRecord("app_open", 1.0))
    before = state_files("o3")
    assert worst_tool.main(["--console", "o3"], connect=FakeLink(lower(), lower(13)), sleep=lambda _s: None) == 0
    assert worst_tool.main(["--console", "o3"], connect=FakeLink(lower(), torn=True), sleep=lambda _s: None) == 1
    assert state_files("o3") == before

    link = FakeLink()
    capsys.readouterr()
    assert worst_tool.main(["--console", "n7"], connect=link, sleep=lambda _s: None) == 1
    said = capsys.readouterr()
    assert said.out == "" and "n7" not in said.err and link.opened == []


# ---- park_message_try.py ---------------------------------------------------------------------------------------------
def test_a_test_pause_sends_the_message_of_a_wait_for_a_person(capsys):
    """T1. Red when: another reason is written, or the park comes marked as told."""
    assert park_tool.main(["--console", "o3"]) == 0
    assert capsys.readouterr().out == (
        "test pause on o3 written; a running keeper sends the message. It ends when a person has opened and closed "
        "3ds-mcp guard. This script cannot remove it.\n")
    folder = console_state_dir("o3")
    record = park.read_park(folder)
    assert (record.reason, record.detail, record.notified) == ("latched_wait", "test pause", False)
    assert abs(record.since - time.time()) < 60

    sent: list[list[str]] = []

    def phone(argv, **_kwargs):
        sent.append(argv)
        return SimpleNamespace(returncode=0)

    assert notify.notify_once(folder, "o3", ["/made/up/phone"], run=phone) is True
    texts = [argv[-1] for argv in sent if argv[0] == "/made/up/phone"]
    assert len(texts) == 1 and texts[0].startswith("3ds-mcp: console o3 parked (latched_wait).")


def _park(folder: Path, reason: str, **kwargs) -> None:
    park.save_park(folder, park.ParkRecord(reason, 100.0, **kwargs))


def _file(folder: Path, name: str, data: bytes) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_bytes(data)
    os.chmod(folder / name, 0o600)


@pytest.mark.parametrize(
    ("put", "why"),
    [
        (lambda folder: _park(folder, "recover_cap"), "it is paused already (recover_cap)"),
        (lambda folder: _park(folder, "debugger_stopped"), "it is paused already (debugger_stopped)"),
        (lambda folder: _park(folder, "latched_wait", notified=True), "it is paused already (latched_wait)"),
        (lambda folder: _file(folder, "parked.json", b"not json"), "it is paused already (park_file_unreadable)"),
        (lambda folder: _file(folder, "latch.json", b"{}"), "it is latched"),
        (lambda folder: _file(folder, "latch-pending.json", b"{}"), "it is latched"),
    ],
    ids=["recover_cap", "debugger_stopped", "told_latched_wait", "broken_park", "latch", "latch_pending"],
)
def test_a_test_pause_never_covers_a_real_one(capsys, put, why):
    """T2. Red when: ``write_park`` is used (it replaces a pause), or one of the two checks is out."""
    put(console_state_dir("o3"))
    before = state_files("o3")
    assert before
    assert park_tool.main(["--console", "o3"]) == 1
    said = capsys.readouterr()
    assert said.out == "" and why in said.err
    assert state_files("o3") == before


def test_a_test_pause_for_an_unknown_console_writes_nothing(capsys):
    """T2. Red when: the id is not checked, so a folder is made for any text."""
    assert park_tool.main(["--console", "n7"]) == 1
    assert "n7" not in capsys.readouterr().err
    assert not console_state_dir("n7").exists()


def test_the_test_pause_script_has_no_way_to_remove():
    """T3. Red when: an option is added, or the script can remove, rename or overwrite a park."""
    tree = ast.parse((TOOLS / "park_message_try.py").read_text(encoding="utf-8"))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    names |= {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    names |= {alias.name for node in ast.walk(tree) if isinstance(node, (ast.Import, ast.ImportFrom)) for alias in node.names}
    assert not names & {"clear_park", "write_park", "unlink", "remove", "rename", "replace"}
    options = [option for action in park_tool._parser()._actions for option in action.option_strings]
    assert sorted(options) == ["--console", "--help", "-h"]
    assert all(action.option_strings for action in park_tool._parser()._actions)
