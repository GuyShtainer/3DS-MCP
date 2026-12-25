"""The keeper's daily digest (brief UN-U3d-2; UNATTENDED-PLAN 4.3, rows D1 and N1).

Each test names the change that must turn it red. Every id, path and address is made up; no test sends a real message: the
keeper is ``Told``, whose phone command and banner are fakes.
"""

import json

import pytest

from threeds_mcp.server.latchlog import HISTORY_FILE
from threeds_mcp.unattended import digest
from threeds_mcp.unattended import keeper as keeper_module
from threeds_mcp.unattended import notify
from threeds_mcp.unattended.park import clear_park, write_park
from tests.test_unattended_told import Told


@pytest.fixture
def told(isolated_env, tmp_path, capsys, monkeypatch):
    monkeypatch.setattr(notify, "_SENT_UNMARKED", set())
    made = Told(tmp_path, capsys, monkeypatch)
    yield made
    made.close()


def park_lines(told, ident):
    path = told.world.folder(ident) / digest.PARK_LOG
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


# ---- G9: a park leaves one line ------------------------------------------------------


def test_a_park_leaves_one_line_and_the_latch_history_is_left_alone(told):
    """Red when the line is written at every look, or goes into the latch history."""
    told.build()
    told.latch("n1")
    write_park(told.world.folder("n1"), "app_open", clock=lambda: 1000.0)  # as the recovery writes it
    history = told.world.folder("n1") / HISTORY_FILE
    history.write_text('{"t": 1.0, "event": "latch"}\n', encoding="utf-8")
    for _ in range(20):
        told.look()
    assert park_lines(told, "n1") == [{"t": 1000.0, "reason": "app_open"}]
    assert history.read_text(encoding="utf-8") == '{"t": 1.0, "event": "latch"}\n'
    assert (told.world.folder("n1") / digest.PARK_LOG).stat().st_mode & 0o777 == 0o600
    assert park_lines(told, "o3") == []


def test_a_park_log_that_cannot_be_written_is_logged_once_and_stops_nothing(told, monkeypatch):
    """Red when the error ends the look, or is logged at every look."""
    told.build()

    def full(folder, reason, since):
        raise OSError(28, "no space")

    monkeypatch.setattr(keeper_module, "note_park", full)
    told.latch("n1")
    for _ in range(3):
        told.look()
    assert len(told.sends.phone) == 1
    assert told.log().count("the park of n1 could not be noted (error 28)") == 1
    clear_park(told.world.folder("n1"))
