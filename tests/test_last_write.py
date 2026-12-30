"""The note of the last write (brief UN-U3c-1b, rows N1 to N7). Each row names the change that must turn it red.

The note is what a recovery check reads, so it must be on disk before the write, never stand for a write it does not describe,
and be kept per console. Every id and value is made up; "no frame" is read from a spy on the write itself."""

from __future__ import annotations

import ast
import collections
import hashlib
import json
import stat
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from tests.fakes.cia import sd_title
from tests.link.conftest import _no_real_build_folder, fake, fakeconsole  # noqa: F401 - fixtures of the real fake console
from tests.link.test_m6c import FakeSd, Rig, make_tree, new_job
from tests.link.test_routing import anyio_backend, det  # noqa: F401 - fixtures
from tests.test_unattended_installs import Rig as TitleRig
from threeds_mcp.config import console_state_dir, state_dir, using_console
from threeds_mcp.files.treejob import scan_tree
from threeds_mcp.install.link_install import LinkTitles
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server import lastwrite
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteDecision, RouteTable

pytestmark = pytest.mark.anyio

REPO = Path(__file__).resolve().parent.parent
DATA = b"made-up bytes " * 40
UNANSWERED = link.Settled(link.ResultKind.UNKNOWN, "link_lost", "none", "made up: the write was not answered")


def slots(folder: Path | None = None) -> dict[str, dict[str, Any]]:
    return lastwrite.read(folder or state_dir())


def unwritable(folder: Path | None = None) -> None:
    """A folder where the note should be: it cannot be read, and nothing can be renamed over it."""
    (folder or state_dir()).joinpath(lastwrite.LAST_WRITE_FILE).mkdir(parents=True)


def runner_of(lk: Any = None) -> LinkRunner:
    class Lk:
        last_status = None

        def __enter__(self) -> Lk:
            return self

        def __exit__(self, *exc: object) -> None:
            return None

        def set_limit(self, end: float) -> None:
            return None

        clock = SimpleNamespace(now=lambda: 0.0)

    table = RouteTable(lambda: det(caps=0), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", b"k" * 32, 1)
    return LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=lambda t: lk or Lk())


async def run(*, effect: str | None = "a write may be under way", wrote: Any = None, marks: list[str] | None = None) -> str:
    seen = [] if marks is None else marks
    session = SimpleNamespace(mark_effect_pending=seen.append, clear_effect_pending=lambda: None, time_left_s=lambda: 30.0)

    def call(lk: Any, budget_s: float) -> link.Settled:
        seen.append("sent")
        return link.Settled(link.ResultKind.OK, "ok", "console_reply")

    result = await runner_of().run(session, "n3ds_put", "a call", call, decision=RouteDecision("link", "auto"), effect=effect, wrote=wrote,  # type: ignore[arg-type]
                                   render_with=lambda s: s, notices=False)  # type: ignore[arg-type,return-value]
    return result.kind.value if isinstance(result, link.Settled) else f"{result.cls.value} {result.reason.value}"  # type: ignore[union-attr]


# ---- N1: the note is there before the write ----------------------------------------------------------------------------------------
async def test_n1_a_put_is_noted_before_its_first_frame(fake, isolated_env, tmp_path, monkeypatch):
    """Red when the note is written after the write."""
    t = Rig(fake, isolated_env, tmp_path)
    (tmp_path / "a.bin").write_bytes(DATA)
    seen: list[dict] = []

    def write(self: FsOps, path: str, data: bytes, *args: Any, **kw: Any) -> link.Settled:
        seen.append(slots()["file"])
        return UNANSWERED

    monkeypatch.setattr(FsOps, "write", write)
    assert "made up" in await t.text("n3ds_put", local=str(tmp_path / "a.bin"), path="/3ds-mcp/a.bin", route="link")
    assert [(s["what"], s["path"], s["sha256"], s["size"]) for s in seen] == [("put", "/3ds-mcp/a.bin", hashlib.sha256(DATA).hexdigest(), len(DATA))]
    assert slots()["file"]["sha256"] == seen[0]["sha256"] and stat.S_IMODE((state_dir() / lastwrite.LAST_WRITE_FILE).stat().st_mode) == 0o600


def _plan(tmp_path: Path) -> Any:
    plan, problems = scan_tree(str(make_tree(tmp_path, 3)))
    assert plan is not None, problems
    return plan


def test_n1_a_folder_copy_notes_each_file_before_it(isolated_env, tmp_path):
    """Red when a file is noted after its write, or only the first one is."""
    plan = _plan(tmp_path)
    seen: list[tuple[str, str, int]] = []

    class Sd(FakeSd):
        def write(self, dest: str, item: Any, halt: Any, progress: Any) -> link.Settled:
            noted = slots()["file"]
            seen.append((noted["path"], noted["sha256"], noted["size"]))
            assert noted["path"] == dest and noted["sha256"] == item.sha256
            return super().write(dest, item, halt, progress)

    clock = SimpleNamespace(now=lambda: 0.0, sleep=lambda s: None)
    job = new_job(plan, Sd(clock), clock)  # type: ignore[arg-type]
    job.run()
    assert job.state == "done", job.message
    assert len(seen) == len(plan.files)


def cia_rig(fake: Any, isolated_env: Path, tmp_path: Path) -> tuple[TitleRig, str]:
    t = TitleRig(fake, isolated_env, tmp_path)
    return t, t.build()


async def test_n1_an_install_is_noted_before_it(fake, isolated_env, tmp_path, monkeypatch):
    """Red when the note is written after the install."""
    t, path = cia_rig(fake, isolated_env, tmp_path)
    seen: list[dict] = []

    def install(self: LinkTitles, *args: Any, **kw: Any) -> link.Settled:
        seen.append(slots()["title"])
        return UNANSWERED

    monkeypatch.setattr(LinkTitles, "install", install)
    assert "made up" in await t.install(path)
    assert [(s["what"], s["title_id"], s["old"]) for s in seen] == [("install", sd_title(1), None)] and isinstance(seen[0]["new"], int)


# ---- N2: no note, no write ---------------------------------------------------------------------------------------------------------
async def test_n2_a_put_whose_note_fails_sends_nothing(fake, isolated_env, tmp_path, monkeypatch):
    """Red when the error is swallowed."""
    t = Rig(fake, isolated_env, tmp_path)
    (tmp_path / "a.bin").write_bytes(DATA)
    unwritable()
    sent: list[str] = []
    monkeypatch.setattr(FsOps, "write", lambda self, path, *a, **k: sent.append(path) or UNANSWERED)
    text = await t.text("n3ds_put", local=str(tmp_path / "a.bin"), path="/3ds-mcp/a.bin", route="link")
    assert text.startswith("FAILED state_dir_unusable") and sent == [], text
    assert not (state_dir() / "latch-pending.json").exists() and t.latched == []


def test_n2_a_folder_copy_whose_note_fails_stops(isolated_env, tmp_path):
    """Red when the error is swallowed."""
    plan = _plan(tmp_path)
    unwritable()
    clock = SimpleNamespace(now=lambda: 0.0, sleep=lambda s: None)
    sd = FakeSd(clock)  # type: ignore[arg-type]
    job = new_job(plan, sd, clock)
    job.run()
    assert (job.state, job.code) == ("failed", "state_dir_unusable"), job.message
    assert not sd.writes_started and not sd.dirs and not sd.files


async def test_n2_an_install_whose_note_fails_sends_nothing(fake, isolated_env, tmp_path, monkeypatch):
    """Red when the error is swallowed."""
    t, path = cia_rig(fake, isolated_env, tmp_path)
    unwritable()
    sent: list[int] = []
    monkeypatch.setattr(LinkTitles, "install", lambda self, *a, **k: sent.append(1) or UNANSWERED)
    text = await t.install(path)
    assert text.startswith("FAILED state_dir_unusable") and sent == [], text
    assert not (state_dir() / "latch-pending.json").exists()


async def test_n2_a_runner_call_whose_note_fails_marks_nothing(isolated_env):
    """Red when the mark is set before the note."""
    unwritable()
    marks: list[str] = []
    assert await run(marks=marks) == "FAILED state_dir_unusable" and marks == []


# ---- N3, N4: a forgotten caller, and a call that writes nothing --------------------------------------------------------------------
async def test_n3_an_effect_without_a_note_leaves_both_slots_unknown(isolated_env):
    """Red when the note before it stays."""
    lastwrite.note_put(state_dir(), "/3ds-mcp/a.bin", "0" * 64, 1)
    lastwrite.note_title(state_dir(), lastwrite.INSTALL, sd_title(1), None, 1)
    assert await run() == "OK"
    assert [slots()[name]["what"] for name in lastwrite.SLOTS] == ["unknown", "unknown"]


async def test_n4_a_call_that_writes_nothing_leaves_the_note(isolated_env):
    """Red when NOT_A_WRITE is not honoured."""
    assert await run(effect="put", wrote=lambda: lastwrite.note_put(lastwrite.here(), "/3ds-mcp/a.bin", "0" * 64, 1)) == "OK"
    before = slots()
    marks: list[str] = []
    assert await run(effect="launch may be under way", wrote=lastwrite.NOT_A_WRITE, marks=marks) == "OK" and marks[-1] == "sent"
    assert slots() == before and before["file"]["what"] == "put"


# ---- N5: the table of every place that marks an effect -----------------------------------------------------------------------------
NOTED, UNKNOWN, NO_WRITE = "noted", "unknown", "no write"
#: (file, function, the call): what its note says. A new place that marks an effect turns ``test_n5`` red until it is here.
TABLE = {
    ("appprobe/service.py", "ProbeService._exchange", "exchange"): UNKNOWN,
    ("appprobe/service.py", "ProbeService._hello", "exchange"): UNKNOWN,
    ("appprobe/transport_files.py", "FilesTransport._put_marker.on_sent", "mark"): UNKNOWN,
    ("files/ftpchange.py", "ftp_mkdir", "effect"): UNKNOWN,
    ("files/ftpchange.py", "ftp_rename", "effect"): UNKNOWN,
    ("files/ftpchange.py", "ftp_rm", "effect"): UNKNOWN,
    ("files/ftpchange.py", "ftp_rm_tree", "effect"): UNKNOWN,
    ("files/ftpjob.py", "_JobPut.__init__", "PutEnv"): UNKNOWN,  # drops the mark: the job itself notes it unknown first
    ("files/ftpput.py", "_Put.step4_move_old", "effect"): UNKNOWN,
    ("files/ftpput.py", "_Put.step5_move_new", "effect"): UNKNOWN,
    ("files/ftpput.py", "_Put.step7_delete_old", "effect"): UNKNOWN,
    ("files/grants.py", "build_grant_tools.n3ds_grant_folder", "run"): UNKNOWN,  # no ``wrote``: both slots unknown
    ("files/grants.py", "build_grant_tools.n3ds_grant_revoke", "run"): UNKNOWN,
    ("files/tools.py", "LinkFiles.change", "run"): UNKNOWN,
    ("files/tools.py", "ftp_change.work", "PutEnv"): UNKNOWN,
    ("files/tools.py", "build_link_file_tools.n3ds_errf_check", "run"): NO_WRITE,
    ("files/tools.py", "build_file_tools._link_run", "run"): NOTED,  # passes its caller's ``wrote`` on
    ("files/tools.py", "build_file_tools._link_put", "_link_run"): NOTED,
    ("files/tools.py", "build_file_tools._link_rm", "_link_run"): UNKNOWN,
    ("files/tools.py", "build_file_tools._link_rm_tree", "_link_run"): UNKNOWN,
    ("files/tools.py", "build_file_tools._ftp_put.work", "PutEnv"): UNKNOWN,
    ("gdb/arming.py", "LaunchArming.close_by_hand.close", "mark_effect_pending"): NO_WRITE,
    ("install/hbput.py", "LinkHbFiles._small", "run"): NOTED,
    ("install/hbput.py", "LinkHbFiles._bulk.done", "mark_effect_pending"): NOTED,  # unknown first, then the job notes each file
    ("install/hbtools.py", "build_hb_tools.n3ds_3dsx_run.send", "mark_effect_pending"): UNKNOWN,
    ("install/link_launch.py", "build_link_hooks.one", "run"): NO_WRITE,
    ("install/link_tools.py", "build_link_title_tools.n3ds_title_install.send", "run"): NOTED,  # the waiting call and the job
    ("install/link_tools.py", "build_link_title_tools.n3ds_title_delete", "run"): NOTED,
    ("server/ftprun.py", "FtpMarks.effect", "mark_effect_pending"): UNKNOWN,
    ("server/linkarm.py", "ArmLink._link_call", "run"): NO_WRITE,
    ("server/linkrun.py", "LinkRunner.run.work", "mark_effect_pending"): NOTED,
    ("server/linktools.py", "build_link_tools.n3ds_power_off.before_send", "mark_effect_pending"): NO_WRITE,  # writes no card file or title
    ("server/linktools.py", "build_link_tools.n3ds_wireless_off.run", "mark_effect_pending"): NO_WRITE,
}


def scan(root: Path) -> dict[tuple[str, str, str], list[dict[str, str]]]:
    """Every call that marks an effect or hands the mark on, with the source of its keywords."""
    found: dict[tuple[str, str, str], list[dict[str, str]]] = collections.defaultdict(list)

    def walk(node: ast.AST, names: list[str], rel: str) -> None:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names = [*names, node.name]
        if isinstance(node, ast.Call):
            func = node.func
            attr = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            marks = attr in ("mark_effect_pending", "effect") or (attr == "mark" and ast.unparse(func.value) == "effect")  # type: ignore[attr-defined]
            if marks or any(k.arg == "effect" for k in node.keywords):
                found[(rel, ".".join(names), attr)].append({str(k.arg): ast.unparse(k.value) for k in node.keywords})
        for child in ast.iter_child_nodes(node):
            walk(child, names, rel)

    for path in sorted(root.rglob("*.py")):
        walk(ast.parse(path.read_text(encoding="utf-8")), [], path.relative_to(root).as_posix())
    return dict(found)


def missing(root: Path) -> set[tuple[str, str, str]]:
    return set(scan(root)) - set(TABLE)


def test_n5_the_table_holds_every_place_that_marks_an_effect(tmp_path):
    """Red when a new place is not in the table, a row has no place left, or the code of a runner call says something else."""
    found = scan(REPO / "threeds_mcp")
    assert set(found) == set(TABLE), (set(found) - set(TABLE), set(TABLE) - set(found))
    assert all(len(calls) == 1 for calls in found.values()), {key: len(c) for key, c in found.items() if len(c) != 1}
    for key, verdict in TABLE.items():
        if key[2] != "run" or key[0] == "files/grants.py":
            continue
        wrote = found[key][0].get("wrote", "")
        assert wrote and (("NOT_A_WRITE" in wrote) == (verdict == NO_WRITE)), (key, wrote)
    (tmp_path / "new.py").write_text("def later(session):\n    session.mark_effect_pending('something new')\n", encoding="utf-8")
    assert missing(tmp_path) == {("new.py", "later", "mark_effect_pending")}


# ---- N6: the start ------------------------------------------------------------------------------------------------------------------
def test_n6_the_start_writes_none_yet_only_where_there_is_no_note(isolated_env):
    """Red when ``begin`` writes over a note."""
    lastwrite.begin(state_dir())
    assert [slots()[name]["what"] for name in lastwrite.SLOTS] == ["none", "none"]
    lastwrite.note_put(state_dir(), "/3ds-mcp/a.bin", "0" * 64, 1)
    before = slots()
    lastwrite.begin(state_dir())
    assert slots() == before
    (state_dir() / lastwrite.LAST_WRITE_FILE).write_text("not json", encoding="utf-8")
    lastwrite.begin(state_dir())
    with pytest.raises(ValueError):
        slots()
    lastwrite.note_put(state_dir(), "/3ds-mcp/a.bin", "0" * 64, 1)
    assert slots()["title"]["what"] == "unknown"  # what a damaged note held is not "nothing yet"


def test_n6_the_wiring_begins_the_note_and_it_is_no_latch(isolated_env, monkeypatch):
    """Red when ``build_wiring`` does not begin it, or the state scan reads it as a latch."""
    from tests.test_latch_classes import real_wiring  # noqa: PLC0415 - the heavy rig, for this row only
    from threeds_mcp import consoles  # noqa: PLC0415

    real_wiring(monkeypatch)
    assert slots()["file"]["what"] == "none"
    assert [(r.name, r.latched) for r in consoles.scan_state() if r.name == lastwrite.LAST_WRITE_FILE] == [(lastwrite.LAST_WRITE_FILE, False)]


# ---- N7: a second console ------------------------------------------------------------------------------------------------------------
async def test_n7_a_put_to_o3_is_noted_in_the_folder_of_o3(isolated_env, tmp_path):
    """Red when the folder of the first console is used."""
    with using_console("o3"):
        assert await run(wrote=lambda: lastwrite.note_put(lastwrite.here(), "/3ds-mcp/a.bin", "0" * 64, 1)) == "OK"
        clock = SimpleNamespace(now=lambda: 0.0, sleep=lambda s: None)
        plan = _plan(tmp_path)
        job = new_job(plan, FakeSd(clock), clock)  # type: ignore[arg-type]
    job.run()  # outside the console's block, as its own thread would
    assert job.state == "done", job.message
    noted = slots(console_state_dir("o3"))["file"]
    assert noted["path"].startswith("/3ds/") and not (state_dir() / lastwrite.LAST_WRITE_FILE).exists()
    assert json.loads((console_state_dir("o3") / lastwrite.LAST_WRITE_FILE).read_text())["file"] == noted


# ---- the word on what stood there (brief UN-FC4, F1) ----------------------------------------------------------------------
def _stat_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(FsOps, "stat", lambda self, path, budget_s=None: link.Settled(link.ResultKind.FAILED, "link_lost", "read_only"))


def _stat_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    def stat_(self: FsOps, path: str, budget_s: float | None = None) -> link.Settled:
        raise RuntimeError("made up")

    monkeypatch.setattr(FsOps, "stat", stat_)


@pytest.mark.parametrize(("there", "broken", "word"), [
    (True, None, "yes"), (False, None, "no"), (True, _stat_fails, "unknown"), (True, _stat_raises, "unknown"),
], ids=["over-a-file", "a-new-name", "the-stat-fails", "the-stat-raises"])
async def test_f1_a_put_says_what_stood_there_and_writes_in_every_case(fake, isolated_env, tmp_path, monkeypatch, there, broken, word):
    """Red when the word is not taken from the console, or a failed stat stops the write."""
    t = Rig(fake, isolated_env, tmp_path)
    if there:
        ops = t.ops()
        assert ops.write("/3ds-mcp/a.bin", b"the old file").kind is link.ResultKind.OK
        ops.link.close()
    (tmp_path / "a.bin").write_bytes(DATA)
    if broken:
        broken(monkeypatch)
    text = await t.text("n3ds_put", local=str(tmp_path / "a.bin"), path="/3ds-mcp/a.bin", route="link")
    assert text.startswith("OK") and slots()["file"]["before"] == word, text
    monkeypatch.undo()
    assert t.ops().hash("/3ds-mcp/a.bin").value == (hashlib.sha256(DATA).hexdigest(), len(DATA))


@pytest.mark.parametrize("deleted_by_the_failed_try", [False, True], ids=["plain", "a-failed-try-took-the-old-file"])
def test_f1_a_folder_copy_says_what_stood_at_each_file(isolated_env, tmp_path, deleted_by_the_failed_try):
    """Red when the folder copy writes no word, or a later try forgets the file an earlier one saw."""
    plan = _plan(tmp_path)
    clock = SimpleNamespace(now=lambda: 0.0, sleep=lambda s: None)
    words: dict[str, list[str]] = collections.defaultdict(list)
    old: list[str] = []

    class Sd(FakeSd):
        def write(self, dest: str, item: Any, halt: Any, progress: Any) -> link.Settled:
            words[dest].append(slots()["file"]["before"])
            if deleted_by_the_failed_try and dest == old[0] and len(words[dest]) == 1:
                del self.files[dest]  # the replace deleted the old file, and the try did not end well
                return link.Settled(link.ResultKind.FAILED, "not_received", "console_reply")
            return super().write(dest, item, halt, progress)

    sd = Sd(clock)  # type: ignore[arg-type]
    job = new_job(plan, sd, clock)
    old.append(f"{job.sd_folder}/{plan.files[0].rel}")
    sd.files[old[0]] = b"the old file"
    job.run()
    assert job.state == "done", job.message
    assert words.pop(old[0]) == ["yes"] * (2 if deleted_by_the_failed_try else 1)
    assert list(words.values()) == [["no"]] * (len(plan.files) - 1)
