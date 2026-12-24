"""The bound on the restarts of the recovery job (brief UN-U3c-2, rows B1 to B6).

The ``Fake`` of the freeze tests stands for the console and latches are written by ``write_pending`` in ``tmp_path``. Each test
names the change that must turn it red."""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from tests.test_unattended_freeze import OK, Fake, status
from threeds_mcp.link import client as link
from threeds_mcp.server.latchfiles import GUARD_LATCH_FILE, PENDING_LATCH_FILE, clear_entries, read_entries, write_pending
from threeds_mcp.unattended import maint, restartbound


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "n1"
    path.mkdir()
    return path


def latch(folder: Path, text: str = "guard: the input stalled") -> None:
    write_pending(text, folder, console_id="n1", cls="input")


def bound(folder: Path, settled: link.Settled = OK) -> Fake:
    fake = Fake(folder, status(), settled=settled)
    assert restartbound.bounded(fake.parts) is fake.parts
    return fake


def ask(fake: Fake, boot_count: int) -> str:
    return fake.parts.reboot(False, boot_count).code


def record(folder: Path) -> dict:
    return json.loads((folder / restartbound.RECORD_FILE).read_text(encoding="utf-8"))


def serials(folder: Path) -> list[str]:
    return [entry.serial for entry in read_entries(folder / PENDING_LATCH_FILE)]


def test_b1_two_restarts_for_one_latch(folder):
    """Red when the count is not kept."""
    latch(folder)
    fake = bound(folder)
    assert [ask(fake, boot) for boot in (7, 8, 9)] == ["ok", "ok", "restart_bound"]
    assert len(fake.reboots) == 2
    assert record(folder) == {"serials": serials(folder), "boot": 8, "count": 2}
    assert stat.S_IMODE((folder / restartbound.RECORD_FILE).stat().st_mode) == 0o600


def test_b2_a_persons_start_gives_the_restarts_back(folder):
    """Red when ``boot`` is not compared."""
    latch(folder)
    fake = bound(folder)
    assert [ask(fake, boot) for boot in (7, 8, 9)][-1] == "restart_bound"
    assert ask(fake, 10) == "ok"
    assert record(folder)["count"] == 1 and record(folder)["boot"] == 10


def test_b3_another_latch_starts_anew(folder):
    """Red when the serials are not compared."""
    latch(folder)
    fake = bound(folder)
    assert [ask(fake, boot) for boot in (7, 8, 9)][-1] == "restart_bound"
    assert clear_entries(folder, read_entries(folder / PENDING_LATCH_FILE))
    latch(folder)
    assert ask(fake, 9) == "ok"
    assert record(folder) == {"serials": serials(folder), "boot": 9, "count": 1}


def test_b4_a_record_that_cannot_be_written_sends_nothing(folder):
    """Red when the send comes first."""
    latch(folder)
    fake = bound(folder)
    folder.chmod(0o500)  # latch.lock is there already: only the new file cannot be made
    try:
        settled = fake.parts.reboot(False, 7)
    finally:
        folder.chmod(0o700)
    assert (settled.kind, settled.code) == (link.ResultKind.REFUSED, "restart_bound")
    assert fake.reboots == [] and not (folder / restartbound.RECORD_FILE).exists()


@pytest.mark.parametrize("damage", ["{", "[1]", '{"serials": [], "boot": 7}', '{"serials": [], "boot": "7", "count": 0}'])
def test_b4_a_damaged_record_sends_nothing(folder, damage):
    """Red when damage reads as "none"."""
    latch(folder)
    (folder / restartbound.RECORD_FILE).write_text(damage, encoding="utf-8")
    fake = bound(folder)
    assert ask(fake, 7) == "restart_bound" and fake.reboots == []
    assert ask(fake, 7) == "restart_bound" and fake.reboots == []
    assert record(folder) == {"serials": serials(folder), "boot": 6, "count": 2}
    assert ask(fake, 8) == "ok" and len(fake.reboots) == 1


@pytest.mark.parametrize("before", [0, 1], ids=["no-record", "one-counted"])
def test_b5_a_refused_send_costs_nothing(folder, before):
    """Red when the old record is not put back."""
    latch(folder)
    if before:
        assert ask(bound(folder), 6) == "ok"
    old = record(folder) if before else None
    fake = bound(folder, link._refused("changed", "made up"))  # noqa: SLF001
    assert ask(fake, 7) == "changed" and len(fake.reboots) == 1
    assert (record(folder) if (folder / restartbound.RECORD_FILE).exists() else None) == old


def test_b6_the_real_sources_bound_the_restart(folder, isolated_env):
    """Red when the wrapper is not used. The record is damaged, so nothing is asked of any link."""
    (folder / restartbound.RECORD_FILE).write_text("{", encoding="utf-8")
    parts = maint.default_sources().parts(folder, "n1")
    assert parts.reboot.__module__ == restartbound.__name__
    assert parts.reboot(False, 7).code == "restart_bound"


def test_b5b_a_proven_failure_costs_nothing(folder):
    """Red when only a REFUSED send is put back."""
    latch(folder)
    fake = bound(folder, link._failed("unreachable", "made up"))  # noqa: SLF001
    assert [ask(fake, 7) for _ in range(3)] == ["unreachable"] * 3 and len(fake.reboots) == 3
    assert not (folder / restartbound.RECORD_FILE).exists()


def sends(fake: Fake, boot_counts: tuple[int, ...]) -> list[str]:
    """For each ask, whether it was sent or held by the bound."""
    seen = []
    for boot_count in boot_counts:
        before = len(fake.reboots)
        code = ask(fake, boot_count)
        seen.append("sent" if len(fake.reboots) > before else "bound" if code == restartbound.REFUSAL else code)
    return seen


def test_b7_one_start_of_a_person_is_enough(folder):
    """Red when the boot of a restart that never came is not lowered, or an UNKNOWN send is put back."""
    latch(folder)
    fake = bound(folder, link._unknown("no_reconnect", "made up"))  # noqa: SLF001
    assert sends(fake, (7, 7, 7, 7, 8)) == ["sent", "sent", "bound", "bound", "sent"]


def test_b7b_the_console_lost_its_count(folder):
    """Red when a lower count is not ours."""
    latch(folder)
    assert sends(bound(folder), (700, 701, 1, 1, 2)) == ["sent", "sent", "bound", "bound", "sent"]


def test_b8_a_latch_that_is_gone_sends_nothing(folder):
    """Red when the check for a waiting serial is dropped."""
    latch(folder)
    fake = bound(folder)
    assert clear_entries(folder, read_entries(folder / PENDING_LATCH_FILE))
    assert sends(fake, (7,)) == ["bound"]
    assert not (folder / restartbound.RECORD_FILE).exists()


def test_b9_the_guards_own_record_counts(folder):
    """Red when only the pending record is read."""
    latch(folder)
    (folder / PENDING_LATCH_FILE).rename(folder / GUARD_LATCH_FILE)
    assert sends(bound(folder), (7, 8, 9)) == ["sent", "sent", "bound"]


def test_b10_the_last_counted_boot(folder):
    """Red when it raises for a record that cannot be read."""
    assert restartbound.last_counted(folder) is None
    latch(folder)
    assert ask(bound(folder), 7) == "ok"
    assert restartbound.last_counted(folder) == 7
    (folder / restartbound.RECORD_FILE).write_text("{", encoding="utf-8")
    assert restartbound.last_counted(folder) is None
