"""M6c "Folder copy": the scan and preflight, the job engine on a model of a card with a fake clock (cuts, a stall, a reboot, the
10-minute pause, cancel, UNKNOWN, the read-back proof), the streamed upload against the real console core (``fakeconsole``), the
recursive rm with the Mac's two walls (M6 re-check 3 N5, N6), and the tools end to end. Generated files only, in pytest tmp
folders; test IPs are loopback only."""

import hashlib
import json
import os
import threading
from collections import Counter
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.link.waitclock import WaitClock
from tests.fakes.screens import make_screen_rig
from tests.link._shared import KEY as FAKE_KEY
from tests.link.scripted import status_payload
from tests.link.test_m6b_fix import LOGS_POLICY, Tools, console_with
from tests.link.test_routing import SCALE, anyio_backend, det, make  # noqa: F401 - fixtures
from threeds_mcp.files import treejob
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import RM_MIN_STEP_S, RM_TREE_MAX, LinkFiles, build_file_tools, build_link_file_tools, remove_tree
from threeds_mcp.files.treejob import (
    LinkTreeOps,
    TreeFile,
    TreeJob,
    TreeJobs,
    TreePlan,
    bad_names,
    check_hash_list,
    preflight,
    scan_tree,
    tree_problems,
)
from threeds_mcp.files.treetools import build_tree_tools, parse_hash_list
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind, Settled
from threeds_mcp.link.fsops import BytesSource, FileSource, FsOps
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.linkwatch import LinkWatch
from threeds_mcp.server.wiring import Wiring
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
ROOT = "/3ds/demo"


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def blob(n: int, seed: bytes = b"seed") -> bytes:
    return (hashlib.sha256(seed).digest() * (n // 32 + 1))[:n]


def make_tree(base: Path, count: int = 5, *, nested: bool = True) -> Path:
    """``count`` generated files of 600 to 2600 bytes in a few folders, plus one empty folder."""
    root = base / "src"
    for i in range(count):
        folder = root / (f"d{i % 4}" / Path(f"s{i % 3}") if nested else Path("."))
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"f{i:03d}.bin").write_bytes(blob(600 + (i * 37) % 2000, f"file{i}".encode()))
    (root / "empty").mkdir(exist_ok=True)
    return root


class FakeClock:
    """The job's clock: sleeping only moves the number (a 10-minute pause costs no real time)."""

    def __init__(self) -> None:
        self.t = 1000.0

    def now(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += max(seconds, 0.0)


def ok(value=None) -> Settled:
    return Settled(ResultKind.OK, "ok", "model", value=value)


def lost() -> Settled:
    return Settled(ResultKind.FAILED, "link_lost", "nothing_sent", "the model's link is down")


def status_ok(**tail) -> Settled:
    fields = {"battery_pct": 80, "charging": 0, "input_arm": 0, "debugger_arm": 0, **tail}
    return ok(frames.decode_status(status_payload(tail=fields)))


class FakeSd:
    """A model of the card and the link for ``TreeJob``. ``write_script`` maps a destination to one event at the middle of its
    upload: ``("resume", s)`` (FsOps rides out ``s`` seconds and resumes inside the write), ``("not_received", s)`` (the write
    ends FAILED and the link stays down ``s`` seconds), ``("unknown",)``. ``cut_at_stat`` maps the Nth stat to a down time."""

    def __init__(self, clock: FakeClock, free: int = 1 << 30) -> None:
        self.tail: dict | None = {}  # None: the module reports no battery
        self.plugged, self.looks = False, 0
        self.clock = clock
        self.files: dict[str, bytes] = {}
        self.parts: dict[str, int] = {}
        self.dirs: set[str] = set()
        self.down_until = 0.0
        self.write_script: dict[str, tuple] = {}
        self.cut_at_stat: dict[int, float] = {}
        self.corrupt: set[str] = set()
        self.after_write = None
        self.stats = self.sent = self.grants_read = self.closed = 0
        self.writes_started: Counter[str] = Counter()
        self.calls: list[tuple[str, str]] = []
        self.free_bytes = free
        self.events: list[str] = []
        self.boot = 1  # the console's boot count; a reboot bumps it and empties the journal
        self.journal: set[tuple[int, int]] = set()  # (boot, line) of the write ops the console still remembers
        self.line = 0
        self.settles: list[str] = []  # the answer of every settle of an op: "done", "unknown"
        self.reboot_at_stat: dict[int, float] = {}
        self.fail_write: tuple[str, str] | None = None  # (code, kind): every write answers it, the link staying up

    def reboot(self, down_s: float) -> None:
        """A real reboot: boot count +1, the journal gone, the link down for ``down_s``. The card (files, part files) stays."""
        self.boot += 1
        self.journal.clear()
        self.down_until = self.clock.now() + down_s

    def settle(self, op: tuple[int, int]) -> str:
        """A settle asks about an op by (boot, line): an op of an older boot is ``unknown`` (the ring is gone, journal.c)."""
        answer = "done" if op in self.journal else "unknown"
        self.settles.append(answer)
        return answer

    def _up(self) -> Settled | None:
        return lost() if self.clock.now() < self.down_until else None

    def stat(self, path):
        if (down := self._up()) is not None:
            return down
        self.stats += 1
        if (cut := self.reboot_at_stat.pop(self.stats, None)) is not None:
            self.reboot(cut)
            self.events.append(f"reboot {cut:g}s at stat {self.stats}")
            return lost()
        if (cut := self.cut_at_stat.pop(self.stats, None)) is not None:
            self.down_until = self.clock.now() + cut
            self.events.append(f"cut {cut:g}s at stat {self.stats}")
            return lost()
        self.calls.append(("stat", path))
        if path in self.files:
            return ok(SimpleNamespace(is_dir=False, size=len(self.files[path]), name=path))
        if path in self.dirs:
            return ok(SimpleNamespace(is_dir=True, size=0, name=path))
        return Settled(ResultKind.FAILED, "not_found", "console_reply")

    def hash(self, path):
        if (down := self._up()) is not None:
            return down
        self.calls.append(("hash", path))
        if path not in self.files:
            return Settled(ResultKind.FAILED, "not_found", "console_reply")
        return ok((sha(self.files[path]), len(self.files[path])))

    def mkdir(self, path):
        if (down := self._up()) is not None:
            return down
        self.calls.append(("mkdir", path))
        self.dirs.add(path)
        return ok()

    def free(self):
        return ok((self.free_bytes, 1 << 32))

    def status(self):
        if (down := self._up()) is not None:
            return down
        return status_ok(**self.tail) if self.tail is not None else ok(frames.decode_status(status_payload(tail={"input_arm": 0, "debugger_arm": 0})))

    def on_charger(self):
        self.looks += 1
        return self.plugged

    def grants(self):
        self.grants_read += 1
        return ["/3ds"]

    def close(self):
        self.closed += 1

    def write(self, dest, file, stop, progress):
        if (down := self._up()) is not None:
            return down
        self.writes_started[dest] += 1
        self.calls.append(("write", dest))
        if self.fail_write is not None:
            return Settled(ResultKind.FAILED, self.fail_write[0], self.fail_write[1], "the model keeps answering this")
        self.line += 1
        op = (self.boot, self.line)
        self.journal.add(op)
        data = Path(file.src).read_bytes()
        start = self.parts.get(dest, 0)
        event = self.write_script.pop(dest, None)
        resumes = 0
        middle = len(data) // 2
        pos = start
        while pos < len(data):
            if stop():
                self.parts[dest] = pos
                return Settled(ResultKind.FAILED, "cancelled", "console_reply")
            if event is not None and pos >= middle:
                self.events.append(f"{event[0]} at {dest}")
                if event[0] == "unknown":
                    return Settled(ResultKind.UNKNOWN, "no_reconnect", "none", "the model lost the link in a write")
                if event[0] == "reboot":  # the console restarts mid-write: the part file stays, the op is forgotten
                    self.parts[dest] = pos
                    self.reboot(event[1])
                    self.settle(op)  # the old op is unknown to the console; the next try decides from stat and hash alone
                    return Settled(ResultKind.FAILED, "not_received", "console_reply")
                if event[0] == "not_received":
                    self.parts[dest] = pos
                    self.down_until = self.clock.now() + event[1]
                    return Settled(ResultKind.FAILED, "not_received", "console_reply")
                self.clock.sleep(event[1])  # FsOps waits for the link inside the write and resumes
                resumes += 1
                event = None
            step = min(500, len(data) - pos)
            pos += step
            self.sent += step
            progress(pos)
        self.parts.pop(dest, None)
        self.files[dest] = (bytes([data[0] ^ 1]) + data[1:]) if dest in self.corrupt else data
        if self.after_write is not None:
            self.after_write(dest)
        return ok({"size": len(data), "sha256": sha(data), "resumes": resumes})


def new_job(plan, sd, clock, *, wall=None, report_dir=None, on_unknown=None, **kw):
    return TreeJob("tree-test", plan, ROOT, sd, wall=wall or (lambda op, path, grants: None), grants=["/3ds"], clock=clock,
                   on_unknown=on_unknown, report_dir=report_dir, **kw)


def source_files(plan: TreePlan) -> dict[str, bytes]:
    return {f"{ROOT}/{f.rel}": Path(f.src).read_bytes() for f in plan.files}


@pytest.fixture
def scanned(tmp_path):
    def build(count: int = 5):
        plan, problems = scan_tree(os.path.realpath(make_tree(tmp_path, count)))
        assert plan is not None, problems
        return plan

    return build


# ---- the scan, the names and the hash list --------------------------------------------------------------------------------------
def test_scan_measures_every_file_and_lists_folders_parents_first(scanned):
    plan = scanned(8)
    assert len(plan.files) == 8 and "empty" in plan.folders and plan.total_bytes == sum(f.size for f in plan.files)
    assert [p.count("/") for p in plan.folders] == sorted(p.count("/") for p in plan.folders)
    first = plan.files[0]
    data = Path(first.src).read_bytes()
    assert first.sha256 == sha(data) and first.sha1 == hashlib.sha1(data).hexdigest() and first.size == len(data)  # noqa: S324


def test_scan_refuses_links_special_files_hard_links_and_an_empty_folder(tmp_path):
    root = tmp_path / "bad"
    root.mkdir()
    (root / "real.bin").write_bytes(b"x" * 10)
    os.symlink(root / "real.bin", root / "link.bin")
    os.link(root / "real.bin", root / "hard.bin")
    os.mkfifo(root / "pipe")
    plan, problems = scan_tree(os.path.realpath(root))
    text = " | ".join(problems)
    assert plan is None and "link.bin: is a symbolic link" in text and "pipe: is not a regular file" in text
    assert "real.bin" in text and "hard links" in text  # both names of the multiply linked file
    empty = tmp_path / "none"
    empty.mkdir()
    assert scan_tree(os.path.realpath(empty))[1] == ["the folder holds no files"]


def fake_plan(*names: str) -> TreePlan:
    return TreePlan("/x", tuple(TreeFile(n, f"/x/{n}", 1, "0" * 64, "1" * 40, 0) for n in names), ())


def test_bad_names_lists_every_one_with_its_reason():
    plan = fake_plan("good.txt", "Same.txt", "same.TXT", "trail.", "MCP~1.TXT")
    names = bad_names(plan, ROOT, lambda p: None)
    text = " | ".join(names)
    assert not any(n.startswith("good.txt") for n in names)
    assert "same.TXT: the same name as Same.txt" in text and "trail.:" in text and "MCP~1.TXT:" in text


def test_bad_names_applies_the_macs_own_wall():
    refuse = lambda p: link._refused("path_policy", "the policy never allows write")  # noqa: E731
    assert len(bad_names(fake_plan("a.txt", "b.txt"), ROOT, refuse)) == 2


def test_hash_list_names_every_difference(scanned):
    plan = scanned(3)
    listed = {f.rel: f.sha1 for f in plan.files}
    assert check_hash_list(plan, listed) == []
    gone = plan.files[0].rel
    wrong = plan.files[1].rel
    listed[wrong] = "0" * 40
    del listed[gone]
    listed["ghost.bin"] = "1" * 40
    text = " | ".join(check_hash_list(plan, listed))
    assert f"{wrong}: SHA-1 differs" in text and f"{gone}: not in the hash list" in text and "ghost.bin: in the hash list, not in the folder" in text


def test_hash_list_parser_reads_sha1sum_lines_and_refuses_a_bad_line():
    good = parse_hash_list("# c\n" + "A" * 40 + "  d0/f.bin\n\n" + "b" * 40 + " *g.bin\n")
    assert good == {"d0/f.bin": "a" * 40, "g.bin": "b" * 40}
    with pytest.raises(ValueError, match="line 2"):
        parse_hash_list("a" * 40 + "  ok\nnot a line\n")


# ---- the preflight ---------------------------------------------------------------------------------------------------------------
def run_preflight(plan, sd, wall=None):
    return preflight(plan, ROOT, sd, wall or (lambda op, path, grants: None), ["/3ds"])


def test_preflight_passes_and_counts_what_is_left_to_send(scanned):
    plan = scanned(4)
    sd = FakeSd(FakeClock())
    done = plan.files[0]
    sd.files[f"{ROOT}/{done.rel}"] = Path(done.src).read_bytes()  # one file is already there
    result = run_preflight(plan, sd)
    assert not result.problems and result.refusal is None and result.failure is None
    assert result.to_send == plan.total_bytes - done.size


def test_preflight_refuses_a_folder_that_is_not_granted_before_anything_else(scanned):
    sd = FakeSd(FakeClock())
    refuse = lambda op, path, grants: link._refused("not_granted", f"{path} is not an allowed folder")  # noqa: E731
    result = run_preflight(scanned(3), sd, refuse)
    assert result.refusal is not None and result.refusal.code == "not_granted" and not sd.calls


def test_preflight_names_a_file_the_wall_refuses(scanned):
    plan = scanned(3)
    bad = plan.files[1].rel
    wall = lambda op, path, grants: link._refused("path_policy", "no") if op == "write" and path.endswith(bad) else None  # noqa: E731
    result = run_preflight(plan, FakeSd(FakeClock()), wall)
    assert result.problems == [f"{bad}: no"]


def test_preflight_refuses_low_space_by_the_rule_remaining_plus_largest_plus_64_mib(scanned):
    plan = scanned(4)
    need = plan.total_bytes + plan.largest + 64 * 1024 * 1024
    assert not run_preflight(plan, FakeSd(FakeClock(), free=need)).problems
    result = run_preflight(plan, FakeSd(FakeClock(), free=need - 1))
    assert len(result.problems) == 1 and result.problems[0].startswith("space_low")


@pytest.mark.parametrize(("tail", "word"), [
    ({"battery_pct": 30, "charging": 0}, "battery_low"), ({"battery_pct": 30, "charging": 1}, None), ({"battery_pct": 50, "charging": 0}, None),
    ({"input_arm": 1}, "input_armed"), ({"debugger_arm": 2}, "debugger_armed"),
])
def test_tree_problems_rules(tail, word):
    status = status_ok(**tail).value
    found = tree_problems(status)
    assert (word is None and found == []) or (word is not None and len(found) == 1 and found[0].startswith(word)), found


def test_a_battery_that_is_not_reported_is_read_off_the_home_menu(tmp_path):
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 1)))
    sd = FakeSd(FakeClock())
    sd.tail = None  # the module reports the arming but no battery, as builds 5003 and 5017 do
    assert "plug sign" in " ".join(run_preflight(plan, sd).problems) and sd.looks == 1
    sd.plugged = True
    assert run_preflight(plan, sd).problems == [] and sd.looks == 2
    sd.tail = {"battery_pct": 30, "charging": 0}  # a level that is reported is never overruled by the picture, nor looked for
    assert run_preflight(plan, sd).problems[0].startswith("battery_low") and sd.looks == 2


def _top(rgb, box=(374, 4, 22, 12)):
    from threeds_mcp.screens.image import Pixels

    x, y, w, h = box
    pixels = bytearray(b"\xfe" * (400 * 240 * 3))
    for row in range(h):
        at = ((y + row) * 400 + x) * 3
        pixels[at:at + w * 3] = rgb[row * w * 3:(row + 1) * w * 3]
    return Pixels(400, 240, bytes(pixels))


def test_the_plug_sign_is_known_by_its_exact_pixels(monkeypatch):
    sign = bytes(range(256)) * 3 + bytes(22 * 12 * 3 - 768)
    monkeypatch.setitem(treejob.PLUG_SIGNS, sha(sign), "test")
    assert treejob.plug_sign(_top(sign)) == "test"
    assert treejob.plug_sign(_top(sign, (373, 4, 22, 12))) is None  # one pixel to the left
    assert treejob.plug_sign(_top(b"\x01" + sign[1:])) is None  # one byte off, as in a JPEG or a dimmed menu


def test_tree_problems_inert_paused_stalled_and_unreported_fields():
    assert tree_problems(frames.decode_status(status_payload(flags=0x2, tail={"battery_pct": 90, "charging": 0, "input_arm": 0, "debugger_arm": 0})))[0].startswith("link_inert")
    assert tree_problems(frames.decode_status(status_payload(flags=0x4, tail={"battery_pct": 90, "charging": 0, "input_arm": 0, "debugger_arm": 0})))[0].startswith("link_paused")
    assert tree_problems(frames.decode_status(status_payload(call_seconds=130, tail={"battery_pct": 90, "charging": 0, "input_arm": 0, "debugger_arm": 0})))[0].startswith("call_stalled")
    bare = " ".join(tree_problems(frames.decode_status(status_payload())))  # a console that reports nothing is not a go
    assert "battery_unreadable" in bare and "input_arm_unreadable" in bare and "debugger_arm_unreadable" in bare


# ---- the job engine (model card, fake clock) ---------------------------------------------------------------------------------
def test_a_small_job_copies_proves_and_writes_the_report(scanned, tmp_path):
    plan, clock, sd = scanned(6), FakeClock(), None
    sd = FakeSd(clock)
    report = tmp_path / "run"
    report.mkdir()
    job = new_job(plan, sd, clock, report_dir=report)
    job.run()
    snap = job.snapshot()
    assert snap["state"] == "done" and snap["files_done"] == 6 and snap["bytes_done"] == plan.total_bytes and snap["skipped"] == 0
    assert sd.files == source_files(plan) and sd.closed == 1
    assert f"{ROOT}/empty" in sd.dirs and {"/3ds", ROOT} <= sd.dirs
    body = json.loads((report / "tree-report.json").read_text())
    assert body["state"] == "done" and len(body["lines"]) == 6 and all(line["match"] and line["status"] == "written" for line in body["lines"])
    assert {line["sd_sha256"] for line in body["lines"]} == {f.sha256 for f in plan.files}
    assert not (report / "tree-report.tmp").exists()


def test_every_mkdir_and_write_goes_through_the_wall(scanned):
    plan, clock = scanned(5), FakeClock()
    sd, asked = FakeSd(clock), []

    def wall(op, path, grants):
        asked.append((op, path))
        return None

    new_job(plan, sd, clock, wall=wall).run()
    for kind, path in sd.calls:
        if kind in ("mkdir", "write"):
            assert (kind, path) in asked, (kind, path)  # nothing changed the card without a wall check first
    assert [p for op, p in asked if op == "write"] == [f"{ROOT}/{f.rel}" for f in plan.files]


def test_a_wall_refusal_midway_stops_the_job_with_nothing_more_written(scanned):
    plan, clock, sd = scanned(6), FakeClock(), None
    sd = FakeSd(clock)
    target = f"{ROOT}/{plan.files[3].rel}"
    job = new_job(plan, sd, clock, wall=lambda op, path, grants: link._refused("not_granted", "revoked") if path == target else None)
    job.run()
    assert job.state == "failed" and job.code == "not_granted" and len(sd.files) == 3 and target not in sd.files and sd.closed == 1


def test_the_big_run_with_cuts_a_stall_and_a_reboot_ends_hash_equal_and_sends_no_file_twice(tmp_path):
    plan, problems = scan_tree(os.path.realpath(make_tree(tmp_path, 200)))
    assert plan is not None, problems
    clock, sd = FakeClock(), None
    sd = FakeSd(clock)
    files = [f"{ROOT}/{f.rel}" for f in plan.files]
    sd.write_script[files[40]] = ("resume", 30)  # a cut inside a write: FsOps rides it out and resumes
    sd.write_script[files[120]] = ("resume", 20)  # a 20 s stall: closed and resumed
    sd.write_script[files[150]] = ("not_received", 15)  # a write that ends FAILED: the job waits and continues
    sd.cut_at_stat[120] = 100  # a cut between two operations
    sd.write_script[files[100]] = ("reboot", 60)  # a real reboot inside a write: boot count +1, the part file kept, the write ends FAILED (a model: the real settle is below the fake)
    sd.reboot_at_stat[330] = 90  # and another during the read-back proof
    started = clock.now()
    report = tmp_path / "run"
    report.mkdir()
    job = new_job(plan, sd, clock, report_dir=report)
    job.run()
    assert job.state == "done", job.snapshot()
    assert sd.files == source_files(plan)
    assert max(sd.writes_started.values()) == 2 and sorted(p for p, n in sd.writes_started.items() if n == 2) == sorted([files[100], files[150]])  # only the FAILED ones restarted
    assert sd.sent == plan.total_bytes  # not one byte twice: the part files were continued, the missing bytes only
    assert len(sd.events) == 6, sd.events
    assert sd.boot == 3 and not sd.journal  # two reboots; the second came after the last write, so the journal is empty
    assert sd.writes_started[files[100]] == 2  # the file was resumed from its stat and hash (the fake's own settle is a model, not a check)
    assert job.drops >= 5 and clock.now() - started >= 100 + 90 + 60 + 15 + 30 + 20
    assert sd.grants_read >= 3  # the grants are read again after each link loss
    lines = json.loads((report / "tree-report.json").read_text())["lines"]
    assert len(lines) == 200 and all(line["match"] for line in lines)


def test_a_pause_of_ten_minutes_ends_paused_and_the_same_call_continues(scanned):
    plan, clock = scanned(10), FakeClock()
    sd = FakeSd(clock)
    sd.cut_at_stat[24] = 700  # down for longer than the 10 minutes
    started = clock.now()
    job = new_job(plan, sd, clock)
    job.run()
    assert job.state == "paused" and job.code == "link_lost" and "paused, link lost" in job.message and "again" in job.message
    assert 600 <= clock.now() - started <= 604
    done_first = dict(sd.files)
    assert 0 < len(done_first) < 10
    clock.t += 200  # the link is back
    second = new_job(plan, sd, clock)
    second.run()
    assert second.state == "done" and second.skipped == len(done_first)  # the files already on the card were hash-checked and skipped
    assert sd.files == source_files(plan) and max(sd.writes_started.values()) == 1 and sd.sent == plan.total_bytes


def test_a_link_back_before_ten_minutes_does_not_pause(scanned):
    plan, clock = scanned(6), FakeClock()
    sd = FakeSd(clock)
    sd.cut_at_stat[24] = 590
    job = new_job(plan, sd, clock)
    job.run()
    assert job.state == "done" and job.drops == 1


def test_cancel_stops_at_once_keeps_the_card_as_it_is_and_still_reports(scanned, tmp_path):
    plan, clock = scanned(8), FakeClock()
    sd = FakeSd(clock)
    report = tmp_path / "run"
    report.mkdir()
    job = new_job(plan, sd, clock, report_dir=report)
    sd.after_write = lambda dest: job.cancel() if len(sd.files) == 3 else None
    job.run()
    snap = job.snapshot()
    assert snap["state"] == "cancelled" and snap["files_done"] == 3 and len(sd.files) == 3 and sd.closed == 1
    assert json.loads((report / "tree-report.json").read_text())["state"] == "cancelled"
    assert job.cancel() is None and not job.active  # a second cancel on an ended job changes nothing


def test_cancel_inside_a_write_keeps_the_part_and_the_next_run_continues_it(scanned):
    plan, clock = scanned(3), FakeClock()
    sd = FakeSd(clock)
    job = new_job(plan, sd, clock)
    inner = sd.write

    def write(dest, file, stop, progress):
        if dest.endswith(plan.files[1].rel):
            job.cancel()  # the user cancels while this file is in flight; the model sees stop() true at its first piece
        return inner(dest, file, stop, progress)

    sd.write = write
    job.run()
    assert job.state == "cancelled" and len(sd.files) == 1 and len(sd.parts) == 1
    sd.write = inner
    second = new_job(plan, sd, clock)
    second.run()
    assert second.state == "done" and sd.sent == plan.total_bytes  # the part file was continued, not sent again


def test_an_unknown_write_ends_the_job_unknown_and_latches(scanned):
    plan, clock = scanned(5), FakeClock()
    sd = FakeSd(clock)
    sd.write_script[f"{ROOT}/{plan.files[2].rel}"] = ("unknown",)
    latched: list[str] = []
    job = new_job(plan, sd, clock, on_unknown=latched.append)
    job.run()
    assert job.state == "unknown" and len(sd.files) == 2 and len(latched) == 1 and "tree-test" in latched[0]
    assert sd.writes_started.total() == 3  # nothing was sent after it


def test_an_error_after_a_send_is_unknown_and_before_any_send_is_failed(scanned):
    plan, clock = scanned(3), FakeClock()
    sd = FakeSd(clock)
    latched: list[str] = []
    broken = lambda dest, file, stop, progress: (_ for _ in ()).throw(RuntimeError("boom"))  # noqa: E731
    sd.write = broken
    job = new_job(plan, sd, clock, on_unknown=latched.append)
    job.run()
    assert job.state == "unknown" and job.code == "internal_after_send" and len(latched) == 1
    sd2 = FakeSd(clock)
    sd2.stat = lambda path: (_ for _ in ()).throw(RuntimeError("boom"))
    job2 = new_job(plan, sd2, clock, on_unknown=latched.append)
    job2.run()
    assert job2.state == "failed" and job2.code == "internal" and len(latched) == 1


def test_a_file_that_does_not_match_after_the_copy_is_failed_and_named(scanned, tmp_path):
    plan, clock = scanned(5), FakeClock()
    sd = FakeSd(clock)
    bad = plan.files[2]
    sd.corrupt.add(f"{ROOT}/{bad.rel}")
    report = tmp_path / "run"
    report.mkdir()
    job = new_job(plan, sd, clock, report_dir=report)
    job.run()
    assert job.state == "failed" and job.code == "mismatch" and bad.rel in job.message and job.mismatches == [bad.rel]
    lines = {line["path"]: line for line in json.loads((report / "tree-report.json").read_text())["lines"]}
    assert lines[bad.rel]["match"] is False and sum(1 for line in lines.values() if line["match"]) == 4


def test_a_source_that_changed_after_the_scan_is_failed_before_it_is_sent(scanned):
    plan, clock = scanned(4), FakeClock()
    sd = FakeSd(clock)
    Path(plan.files[1].src).write_bytes(b"changed")
    job = new_job(plan, sd, clock)
    job.run()
    assert job.state == "failed" and job.code == "source_changed" and len(sd.files) == 1


def test_a_target_that_is_a_file_where_a_folder_is_needed_is_failed(scanned):
    plan, clock = scanned(3), FakeClock()
    sd = FakeSd(clock)
    sd.files[ROOT] = b"x"
    job = new_job(plan, sd, clock)
    job.run()
    assert job.state == "failed" and job.code == "is_file" and not [c for c in sd.calls if c[0] == "write" or c == ("mkdir", ROOT)]


def test_status_reports_progress_rate_and_time_left(scanned):
    plan, clock = scanned(6), FakeClock()
    sd = FakeSd(clock)
    job = new_job(plan, sd, clock)
    seen = []

    def write(dest, file, stop, progress):
        clock.sleep(2)  # two seconds per file
        seen.append(job.snapshot())
        return FakeSd.write(sd, dest, file, stop, progress)

    sd.write = write
    job.run()
    mid = seen[3]
    assert mid["state"] == "running" and mid["files_done"] == 3 and mid["bytes_total"] == plan.total_bytes and mid["current"]
    assert mid["rate_bytes_s"] > 0 and mid["eta_s"] is not None and mid["eta_s"] > 0
    assert job.snapshot()["state"] == "done" and job.snapshot()["eta_s"] is None


def test_the_registry_runs_one_job_at_a_time_and_finds_the_newest(scanned):
    plan, clock = scanned(3), FakeClock()
    jobs = TreeJobs()
    assert jobs.running() is None and jobs.get(None) is None
    sd = FakeSd(clock)
    job = new_job(plan, sd, clock)
    jobs.start(job).join(10)
    assert jobs.get(None) is job and jobs.get("tree-test") is job and jobs.running() is None and job.state == "done"
    assert jobs.get("nope") is None


# ---- the streamed upload and the job over the real console core -----------------------------------------------------------------------
def open_link(fake) -> link.Link:
    return link.Link(link.LinkTarget("127.0.0.1", FAKE_KEY, fake.port), clock=WaitClock(SCALE), io_timeout=10.0)


@pytest.fixture
def lk_for(fake):
    opened: list[link.Link] = []

    def make_link(*options: str):
        f = fake(*options)
        lk = open_link(f)
        opened.append(lk)
        return f, lk

    yield make_link
    for lk in opened:
        lk.close()


def test_a_streamed_file_source_uploads_hash_equal(lk_for, tmp_path):
    _, lk = lk_for()
    data = blob(300_000)
    path = tmp_path / "big.bin"
    path.write_bytes(data)
    pieces: list[int] = []
    with FileSource(str(path), len(data), sha(data)) as source:
        done = FsOps(lk).write_source("/3ds-mcp/stream.bin", source, None, progress=pieces.append)
    assert done.kind is ResultKind.OK and done.value["sha256"] == sha(data)
    assert pieces and pieces[-1] == len(data) and pieces == sorted(pieces)
    assert FsOps(lk).hash("/3ds-mcp/stream.bin").value == (sha(data), len(data))


def test_a_dropped_streamed_upload_resumes_and_sends_the_rest_only(lk_for, tmp_path):
    _, lk = lk_for("--fs-drop-at", "100000", "--fs-arena", "65536")
    data = blob(400_000)
    path = tmp_path / "big.bin"
    path.write_bytes(data)
    with FileSource(str(path), len(data), sha(data)) as source:
        done = FsOps(lk).write_source("/3ds-mcp/drop.bin", source, None, resume_first=True, max_resumes=50, reconnect_s=600.0)
    assert done.kind is ResultKind.OK and done.value["resumes"] >= 1, done
    assert FsOps(lk).get("/3ds-mcp/drop.bin", 1 << 20).value == data


def test_stop_ends_an_upload_and_a_second_call_continues_the_part(lk_for, tmp_path):
    _, lk = lk_for("--fs-arena", "65536")
    data = blob(400_000)
    path = tmp_path / "big.bin"
    path.write_bytes(data)
    ops = FsOps(lk)
    pieces: list[int] = []
    with FileSource(str(path), len(data), sha(data)) as source:
        stopped = ops.write_source("/3ds-mcp/stop.bin", source, None, resume_first=True, stop=lambda: len(pieces) >= 2, progress=pieces.append)
    assert stopped.kind is ResultKind.FAILED and stopped.code in ("cancelled", "link_lost", "not_in_place"), stopped
    assert ops.stat("/3ds-mcp/stop.bin").code == "not_found"  # the target is untouched until the whole file is proven
    with FileSource(str(path), len(data), sha(data)) as source:
        done = ops.write_source("/3ds-mcp/stop.bin", source, None, resume_first=True)
    assert done.kind is ResultKind.OK and ops.hash("/3ds-mcp/stop.bin").value[0] == sha(data)


def test_a_source_cut_short_is_failed_source_changed(lk_for, tmp_path):
    _, lk = lk_for()
    data = blob(100_000)
    path = tmp_path / "s.bin"
    path.write_bytes(data)
    with FileSource(str(path), len(data), sha(data)) as source:
        path.write_bytes(data[:40_000])  # truncated after the scan
        done = FsOps(lk).write_source("/3ds-mcp/short.bin", source, None)
    assert done.kind is ResultKind.FAILED and done.code == "source_changed", done
    assert FsOps(lk).stat("/3ds-mcp/short.bin").code == "not_found"


def test_bytes_source_write_is_unchanged(lk_for):
    _, lk = lk_for()
    assert FsOps(lk).write_source("/3ds-mcp/b.bin", BytesSource(b"abc" * 50)).kind is ResultKind.OK
    assert FsOps(lk).status().kind is ResultKind.OK


def test_a_whole_job_over_the_real_console_core_then_again_skips_everything(lk_for, scanned):
    plan = scanned(6)
    f, lk = lk_for("--fs-drop-at", "1200", "--fs-arena", "65536")
    lk.close()
    mk = lambda: LinkTreeOps(open_link(f), plan.root)  # noqa: E731
    dest = "/3ds-mcp/tree-a"
    job = TreeJob("tree-real", plan, dest, mk(), wall=lambda op, path, grants: None, grants=["/3ds-mcp"])
    job.run()
    assert job.state == "done", job.snapshot()
    check = FsOps(open_link(f))
    for item in plan.files:
        assert check.hash(f"{dest}/{item.rel}").value == (item.sha256, item.size)
    assert check.stat(f"{dest}/empty").value.is_dir
    check.link.close()
    again = TreeJob("tree-real2", plan, dest, mk(), wall=lambda op, path, grants: None, grants=["/3ds-mcp"])
    again.run()
    assert again.state == "done" and again.skipped == 6 and not again.drops


# ---- the recursive rm and the Mac's two walls (N5, N6) -----------------------------------------------------------------------------
async def test_a_recursive_rm_of_a_folder_that_holds_the_logs_is_refused_and_nothing_is_sent(make, isolated_env, tmp_path):
    seen: list[int] = []
    t = Tools(console_with(make, [], seen), isolated_env, tmp_path, policy=LOGS_POLICY())
    for recursive in (True, False):
        text = await t.text("n3ds_rm", path="/3ds/demo", recursive=recursive)
        assert text.startswith("REFUSED") and "path_policy" in text, text
    text = await t.text("n3ds_rm", path="/3ds", recursive=True)  # a folder above it holds them too
    assert text.startswith("REFUSED"), text
    assert not seen


async def test_a_write_at_a_protected_folders_own_path_is_refused_n6(make, isolated_env, tmp_path):
    seen: list[int] = []
    t = Tools(console_with(make, [], seen), isolated_env, tmp_path, policy=LOGS_POLICY())
    for path in ("/3ds/demo/logs", "/3ds/demo"):
        text = await t.text("n3ds_put", local=str(t.source_file), path=path)
        assert text.startswith("REFUSED") and "path_policy" in text, text
    assert not seen
    assert t.link_files.mac_refusal("write", "/3ds/other/a.bin", None) is None


class Rig:
    """The file, folder-copy and grant tools through the real gate over a ``fakeconsole``."""

    def __init__(self, fake, directory, tmp: Path, *options: str, policy: Policy | None = None, jobs: TreeJobs | None = None):
        self.fake = fake(*options)
        self.view = GrantView()
        caps = 0x1FFF if "--arm" in options else 0x1FFF & ~(1 << 3)  # CAP_ARM only for a fake that carries bytes 110 and 111 (M5-1 B fix 2, N4)
        self.table = RouteTable(lambda: det(caps=caps), lambda: 0.0)
        self.table.refresh()
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port)
        self.links: list[link.Link] = []

        def factory(t):
            lk = link.Link(t, clock=WaitClock(5.0), io_timeout=10.0)  # a slow scale: the tool budget is in clock seconds
            self.links.append(lk)
            return lk

        self.runner = LinkRunner(self.table, self.view, link_target=lambda: target, link_factory=factory)
        self.link_files = LinkFiles(self.runner, policy)
        self.latched: list[str] = []
        self.run_dir = tmp / "run"
        self.run_dir.mkdir()
        stub = SimpleNamespace(run=SimpleNamespace(current=lambda: SimpleNamespace(folder=str(self.run_dir)), record=lambda event: None),
                               guard=SimpleNamespace(latch_pending=lambda console_id, reason: self.latched.append(reason)))
        self.jobs = jobs or TreeJobs()
        specs = [*build_file_tools(stub, SimpleNamespace(cap_bytes=1000), put_sources=lambda: [str(tmp)], link_files=self.link_files),  # type: ignore[arg-type]
                 *build_link_file_tools(self.link_files, stub),
                 *build_tree_tools(self.link_files, stub, jobs=self.jobs, put_sources=lambda: [str(tmp)],  # type: ignore[arg-type]
                                   latched=lambda: self.wiring.job_latched(), on_unknown=lambda reason: self.wiring.job_latch(reason))]
        self.rig = make_screen_rig(directory, extra_specs=specs)
        self.gate = self.rig.harness.gate
        self.wiring = Wiring(console=self.rig.rig.console, link=LinkWatch(), jobs=self.jobs)  # the real hooks, bound to the real gate
        self.wiring.bind_gate(self.gate)

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)

    def ops(self) -> FsOps:
        return FsOps(open_link(self.fake))


@pytest.fixture
def rig_for(fake, isolated_env, tmp_path):
    return lambda *options, **kw: Rig(fake, isolated_env, tmp_path, *options, **kw)


async def test_a_recursive_rm_walks_checks_every_entry_and_deletes_deepest_first(rig_for):
    t = rig_for()
    ops = t.ops()
    for folder in ("/3ds-mcp/rmt", "/3ds-mcp/rmt/a", "/3ds-mcp/rmt/a/b", "/3ds-mcp/rmt/e"):
        assert ops.mkdir(folder).kind is ResultKind.OK
    for name in ("/3ds-mcp/rmt/x.bin", "/3ds-mcp/rmt/a/y.bin", "/3ds-mcp/rmt/a/b/z.bin"):
        assert ops.write(name, b"1" * 40).kind is ResultKind.OK
    assert ops.write("/3ds-mcp/keep.bin", b"k").kind is ResultKind.OK
    ops.link.close()
    asked: list[tuple[str, str]] = []
    real_wall = t.link_files.wall
    t.link_files.wall = lambda op, path, path2, grants: (asked.append((op, path)), real_wall(op, path, path2, grants))[1]  # type: ignore[method-assign]
    text = await t.text("n3ds_rm", path="/3ds-mcp/rmt", recursive=True)
    assert text.startswith("OK") and "7 entries" in text, text
    check = t.ops()
    assert check.stat("/3ds-mcp/rmt").code == "not_found" and check.stat("/3ds-mcp/keep.bin").kind is ResultKind.OK
    check.link.close()
    assert {p for op, p in asked if op == "delete"} == {"/3ds-mcp/rmt", "/3ds-mcp/rmt/a", "/3ds-mcp/rmt/a/b", "/3ds-mcp/rmt/e", "/3ds-mcp/rmt/x.bin",
                                                        "/3ds-mcp/rmt/a/y.bin", "/3ds-mcp/rmt/a/b/z.bin"}
    again = await t.text("n3ds_rm", path="/3ds-mcp/rmt", recursive=True)
    assert again.startswith("OK") and "already gone" in again


async def test_a_recursive_rm_refuses_a_file_a_system_path_and_a_granted_root_itself(rig_for):
    t = rig_for()
    ops = t.ops()
    assert ops.write("/3ds-mcp/one.bin", b"1").kind is ResultKind.OK
    ops.link.close()
    assert (await t.text("n3ds_rm", path="/3ds-mcp/one.bin", recursive=True)).startswith("REFUSED")
    assert (await t.text("n3ds_rm", path="/luma", recursive=True)).startswith("REFUSED")
    assert (await t.text("n3ds_rm", path="/", recursive=True)).startswith("REFUSED")


# ---- the tools end to end ----------------------------------------------------------------------------------------------------------
def wait_for_job(job) -> None:
    for thread in threading.enumerate():
        if thread.name == job.job_id:
            thread.join(60)
    assert not job.active


async def test_tree_put_starts_a_job_that_copies_proves_and_reports(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])  # the C fake console does not report battery or the arming
    t = rig_for()
    src = make_tree(tmp_path, 7)
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-b")
    assert text.startswith("OK") and "started" in text, text
    job = t.jobs.get(None)
    wait_for_job(job)
    assert job.state == "done", job.snapshot()
    status = await t.text("n3ds_job_status")
    assert status.startswith("OK") and "done" in status and "7 of 7" in status
    check = t.ops()
    for path in sorted(src.rglob("*.bin")):
        data = path.read_bytes()
        assert check.hash(f"/3ds-mcp/tree-b/{path.relative_to(src).as_posix()}").value == (sha(data), len(data))
    check.link.close()
    assert json.loads((t.run_dir / "tree-report.json").read_text())["state"] == "done" and (t.run_dir / "tree-manifest.json").exists()
    assert t.gate.latch_reason() is None and not t.rig.guard.pending and not t.rig.guard.latch_calls


async def test_tree_put_refusals_send_nothing(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])
    t = rig_for()
    src = make_tree(tmp_path, 3)
    listed = tmp_path / "list.txt"
    listed.write_text("".join(f"{'0' * 40}  {p.relative_to(src).as_posix()}\n" for p in src.rglob("*.bin")))
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-c", hash_list=str(listed))
    assert text.startswith("REFUSED") and "hash list" in text, text
    (src / "trail.").write_bytes(b"x")
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-c")
    assert text.startswith("REFUSED") and "trail." in text, text
    (src / "trail.").unlink()
    os.symlink(src / "d0", src / "ln")
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-c")
    assert text.startswith("REFUSED") and "symbolic link" in text, text
    assert (await t.text("n3ds_tree_put", local="/etc", path="/3ds-mcp/tree-c")).startswith("REFUSED")
    assert not t.links and t.jobs.get(None) is None  # no connection was opened for any of these


async def test_tree_put_into_a_folder_that_is_not_granted_is_refused_by_the_wall(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])
    t = rig_for()
    text = await t.text("n3ds_tree_put", local=str(make_tree(tmp_path, 2)), path="/stuff/deep/copy")
    assert text.startswith("REFUSED") and "grant" in text, text
    assert t.jobs.get(None) is None


async def test_tree_put_is_refused_while_a_job_runs_and_on_a_bad_battery(rig_for, tmp_path):
    t = rig_for()
    src = make_tree(tmp_path, 2)
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-d")
    assert text.startswith("REFUSED") and "unreadable" in text, text  # the C fake reports no battery: no evidence, no go
    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(src))
    busy = new_job(plan, FakeSd(clock), clock)
    busy.state = "running"
    t.jobs._jobs["tree-test"], t.jobs._order = busy, ["tree-test"]
    text = await t.text("n3ds_tree_put", local=str(src), path="/3ds-mcp/tree-d")
    assert text.startswith("REFUSED") and "still running" in text, text


async def test_job_status_and_cancel_on_unknown_and_running_jobs(rig_for, tmp_path):
    t = rig_for()
    assert (await t.text("n3ds_job_status")).startswith("FAILED")
    assert (await t.text("n3ds_job_cancel", job_id="nope")).startswith("FAILED")
    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    job = new_job(plan, FakeSd(clock), clock)
    job.state = "running"
    t.jobs._jobs["tree-test"], t.jobs._order = job, ["tree-test"]
    text = await t.text("n3ds_job_cancel")
    assert text.startswith("OK") and "will stop" in text and job._stop.is_set()
    job.state = "cancelled"
    assert "already ended" in await t.text("n3ds_job_cancel")


# ---- the fix lane: B1 (the gate and the latch), B2 (the denylist), S1, S2 and the notes ----------------------------------------------
def running_job(t, tmp_path) -> TreeJob:
    """A job the registry sees as running (a model: nothing is sent); ``t.gate`` sees it through the wiring's probe."""
    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    job = new_job(plan, FakeSd(clock), clock)
    job.state = "running"
    t.jobs._jobs["tree-test"], t.jobs._order = job, ["tree-test"]
    return job


async def test_b1_a_foreground_link_tool_during_a_job_is_refused_busy_and_sends_nothing(rig_for, tmp_path):
    t = rig_for()
    job = running_job(t, tmp_path)
    for tool, args in (("n3ds_put", {"local": str(tmp_path / "src" / "d0"), "path": "/3ds-mcp/x.bin"}), ("n3ds_ls", {"path": "/3ds-mcp"}),
                       ("n3ds_rm", {"path": "/3ds-mcp/x.bin"}), ("n3ds_rm", {"path": "/3ds-mcp/x", "recursive": True})):
        text = await t.text(tool, **args)
        assert text.startswith("REFUSED") and "busy" in text and "tree-test is running" in text, (tool, text)
    assert not t.links  # not one connection was opened, so not one frame went out
    assert (await t.text("n3ds_job_status")).startswith("OK")  # the job tools stay allowed
    assert (await t.text("n3ds_job_cancel")).startswith("OK") and job._stop.is_set()
    job.state = "cancelled"
    assert not (await t.text("n3ds_ls", path="/3ds-mcp")).startswith("REFUSED busy")  # the job ended: the tool is let in again


async def test_b1_a_running_job_counts_as_busy_for_the_lock_and_for_n3ds_release(rig_for, tmp_path):
    t = rig_for()
    gate = t.gate
    assert gate.lock.acquire() is None  # this server holds the machine lock
    assert not gate.busy
    job = running_job(t, tmp_path)
    assert gate.busy  # the job alone makes the gate busy
    assert (await t.text("n3ds_release")).startswith("REFUSED") and gate.lock.holder() is not None
    gate.lock._clock = lambda: gate.lock._last_used + 10 * 3600  # ten idle hours
    assert gate.lock.release_if_idle(gate.busy) is False and gate.lock._fd is not None  # the idle release leaves the lock under a job
    job.state = "done"
    assert not gate.busy
    assert gate.lock.release_if_idle(gate.busy) is True


def latch_after(sd: FakeSd, files: list[str], index: int, latches: list[str]) -> None:
    """A latch appears the moment file ``index`` is on the card."""
    sd.after_write = lambda dest: latches.append("a human has not looked yet") if dest == files[index] else None


def test_b1_a_latch_written_between_two_files_stops_the_job_with_no_more_frames(scanned):
    plan, clock = scanned(6), FakeClock()
    sd = FakeSd(clock)
    files = [f"{ROOT}/{f.rel}" for f in plan.files]
    latches: list[str] = []
    latch_after(sd, files, 2, latches)  # file 3 lands, then the latch is written
    job = new_job(plan, sd, clock, latched=lambda: latches[0] if latches else None)
    job.run()
    snap = job.snapshot()
    assert snap["state"] == "cancelled" and snap["code"] == "latch_set" and "latched" in snap["message"], snap
    assert sd.writes_started.total() == 3 and files[3] not in sd.writes_started  # no write frame for file 4
    assert all(call[1] != files[3] for call in sd.calls)  # not even a stat of it
    assert sd.closed == 1


def test_n3_a_latch_that_lands_during_a_files_stat_sends_no_write_begin_for_it(scanned):
    plan, clock = scanned(4), FakeClock()
    files = [f"{ROOT}/{f.rel}" for f in plan.files]
    latches: list[str] = []

    class LatchInStat(FakeSd):
        def stat(self, path):
            settled = super().stat(path)
            if path == files[1]:  # the latch turns on while file 2's stat is out
                latches.append("a human latched during the stat")
            return settled

    sd = LatchInStat(clock)
    job = new_job(plan, sd, clock, latched=lambda: latches[0] if latches else None)
    job.run()
    snap = job.snapshot()
    assert snap["state"] == "cancelled" and snap["code"] == "latch_set", snap
    assert files[1] not in sd.writes_started and sd.writes_started.total() == 1  # only file 1 was ever started


def test_b1_a_latch_that_is_already_set_stops_the_job_before_the_first_mkdir(scanned):
    plan, clock = scanned(3), FakeClock()
    sd = FakeSd(clock)
    job = new_job(plan, sd, clock, latched=lambda: "latched earlier")
    job.run()
    assert job.state == "cancelled" and job.code == "latch_set" and not [c for c in sd.calls if c[0] in ("mkdir", "write")]


def test_b1_a_latch_inside_an_upload_stops_it_at_the_next_piece(scanned, monkeypatch):
    plan, clock = scanned(3), FakeClock()
    sd = FakeSd(clock)
    pieces = {"n": 0}

    def latched():
        pieces["n"] += 1
        return "late latch" if pieces["n"] > 6 else None

    monkeypatch.setattr(treejob, "LATCH_POLL_S", 0.0)  # read the latch at every piece
    job = new_job(plan, sd, clock, latched=latched)
    job.run()
    assert job.state == "cancelled" and job.code == "latch_set" and sd.sent < plan.total_bytes


async def test_b1_a_job_unknown_leaves_the_runs_latch_note_and_the_guards_latch(rig_for, tmp_path):
    t = rig_for()
    assert (await t.text("n3ds_job_status")).startswith("FAILED")  # a LOCAL tool: the gate has not seen the loop yet
    await t.text("n3ds_ls", path="/3ds-mcp")  # a gated console tool: the gate keeps the event loop for job threads
    import anyio.to_thread  # noqa: PLC0415

    await anyio.to_thread.run_sync(t.wiring.job_latch, "folder copy tree-x: the write may have changed the card")
    run, guard = t.rig.rig.console.run, t.rig.guard
    assert any("tree-x" in note for note in run.latches), run.latches  # W2: PASS is refused after this
    assert any("tree-x" in reason for reason in guard.latch_calls)  # the guard's own latch was asked first
    assert t.rig.rig.console.context is not None


def test_b1_a_job_unknown_without_an_event_loop_still_writes_the_pending_record_and_the_note(rig_for, isolated_env, tmp_path):
    t = rig_for()
    assert t.gate._token is None  # no gated call yet
    t.wiring.job_latch("folder copy tree-y: lost")
    assert t.rig.guard.pending == ["folder copy tree-y: lost"] and any("tree-y" in n for n in t.rig.rig.console.run.latches)


def test_the_wiring_hooks_fail_closed_with_no_gate():
    wiring = Wiring(console=None, link=LinkWatch())  # type: ignore[arg-type]
    assert wiring.job_latched()  # no gate: it reads as latched
    with pytest.raises(LookupError):  # no gate: the run store reads the raise as "busy" (R2-N1; the no-gate latch is covered below)
        wiring.in_flight()


def test_b1_new_job_latch_with_no_gate_writes_the_pending_record(rig_for):
    t = rig_for()
    ungated = Wiring(console=t.rig.rig.console, link=LinkWatch(), jobs=t.jobs)  # never bound to a gate
    ungated.job_latch("folder copy tree-z: no gate yet")
    assert t.rig.guard.pending == ["folder copy tree-z: no gate yet"]


async def test_b1_new_latch_from_thread_survives_any_error_from_the_loop_hop(rig_for, monkeypatch):
    import concurrent.futures  # noqa: PLC0415

    import anyio.from_thread  # noqa: PLC0415

    t = rig_for()
    await t.text("n3ds_ls", path="/3ds-mcp")  # a gated call: the gate remembers the loop token

    def cancelled(*args, **kwargs):
        raise concurrent.futures.CancelledError

    monkeypatch.setattr(anyio.from_thread, "run", cancelled)
    t.rig.rig.console.context.set("no_app", "test")  # a known context and a closed menu (R2-N2)
    assert t.rig.rig.console.context.current().name == "no_app" and t.rig.rig.console.context.menu().state == "closed"
    t.gate.latch_from_thread("folder copy tree-c: the loop was cancelled")
    assert t.rig.rig.console.context.current().name == "unknown" and t.rig.rig.console.context.menu().state == "deferred"  # the fallback drops both
    assert t.rig.guard.pending == ["folder copy tree-c: the loop was cancelled"]
    assert any("tree-c" in note for note in t.rig.rig.console.run.latches)


async def test_b1_new_the_job_counts_as_running_until_its_unknown_is_latched(rig_for, tmp_path):
    import anyio.to_thread  # noqa: PLC0415

    t = rig_for()
    await t.text("n3ds_ls", path="/3ds-mcp")  # a gated call: the gate remembers the event loop for the job thread
    links_before = len(t.links)
    seen: dict[str, object] = {}

    def watched_latch(reason: str) -> None:
        seen["busy"], seen["running"] = t.gate.busy, t.jobs.running() is not None
        t.wiring.job_latch(reason)

    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 3)))
    sd = FakeSd(clock)
    sd.write_script[f"{ROOT}/{plan.files[1].rel}"] = ("unknown",)
    job = new_job(plan, sd, clock, on_unknown=watched_latch, latched=t.wiring.job_latched)
    t.jobs._jobs["tree-test"], t.jobs._order = job, ["tree-test"]
    worker = threading.Thread(target=job.run, name="tree-test", daemon=True)
    worker.start()
    await anyio.to_thread.run_sync(worker.join, 30)
    assert not worker.is_alive() and job.state == "unknown", job.snapshot()
    assert seen == {"busy": True, "running": True}  # the latch was taken while the gate still saw the job
    assert any("tree-test" in r for r in t.rig.guard.latch_calls) and "tree-test" in (t.rig.guard.latch_reason or "")  # the fake guard holds the latch
    text = await t.text("n3ds_ls", path="/3ds-mcp")
    assert text.startswith("LATCH SET") and "REFUSED latch_set" in text, text
    assert len(t.links) == links_before  # no connection for the refused call


async def test_b1_new_a_job_that_cannot_latch_still_ends_unknown(scanned):
    plan, clock = scanned(3), FakeClock()
    sd = FakeSd(clock)
    sd.write_script[f"{ROOT}/{plan.files[1].rel}"] = ("unknown",)

    states: list[str] = []

    def broken(reason: str) -> None:
        states.append(job.state)
        raise OSError("disk full")

    job = new_job(plan, sd, clock, on_unknown=broken)
    job.state = "running"
    with pytest.raises(OSError):
        job._unknown("x", "y")  # the error goes up, but the job is terminal all the same
    assert states == ["running"] and job.state == "unknown"  # the latch was tried while it still counted as running


async def test_s1_new_run_end_pass_is_refused_while_a_folder_copy_runs(rig_for, tmp_path):
    from tests.fakes.clock import FakeClock as RunClock  # noqa: PLC0415
    from threeds_mcp.run import RunStore  # noqa: PLC0415
    from threeds_mcp.run.tools import build_run_tools  # noqa: PLC0415
    from threeds_mcp.server.facade import GuardStatus  # noqa: PLC0415

    t = rig_for()
    assert t.wiring.in_flight() == 0
    run = RunStore(tmp_path / "runs", RunClock(), inflight=t.wiring.in_flight)

    class Guard:
        async def status(self):
            return GuardStatus(True, 2, True, 50.0, None)

    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=Guard()), lambda: None)}
    await specs["n3ds_run_start"].fn(None, label="s1")
    running_job(t, tmp_path)
    assert t.wiring.in_flight() == 1
    refused = await specs["n3ds_run_end"].fn(None, verdict="PASS")
    assert refused.cls.name == "REFUSED" and refused.reason.value == "busy" and "still running" in refused.text, refused


def make_secret_tree(base: Path) -> Path:
    root = make_tree(base, 2)
    (root / ".env").write_text("TOKEN=not-a-real-token\n")
    (root / "sub").mkdir()
    (root / "sub" / "id_rsa").write_text("not a real key\n")
    return root


def test_b2_the_scan_refuses_the_names_a_single_put_refuses_and_lists_them_all(tmp_path):
    root = make_secret_tree(tmp_path)
    (root / ".ssh").mkdir()
    (root / ".ssh" / "config").write_text("x")
    plan, problems = scan_tree(os.path.realpath(root))
    text = " | ".join(problems)
    assert plan is None and ".env:" in text and "sub/id_rsa:" in text and ".ssh:" in text, problems
    assert ".ssh/config" not in text  # a secret folder is named once, not walked


def test_b2_open_tree_file_applies_the_put_denylist_to_the_real_name(tmp_path):
    from threeds_mcp.files.local import open_tree_file  # noqa: PLC0415
    from threeds_mcp.server.results import Refused  # noqa: PLC0415

    root = make_secret_tree(tmp_path)
    with pytest.raises(Refused, match="does not read"):
        open_tree_file(os.path.realpath(root), os.path.realpath(root / ".env"))
    fd, _ = open_tree_file(os.path.realpath(root), os.path.realpath(root / "d0" / "s0" / "f000.bin"))
    os.close(fd)


async def test_b2_tree_put_of_a_folder_with_a_dot_env_and_an_id_rsa_is_refused_naming_both_and_sends_nothing(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])
    t = rig_for()
    text = await t.text("n3ds_tree_put", local=str(make_secret_tree(tmp_path)), path="/3ds-mcp/tree-s")
    assert text.startswith("REFUSED") and "bad_argument" in text and ".env" in text and "id_rsa" in text, text
    assert not t.links and t.jobs.get(None) is None


class RmOps:
    """The three calls ``remove_tree`` makes, over a fake clock: every delete takes ``cost`` seconds."""

    def __init__(self, entries: dict[str, list[tuple[str, bool]]], cost: float = 0.0, fail_on: int | None = None) -> None:
        self.entries, self.cost, self.fail_on = entries, cost, fail_on
        self.now = 0.0
        self.deleted: list[str] = []
        self.link = SimpleNamespace(clock=SimpleNamespace(now=lambda: self.now))

    def stat(self, path, budget):
        return ok(SimpleNamespace(is_dir=True))

    def list(self, path, budget):
        return ok([SimpleNamespace(name=n, is_dir=d, size=0, mtime=0) for n, d in self.entries.get(path, [])])

    def delete(self, path, budget):
        if self.fail_on is not None and len(self.deleted) == self.fail_on:
            return Settled(ResultKind.FAILED, "io_error", "console_reply", "the card said no")
        self.deleted.append(path)
        self.now += self.cost
        return ok()


def rm_files(walls: list[str]) -> SimpleNamespace:
    def wall(op, path, path2, grants):
        walls.append(path)
        return None

    return SimpleNamespace(runner=SimpleNamespace(grants=SimpleNamespace(folders=["/3ds"])), wall=wall)


def test_s1_a_recursive_rm_with_less_than_the_floor_left_stops_failed_with_the_count_not_unknown():
    ops = RmOps({"/3ds/x": [(f"f{i}", False) for i in range(8)]}, cost=4.0)
    result = remove_tree(rm_files([]), ops, "/3ds/x", 10.0)  # 10 s: two deletes (8 s), then 2 s < the 3 s floor
    assert RM_MIN_STEP_S == 3.0
    assert result.kind is ResultKind.FAILED and result.code == "budget_exhausted" and "after 2 of 9 deletes" in result.message, result
    assert len(ops.deleted) == 2


def test_s1_too_many_entries_is_refused_before_the_listing_is_walked_and_with_zero_deletes():
    ops = RmOps({"/3ds/x": [(f"f{i}", False) for i in range(RM_TREE_MAX + 200)]})
    walls: list[str] = []
    result = remove_tree(rm_files(walls), ops, "/3ds/x", 30.0)
    assert result.kind is ResultKind.REFUSED and result.code == "too_many" and not ops.deleted
    assert len(walls) <= RM_TREE_MAX + 1  # the root and at most the cap: not all 500 names went through the wall


def test_s1_a_delete_that_fails_half_way_is_failed_partial_with_the_count():
    ops = RmOps({"/3ds/x": [(f"f{i}", False) for i in range(5)]}, fail_on=2)
    result = remove_tree(rm_files([]), ops, "/3ds/x", 30.0)
    assert result.kind is ResultKind.FAILED and result.code == "io_error" and "2 entries were deleted before it" in result.message, result
    assert len(ops.deleted) == 2


def test_s2_a_file_that_keeps_failing_resumable_with_the_link_up_ends_failed_after_the_cap(scanned):
    plan, clock = scanned(3), FakeClock()
    sd = FakeSd(clock)
    sd.fail_write = ("not_in_place", "console_reply")
    job = new_job(plan, sd, clock)
    worker = threading.Thread(target=job.run, daemon=True)
    worker.start()
    worker.join(20)  # no pytest-timeout here: a hang is caught by the join, then the job is cancelled
    hung = worker.is_alive()
    job.cancel()
    worker.join(5)
    assert not hung, "the job loops forever on a resumable FAILED with the link up"
    first = f"{ROOT}/{plan.files[0].rel}"
    assert job.state == "failed" and job.code == "not_in_place" and "failed 10 times (not_in_place)" in job.message and first in job.message
    assert sd.writes_started[first] == treejob.MAX_FILE_ATTEMPTS


def test_n1_a_hash_list_with_dot_prefixes_keeps_hidden_names(tmp_path):
    root = tmp_path / "h"
    (root / ".hidden").mkdir(parents=True)
    (root / ".hidden" / "x.bin").write_bytes(b"abc")
    (root / "..a").write_bytes(b"d")
    plan, problems = scan_tree(os.path.realpath(root))
    assert plan is not None, problems
    listed = {f"./{f.rel}": f.sha1 for f in plan.files}
    assert check_hash_list(plan, listed) == []  # "./.hidden/x.bin" and "./..a" keep their dots
    listed["./.hidden/x.bin"] = "0" * 40
    assert ".hidden/x.bin: SHA-1 differs" in " ".join(check_hash_list(plan, listed))


def test_n3_a_console_answered_not_paired_or_bad_key_ends_the_job_failed_at_once_not_after_ten_minutes(scanned):
    for code in ("not_paired", "inert", "bad_key"):
        plan, clock = scanned(4), FakeClock()
        sd = FakeSd(clock)
        sd.cut_at_stat[3] = 5.0
        sd.status = lambda code=code: Settled(ResultKind.FAILED, code, "console_reply", "the console says no")  # type: ignore[method-assign]
        started = clock.now()
        job = new_job(plan, sd, clock)
        job.run()
        assert job.state == "failed" and job.code == code and clock.now() - started < 60, (code, job.snapshot())


def test_n4_the_tool_text_says_the_report_needs_a_run(rig_for):
    specs = build_tree_tools(rig_for().link_files, SimpleNamespace(), jobs=TreeJobs())  # type: ignore[arg-type]
    assert "when a run is open" in next(sp for sp in specs if sp.name == "n3ds_tree_put").description


async def test_n7_a_job_that_cannot_start_closes_its_link(rig_for, tmp_path, monkeypatch):
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])
    closed: list[int] = []
    real_close = LinkTreeOps.close
    monkeypatch.setattr(LinkTreeOps, "close", lambda self: (closed.append(1), real_close(self))[1])

    class Boom(TreeJobs):
        def start(self, job):
            raise RuntimeError("no thread")

    t = rig_for(jobs=Boom())
    text = await t.text("n3ds_tree_put", local=str(make_tree(tmp_path, 2)), path="/3ds-mcp/tree-n7")
    assert not text.startswith("OK"), text
    assert closed == [1]


# ---- M6c re-check notes: N5 (the send holds the scanned file), N6 (the root's name), R2-N4 (a lost latch is logged) ---------------
def test_n6_the_root_folders_own_name_is_held_to_the_same_denylist_as_its_children(tmp_path):
    from threeds_mcp.files.local import check_local_folder  # noqa: PLC0415
    from threeds_mcp.server.results import Refused  # noqa: PLC0415

    secret, fine = tmp_path / ".ssh", tmp_path / "plain"
    for folder in (secret, fine):
        folder.mkdir()
        (folder / "a.txt").write_text("x")
    with pytest.raises(Refused, match="does not read"):
        check_local_folder(str(secret), sources=[str(tmp_path)])
    assert check_local_folder(str(fine), sources=[str(tmp_path)]) == os.path.realpath(fine)


@pytest.fixture
def one_scanned_file(tmp_path):
    plan, problems = scan_tree(os.path.realpath(make_tree(tmp_path, 1, nested=False)))
    assert plan is not None, problems
    return plan, plan.files[0]


def test_n5_the_send_refuses_a_file_swapped_after_the_scan_for_another_inode(lk_for, one_scanned_file, tmp_path):
    plan, item = one_scanned_file
    _, lk = lk_for()
    original = Path(item.src)
    data = original.read_bytes()
    stamp = original.stat()
    other = tmp_path / "other.bin"
    other.write_bytes(data)  # the same bytes, size and (below) mtime: only the inode differs
    os.utime(other, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    os.replace(other, original)
    done = LinkTreeOps(lk, plan.root).write("/3ds-mcp/n5.bin", item, lambda: False, lambda pos: None)
    assert done.kind is ResultKind.FAILED and done.code == "source_changed" and "scan hashed" in done.message, done
    assert FsOps(lk).stat("/3ds-mcp/n5.bin").code == "not_found"  # nothing was sent


def test_n5_the_send_refuses_a_file_that_became_a_link_or_gained_a_hard_link(lk_for, one_scanned_file, tmp_path):
    plan, item = one_scanned_file
    _, lk = lk_for()
    ops = LinkTreeOps(lk, plan.root)
    os.link(item.src, tmp_path / "second-name")  # a second name: a multiply linked file
    done = ops.write("/3ds-mcp/n5b.bin", item, lambda: False, lambda pos: None)
    assert done.kind is ResultKind.FAILED and done.code == "source_changed", done
    os.unlink(tmp_path / "second-name")
    elsewhere = tmp_path / "elsewhere.bin"
    elsewhere.write_bytes(Path(item.src).read_bytes())
    os.unlink(item.src)
    os.symlink(elsewhere, item.src)  # a link to another file of the same size
    done = ops.write("/3ds-mcp/n5b.bin", item, lambda: False, lambda pos: None)
    assert done.kind is ResultKind.FAILED and done.code == "source_changed", done
    assert FsOps(lk).stat("/3ds-mcp/n5b.bin").code == "not_found"


def test_n5_the_unchanged_scanned_file_is_still_sent_through_the_checked_descriptor(lk_for, one_scanned_file, monkeypatch):
    plan, item = one_scanned_file
    _, lk = lk_for()

    def no_open_by_name(*_args, **_kwargs):
        raise AssertionError("the send reopened the file by name instead of using the checked descriptor")

    monkeypatch.setattr("threeds_mcp.link.fsops.os.open", no_open_by_name)  # FileSource's own open by name; the scan's checked open keeps its own handle
    done = LinkTreeOps(lk, plan.root).write("/3ds-mcp/n5c.bin", item, lambda: False, lambda pos: None)
    monkeypatch.undo()
    assert done.kind is ResultKind.OK, done
    assert FsOps(lk).hash("/3ds-mcp/n5c.bin").value[0] == item.sha256


def test_r2_n4_a_job_whose_latch_fails_is_logged_not_swallowed(tmp_path, caplog):
    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    sd = FakeSd(clock)
    sd.write_script[f"{ROOT}/{plan.files[0].rel}"] = ("unknown",)

    def cannot_latch(reason: str) -> None:
        raise OSError("disk full")

    job = new_job(plan, sd, clock, on_unknown=cannot_latch)
    with caplog.at_level("ERROR"):
        job.run()
    assert job.state == "unknown", job.snapshot()  # the hook's `finally` still ends it
    assert any("disk full" in r.getMessage() or (r.exc_info and "disk full" in str(r.exc_info[1])) for r in caplog.records), caplog.records


# ---- M6c re-check N8 / R2-N5: a server exit during a job ------------------------------------------------------------------------
class StuckSd(FakeSd):
    """A card whose write never returns until released: a job stuck inside a change when the server exits."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__(clock)
        self.inside, self.release = threading.Event(), threading.Event()

    def write(self, dest, file, stop, progress):
        self.inside.set()
        self.release.wait(10)
        return Settled(ResultKind.FAILED, "cancelled", "stopped")


def test_n8_a_server_exit_cancels_the_job_and_latches_when_a_change_was_out(rig_for, tmp_path):
    t = rig_for()
    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    sd = StuckSd(clock)
    job = new_job(plan, sd, clock, on_unknown=t.wiring.job_latch, latched=t.wiring.job_latched)
    t.jobs.start(job)
    assert sd.inside.wait(10)
    try:
        reason = t.wiring.shutdown_jobs(wait_s=0.3)
        assert reason is not None and job.job_id in reason and "half change" in reason
        assert t.rig.guard.pending == [reason]  # the pending record: a human clears it
        assert job._stop.is_set()  # and the job was told to stop
    finally:
        sd.release.set()


def test_n8_a_server_exit_with_no_job_or_a_job_that_ends_in_time_latches_nothing(rig_for, tmp_path):
    t = rig_for()
    assert t.wiring.shutdown_jobs(wait_s=0.1) is None
    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    sd = StuckSd(clock)
    job = new_job(plan, sd, clock)
    t.jobs.start(job)
    assert sd.inside.wait(10)
    threading.Thread(target=lambda: job._stop.wait(10) and sd.release.set(), daemon=True).start()  # the write answers once cancelled
    assert t.wiring.shutdown_jobs(wait_s=30.0) is None  # it returns as soon as the job has ended
    assert job.state == "cancelled" and not t.rig.guard.pending


def test_n5_a_job_stuck_in_a_read_between_changes_latches_nothing_at_exit(rig_for, tmp_path):
    t = rig_for()
    inside, release = threading.Event(), threading.Event()

    class StuckStat(FakeSd):
        def stat(self, path):
            inside.set()
            release.wait(10)
            return super().stat(path)

    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    job = new_job(plan, StuckStat(FakeClock()), FakeClock())
    t.jobs.start(job)
    assert inside.wait(10)
    try:
        assert job.in_flight == "" and not job.latching
        assert t.wiring.shutdown_jobs(wait_s=0.3) is None  # between changes: a part file at most, no latch
        assert not t.rig.guard.pending
    finally:
        release.set()


def test_n5_a_job_stuck_inside_its_own_unknown_latch_is_latched_at_exit(rig_for, tmp_path):
    t = rig_for()
    inside, release = threading.Event(), threading.Event()

    def slow_latch(reason):
        inside.set()
        release.wait(10)

    clock = FakeClock()
    plan, _ = scan_tree(os.path.realpath(make_tree(tmp_path, 2)))
    sd = FakeSd(clock)
    sd.write_script[f"{ROOT}/{plan.files[0].rel}"] = ("unknown",)
    job = new_job(plan, sd, clock, on_unknown=slow_latch)
    t.jobs.start(job)
    assert inside.wait(10)
    try:
        assert job.in_flight == "" and job.latching and job.active
        reason = t.wiring.shutdown_jobs(wait_s=0.3)
        assert reason is not None and job.job_id in reason and "half change" in reason and "latched" in reason, reason
        assert t.rig.guard.pending == [reason]
    finally:
        release.set()
