"""tools/oneway_save.py: the script a person runs to save a console's one-way screens (brief UN-U2d-2; UNATTENDED-PLAN 3.6).

Each test names the change that must turn it red. The link is a fake; every address and picture here is made up.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from threeds_mcp.config import console_config_dir
from threeds_mcp.link import frames
from threeds_mcp.screens.image import Pixels, Region
from threeds_mcp.screens.templates import TemplateStore
from threeds_mcp.server.wiring import build_wiring

SCRIPT = Path(__file__).resolve().parents[1] / "tools" / "oneway_save.py"
WHOLE = Region(0, 0, 320, 240)


def _load():
    spec = importlib.util.spec_from_file_location("oneway_save", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


tool = _load()


def picture(shade: int) -> Pixels:
    return Pixels(320, 240, bytes([shade, shade + 1, shade + 2]) * (320 * 240))


class FakeLink:
    """A link whose ``shot_exact`` answers with ``lower``; ``opened`` holds the console ids it was opened for."""

    def __init__(self, lower: Pixels, *, late_torn: bool = False, torn: bool = False) -> None:
        self.lower, self.late_torn, self.torn = lower, late_torn, torn
        self.opened: list[str] = []
        self.asked: list[int] = []

    def __call__(self, console_id: str) -> "FakeLink":
        self.opened.append(console_id)
        return self

    def __enter__(self) -> "FakeLink":
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def shot_exact(self, screens: int):
        self.asked.append(screens)
        header = SimpleNamespace(torn=self.torn)
        return SimpleNamespace(pixels={"bottom": self.lower}, headers={"bottom": header}, late_torn=self.late_torn)


@pytest.fixture(autouse=True)
def two_consoles(isolated_env) -> None:
    for console_id, host in (("n1", "192.0.2.10"), ("o3", "192.0.2.11")):
        folder = console_config_dir(console_id)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "console.toml").write_text(f'host = "{host}"\n', encoding="utf-8")


def gate_store(console_id: str) -> TemplateStore:
    """The store the gate of ``console_id`` reads, taken from the real wiring."""

    async def no_neutral() -> None:
        raise AssertionError("nothing is sent here")

    return build_wiring(neutral=no_neutral, console_id=console_id).oneway._store


def files_of(console_id: str) -> list[str]:
    folder = gate_store(console_id).directory
    return sorted(path.name for path in folder.iterdir()) if folder.is_dir() else []


def test_save_is_what_the_gate_of_that_console_reads(capsys):
    """Red when the script writes to a folder the consoles share, or keeps only a part of the screen."""
    link = FakeLink(picture(10))
    assert tool.main(["--console", "n1", "save", "format"], connect=link) == 0
    got = gate_store("n1").load("format")
    assert (got.screen, got.region, got.pixels) == ("bottom", WHOLE, picture(10))
    assert files_of("o3") == []
    assert link.opened == ["n1"] and link.asked == [frames.SCREEN_BOTTOM]
    assert capsys.readouterr().out == "saved 'format' for n1; 1 saved\n"
    assert tool.main(["--console", "o3", "save", "update"], connect=FakeLink(picture(20))) == 0
    assert gate_store("o3").load("update").pixels == picture(20)
    assert files_of("n1") == ["format.json", "format.png"]


@pytest.mark.parametrize("flags", [{"late_torn": True}, {"torn": True}])
def test_a_torn_picture_saves_nothing(flags, capsys):
    """Red when either torn flag is not read."""
    assert tool.main(["--console", "n1", "save", "format"], connect=FakeLink(picture(10), **flags)) == 1
    assert files_of("n1") == []
    assert "torn" in capsys.readouterr().err


def test_a_picture_of_another_size_saves_nothing():
    """Red when the size is not checked."""
    small = Pixels(160, 120, bytes(160 * 120 * 3))
    assert tool.main(["--console", "n1", "save", "format"], connect=FakeLink(small)) == 1
    assert files_of("n1") == []


def test_a_failed_link_saves_nothing_and_prints_no_address(capsys):
    """Red when a link error is not caught, or its text is printed."""

    class Down(FakeLink):
        def __enter__(self):
            raise tool.link_client.LinkUnreachable("cannot connect to 192.0.2.10")

    assert tool.main(["--console", "n1", "save", "format"], connect=Down(picture(10))) == 1
    err = capsys.readouterr().err
    assert "LinkUnreachable" in err and "192.0.2" not in err
    assert files_of("n1") == []


def test_a_saved_name_is_kept_until_replace(capsys):
    """Red when a second save overwrites, or --replace does not."""
    assert tool.main(["--console", "n1", "save", "format"], connect=FakeLink(picture(10))) == 0
    again = FakeLink(picture(90))
    assert tool.main(["--console", "n1", "save", "format"], connect=again) == 1
    assert "--replace" in capsys.readouterr().err
    assert again.opened == [] and gate_store("n1").load("format").pixels == picture(10)
    assert tool.main(["--console", "n1", "save", "format", "--replace"], connect=again) == 0
    assert gate_store("n1").load("format").pixels == picture(90)


def test_list_names_a_damaged_one_and_remove_takes_both_files(capsys):
    """Red when a damaged one is hidden, a file of a removed one stays, or a link is opened."""
    for name in ("good", "cut"):
        assert tool.main(["--console", "n1", "save", name], connect=FakeLink(picture(10))) == 0
    png = gate_store("n1").directory / "cut.png"
    png.write_bytes(png.read_bytes()[:40])
    capsys.readouterr()
    idle = FakeLink(picture(10))
    assert tool.main(["--console", "n1", "list"], connect=idle) == 0
    assert capsys.readouterr().out == "cut  damaged\ngood\n"
    for name in ("good", "cut"):
        assert tool.main(["--console", "n1", "remove", name], connect=idle) == 0
    assert files_of("n1") == [] and idle.opened == []
    assert tool.main(["--console", "n1", "remove", "good"], connect=idle) == 1
    assert "no saved screen" in capsys.readouterr().err


def test_an_unknown_console_is_refused_with_the_known_ids(capsys):
    """Red when a console that is not configured gets a folder or a link."""
    link = FakeLink(picture(10))
    assert tool.main(["--console", "o9", "save", "format"], connect=link) == 1
    assert "known ids: n1, o3" in capsys.readouterr().err
    assert link.opened == []


def test_the_script_runs_by_path_and_its_help_says_how_to_stand():
    """Red when the script cannot import its package by itself, or the help drops the rule."""
    done = subprocess.run([sys.executable, str(SCRIPT), "--console", "n1", "save", "--help"], capture_output=True,
                          text=True, timeout=120, check=True)
    text = " ".join(done.stdout.split())
    assert "stop before its last yes, and leave with B" in text
