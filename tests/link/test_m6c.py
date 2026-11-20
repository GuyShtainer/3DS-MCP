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

from tests.fakes.screens import make_screen_rig
from tests.link.conftest import KEY as FAKE_KEY
from tests.link.scripted import status_payload
from tests.link.test_m6b_fix import LOGS_POLICY, Tools, console_with
from tests.link.test_routing import SCALE, anyio_backend, det, make  # noqa: F401 - fixtures
from threeds_mcp.files import treejob
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import LinkFiles, build_file_tools, build_link_file_tools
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

    def _up(self) -> Settled | None:
        return lost() if self.clock.now() < self.down_until else None

    def stat(self, path):
        if (down := self._up()) is not None:
            return down
        self.stats += 1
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
        return status_ok()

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
    sd.cut_at_stat[330] = 90  # the console reboots during the read-back proof
    started = clock.now()
    report = tmp_path / "run"
    report.mkdir()
    job = new_job(plan, sd, clock, report_dir=report)
    job.run()
    assert job.state == "done", job.snapshot()
    assert sd.files == source_files(plan)
    assert max(sd.writes_started.values()) == 2 and [p for p, n in sd.writes_started.items() if n == 2] == [files[150]]  # only the FAILED one restarted
    assert sd.sent == plan.total_bytes  # not one byte twice: the part file was continued
    assert len(sd.events) == 5, sd.events
    assert job.drops >= 4 and clock.now() - started >= 100 + 90 + 15 + 30 + 20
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
    return link.Link(link.LinkTarget("127.0.0.1", FAKE_KEY, fake.port), clock=link.Clock(SCALE), io_timeout=10.0)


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
    mk = lambda: LinkTreeOps(open_link(f))  # noqa: E731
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
        self.table = RouteTable(lambda: det(), lambda: 0.0)
        self.table.refresh()
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port)
        self.links: list[link.Link] = []

        def factory(t):
            lk = link.Link(t, clock=link.Clock(5.0), io_timeout=10.0)  # a slow scale: the tool budget is in clock seconds
            self.links.append(lk)
            return lk

        self.runner = LinkRunner(self.table, self.view, link_target=lambda: target, link_factory=factory)
        self.link_files = LinkFiles(self.runner, policy)
        self.latched: list[str] = []
        self.run_dir = tmp / "run"
        self.run_dir.mkdir()
        stub = SimpleNamespace(run=SimpleNamespace(current=lambda: SimpleNamespace(folder=str(self.run_dir)), record=lambda event: None),
                               guard=SimpleNamespace(latch_pending=self.latched.append))
        self.jobs = jobs or TreeJobs()
        specs = [*build_file_tools(stub, SimpleNamespace(cap_bytes=1000), put_sources=lambda: [str(tmp)], link_files=self.link_files),  # type: ignore[arg-type]
                 *build_link_file_tools(self.link_files, stub),
                 *build_tree_tools(self.link_files, stub, jobs=self.jobs, put_sources=lambda: [str(tmp)])]  # type: ignore[arg-type]
        self.rig = make_screen_rig(directory, extra_specs=specs)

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
    assert not t.latched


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
