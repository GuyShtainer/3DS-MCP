"""MC-1b2 (MULTI-CONSOLE 2.5 L1 to L3, R2-S1, R2-S2): the console id on every latch path, and the reason lists under ``latch.lock``.
Ids are made up; nothing here names a real console."""

from __future__ import annotations

import ast
import json
import multiprocessing as mp
import os
from pathlib import Path

import pytest

from tests.fakes.console import make_rig
from tests.fakes.calibration import loaded
from tests.fakes.guard import FakeGuard
from threeds_mcp import config
from threeds_mcp.server import latchfiles
from threeds_mcp.server.app import assemble
from threeds_mcp.server.asyncguard import AsyncGuard
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.latchfiles import PENDING_LATCH_FILE, Entry, clear_entries, read_entries, read_latch, write_pending
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio
PACKAGE = Path(__file__).resolve().parents[1] / "threeds_mcp"
SERVER = PACKAGE / "server"


# ------------------------------------------------------------------------------------------------ R2-S1: the structural test
def _is_bare_state_dir(node: ast.expr) -> bool:
    """True for a literal ``state_dir()`` call: n1's root folder, whatever console the caller means."""
    return isinstance(node, ast.Call) and not node.args and (
        (isinstance(node.func, ast.Name) and node.func.id == "state_dir")
        or (isinstance(node.func, ast.Attribute) and node.func.attr == "state_dir"))


def _calls_without_folder() -> list[str]:
    """Every ``write_pending`` / ``read_latch`` call anywhere in ``threeds_mcp/`` (server, cli, rosalina, run, gdb ...) that names no
    folder, names a bare ``state_dir()`` as the folder, or (for ``write_pending``) names no ``console_id``. B1: ``rosalina update``
    got past a test that scanned only ``server/`` and accepted any folder."""
    bad: list[str] = []
    for path in sorted(PACKAGE.rglob("*.py")):
        if path.name == "latchfiles.py":
            continue  # the definitions and their own default
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""
            if name not in ("write_pending", "read_latch"):
                continue
            needed = 2 if name == "write_pending" else 1
            folder = node.args[needed - 1] if len(node.args) >= needed else next((k.value for k in node.keywords if k.arg == "directory"), None)
            where = f"{path.relative_to(PACKAGE).as_posix()}:{node.lineno} {name}"
            if folder is None or _is_bare_state_dir(folder):
                bad.append(where)
            elif name == "write_pending" and not any(k.arg == "console_id" for k in node.keywords):
                bad.append(f"{where} (no console_id)")
    return bad


def test_no_server_code_latch_call_without_the_folder():
    assert _calls_without_folder() == []


def test_the_structural_test_sees_a_call_without_the_folder(tmp_path):
    """The scanner itself: a bare call is found (so the test above is not vacuous)."""
    source = "from x import write_pending, read_latch\nwrite_pending('r')\nread_latch()\nwrite_pending('r', d)\nread_latch(d)\n"
    names = [n.func.id for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Call) and len(n.args) < (2 if n.func.id == "write_pending" else 1)]
    assert names == ["write_pending", "read_latch"]


# ------------------------------------------------------------------------------------------------ R2-S1: the paths
class PendingGuard(FakeGuard):
    """A fake guard with a protocol-2 guard's latch rule (only n1 is latched in the guard) and the real pending writer."""

    async def latch(self, console_id: str, reason: str, *, cls: str = "other") -> bool:
        self.latch_ids.append(console_id)
        if console_id != "n1" or not self.reachable:
            return False
        self.latch_reason = reason
        return True

    def latch_pending(self, console_id: str, reason: str, *, cls: str = "other") -> None:
        self.pending_ids.append(console_id)
        AsyncGuard().latch_pending(console_id, reason, cls=cls)


def slots(tmp_path: Path, ids=("n1", "n2", "n3")):
    """Real gates (one per id) over one shared fake guard, each in its own folder."""
    guard = PendingGuard()
    out = {}
    for cid in ids:
        rig = make_rig(loaded(tmp_path / cid, ""))
        rig.console.guard = guard
        folder = None if cid == "n1" else config.console_state_dir(cid)
        registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), directory=folder, console_id=cid)
        out[cid] = gate
    return guard, out


async def test_an_unknown_on_n2_latches_n2_and_not_n1_or_n3(isolated_env, tmp_path):
    guard, gates = slots(tmp_path)
    await gates["n2"].latch_from_task("n2", Reason.INTERNAL, "boom")
    assert guard.latch_ids == ["n2"] and guard.pending_ids == ["n2"]
    assert read_latch(config.console_state_dir("n2")) == "internal: boom"
    assert gates["n2"].latch_reason() == "internal: boom"
    assert gates["n1"].latch_reason() is None and gates["n3"].latch_reason() is None
    assert not (config.state_dir() / PENDING_LATCH_FILE).exists()  # the root record (n1's) is untouched


async def test_the_guards_one_latch_is_n1s_alone(isolated_env, tmp_path):
    """A protocol-2 guard has one latch: it is n1's, and n2's gate never reads it as its own."""
    guard, gates = slots(tmp_path, ("n1", "n2"))
    await gates["n1"].latch_from_task("n1", Reason.INTERNAL, "n1 down")
    status = await guard.status()
    assert gates["n1"].status_latch(status) == "internal: n1 down" and gates["n2"].status_latch(status) is None
    assert gates["n2"].latch_reason() is None


async def test_a_protocol_3_status_lists_one_latch_per_id(isolated_env, tmp_path):
    from dataclasses import replace

    guard, gates = slots(tmp_path, ("n1", "n2"))
    status = replace(await guard.status(), latches={"n2": "seen by the guard"})
    assert gates["n1"].status_latch(status) is None and gates["n2"].status_latch(status) == "seen by the guard"


async def test_the_guard_latch_op_names_the_console(isolated_env, monkeypatch):
    sent: list[dict] = []

    async def fake_exchange(self, request, timeout):
        sent.append(request)
        return {"ok": True, "persisted": True}

    monkeypatch.setattr(AsyncGuard, "_exchange", fake_exchange)
    guard = AsyncGuard()
    assert await guard.latch("n1", "r") is True and sent[-1] == {"op": "latch", "reason": "r"}  # protocol 2: today's op, after one status that learns the protocol
    before = len(sent)
    assert await guard.latch("n2", "r") is False and not any(r["op"] == "latch" for r in sent[before:])  # protocol 2 serves n1 alone: no latch op of any kind (id-less ones latch n1) is sent for n2
    guard.listed_ids = frozenset({"n1", "n2"})
    assert await guard.latch("n2", "why") is True and sent[-1] == {"op": "latch", "id": "n2", "reason": "why", "class": "other"}
    assert await guard.latch("n3", "x") is False and sent[-1]["id"] == "n2"  # an id the guard does not list: nothing new is sent


def test_latch_pending_goes_to_the_consoles_own_folder(isolated_env):
    AsyncGuard().latch_pending("n2", "two")
    AsyncGuard().latch_pending("n1", "one")
    assert read_latch(config.console_state_dir("n2")) == "two" and read_latch(config.state_dir()) == "one"


# ------------------------------------------------------------------------------------------------ S3: the reason list
def test_write_pending_appends_and_an_old_one_reason_file_reads_as_one(isolated_env, tmp_path):
    write_pending("first", tmp_path, console_id="n2", gid="g1")
    write_pending("second", tmp_path, console_id="n2")
    write_pending("second", tmp_path, console_id="n2")  # the same words again add nothing
    got = read_entries(tmp_path / PENDING_LATCH_FILE)
    assert [(e.text, e.id, e.gid) for e in got] == [("first", "n2", "g1"), ("second", "n2", None)]
    assert read_latch(tmp_path) == "first"  # ``reason`` stays the first, for the guard and the stray scan
    old = tmp_path / "old"
    old.mkdir()
    (old / PENDING_LATCH_FILE).write_text(json.dumps({"reason": "legacy", "pid": 1, "wall": 5.0}))
    assert read_entries(old / PENDING_LATCH_FILE) == [Entry("legacy", None, None, 5.0)]
    write_pending("added", old, console_id="n1")
    assert [e.text for e in read_entries(old / PENDING_LATCH_FILE)] == ["legacy", "added"]


def test_a_clear_removes_only_what_was_shown_and_deletes_when_empty(isolated_env, tmp_path):
    write_pending("a", tmp_path)
    shown = read_entries(tmp_path / PENDING_LATCH_FILE)
    write_pending("b", tmp_path)  # added after the list was shown
    assert clear_entries(tmp_path, shown) is True
    assert [e.text for e in read_entries(tmp_path / PENDING_LATCH_FILE)] == ["b"]
    assert clear_entries(tmp_path, read_entries(tmp_path / PENDING_LATCH_FILE)) is True
    assert not (tmp_path / PENDING_LATCH_FILE).exists()


def test_an_unreadable_pending_file_is_never_overwritten(isolated_env, tmp_path):
    (tmp_path / PENDING_LATCH_FILE).write_text("{not json")
    write_pending("late", tmp_path)
    assert (tmp_path / PENDING_LATCH_FILE).read_text() == "{not json"
    assert read_latch(tmp_path) is not None


# ------------------------------------------------------------------------------------------------ R2-S2: the lock, two processes
def _appender(folder: str, rounds: int, barrier, prefix: str) -> None:
    for i in range(rounds):
        barrier.wait()
        write_pending(f"{prefix}{i}", Path(folder), console_id="n2")


def _clearer(folder: str, rounds: int, barrier, result) -> None:
    cleared: list[str] = []
    for _ in range(rounds):
        barrier.wait()
        shown = read_entries(Path(folder) / PENDING_LATCH_FILE) or []
        clear_entries(Path(folder), shown)
        cleared.extend(e.text for e in shown)
    result.put(cleared)


def test_two_processes_one_appending_one_clearing_lose_nothing_over_200_rounds(isolated_env, tmp_path):
    ctx = mp.get_context("fork")
    barrier, result = ctx.Barrier(2), ctx.Queue()
    folder = tmp_path / "shared"
    folder.mkdir()
    rounds = 200
    procs = [ctx.Process(target=_appender, args=(str(folder), rounds, barrier, "r")),
             ctx.Process(target=_clearer, args=(str(folder), rounds, barrier, result))]
    for proc in procs:
        proc.start()
    cleared = result.get(timeout=150)
    for proc in procs:
        proc.join(timeout=30)
        assert proc.exitcode == 0
    left = [e.text for e in (read_entries(folder / PENDING_LATCH_FILE) or [])]
    written = {f"r{i}" for i in range(rounds)}
    assert set(cleared) | set(left) == written, "a reason was lost"
    assert not set(cleared) & set(left), "a cleared entry came back"
    assert not list(folder.glob("*.tmp")), "a temp file was left"


def test_a_held_lock_makes_a_write_fail_loudly_not_hang(isolated_env, tmp_path, monkeypatch):
    monkeypatch.setattr(latchfiles, "LOCK_WAIT_S", 0.05)
    monkeypatch.setattr(latchfiles.latch_lock, "__kwdefaults__", None, raising=False)
    with latchfiles.latch_lock(tmp_path):
        with pytest.raises(OSError):
            with latchfiles.latch_lock(tmp_path, wait_s=0.05):
                pass
