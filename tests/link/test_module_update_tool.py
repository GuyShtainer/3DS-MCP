"""``n3ds_module_update`` (MODULE-NEXT-PLAN sections 3 to 5): the chat's update of Rosalina-MCP, against the scripted console
of the update run. Throwaway keys, loopback only, a fast clock. The signed rules' side is in tests/test_positions.py and
tests/test_unattended_policy.py; the keeper's side is in tests/test_unattended_recover.py."""

from __future__ import annotations

import ast
import hashlib
import io
import json
import shutil
import threading
import time
from pathlib import Path

import pytest

from tests.fakes.screens import make_screen_rig
from tests.link.test_routing import CAPS_ALL, anyio_backend, det  # noqa: F401 - fixture
from tests.link.waitclock import WaitClock, line_now
from tests.rosalina.approve import list_builds
from tests.rosalina.test_cxi import make_file
from tests.rosalina.test_install import pinned_cap  # noqa: F401 - autouse
from tests.rosalina.test_update_run import FROZEN, NEW_BUILD, OLD4, OLD_BUILD, OLD_SHA, short_watch, write_new_build  # noqa: F401
from tests.rosalina.update_console import SCALE, Sim
from threeds_mcp import config
from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.files.treetools import build_tree_tools
from threeds_mcp.link import client as link
from threeds_mcp.link.client import ResultKind
from threeds_mcp.rosalina import chatupdate, install, updatecmds
from threeds_mcp.rosalina.ledger import BuildRow, LedgerStore
from threeds_mcp.server import latchfiles, moduleupdate
from threeds_mcp.server.linktools import build_link_tools
from threeds_mcp.server.routing import RouteTable

PACKAGE = Path(__file__).resolve().parents[2] / "threeds_mcp"
N1 = config.ONE_CONSOLE_ID
HOUR = 3600.0


def factory(target):
    return link.Link(target, clock=WaitClock(SCALE), io_timeout=5.0, neutral_step=lambda: 3)


class Mac:
    """The records of this Mac, the built sets and one scripted console per id."""

    def __init__(self, tmp_path, monkeypatch):
        self.tmp, self.monkeypatch = tmp_path, monkeypatch
        self.sets = tmp_path / "out" / "sets"
        monkeypatch.setattr(install, "DEFAULT_BUILD_DIR", tmp_path / "out")
        self.build = write_new_build(self.sets / "auto-pack")
        self.listed(self.build)
        self.sims: list[Sim] = []

    def listed(self, *builds, **kw):
        list_builds(self.monkeypatch, self.tmp, *builds, **kw)

    def console(self, cid=N1, *, pct=80, charging=0):
        sim = Sim(running=OLD4, build=OLD_BUILD)
        sim.battery = {"battery_pct": pct, "charging": charging}
        self.sims.append(sim)
        LedgerStore(config.console_state_dir(cid)).add_running(BuildRow(OLD_BUILD, OLD_SHA, FROZEN, "auto-pack", 1.0))
        return sim

    def prepare(self, sim, cid=N1, *, number=NEW_BUILD, digits=None, **kw):
        return chatupdate.prepare(cid, number, digits or self.build.sha256[:8], target=sim.target(), link_factory=factory, **kw)


@pytest.fixture
def mac(isolated_env, tmp_path, monkeypatch):
    made = Mac(tmp_path, monkeypatch)
    yield made
    for sim in made.sims:
        sim.stop()


def refused(code, call):
    with pytest.raises(chatupdate.Refused) as got:
        call()
    assert got.value.code == code, (got.value.code, got.value.text)
    return got.value.text


def entries(cid=N1):
    return latchfiles.read_entries(config.console_state_dir(cid) / latchfiles.PENDING_LATCH_FILE) or []


def night(cid=N1):
    return chatupdate._read_night(config.console_state_dir(cid))


def wait_for(job, sim=None):
    until = time.monotonic() + 60
    while job.active:
        assert time.monotonic() < until, (job.state, job.message, sim and sim.seen)
        time.sleep(0.02)


class Held:
    """Holds the console at one frame until released, so a test can act while the job is at that point."""

    def __init__(self, sim, frame):
        self.reached, self.go = threading.Event(), threading.Event()
        sim.hooks[frame] = self

    def __call__(self, _sim):
        self.reached.set()
        self.go.wait(3)


# ------------------------------------------------------------------------------------------------------------ T8
def test_t8_a_good_update_restarts_twice_writes_the_proof_and_leaves_the_latch(mac):
    sim = mac.console()
    job = moduleupdate.UpdateJob(mac.prepare(sim))
    job.run()
    assert (job.state, job.code) == ("done", "updated"), (job.snapshot(), sim.seen)
    sent = [name for name in sim.seen if name in ("SELF_UPDATE", "APPLY", "REBOOT", "COMMIT")]
    assert sent == ["SELF_UPDATE", "APPLY", "REBOOT", "COMMIT", "REBOOT"], sim.seen
    ledger = LedgerStore(config.console_state_dir(N1)).read()
    assert ledger.open is None and ledger.running.build == NEW_BUILD
    assert [entry.cls for entry in entries()] == ["module_update"], entries()  # no update tool clears it
    record = night()
    assert [row["sha256"] for row in record["starts"]] == [mac.build.sha256]
    assert [row["sha256"] for row in record["proofs"]] == [mac.build.sha256]
    assert job.snapshot()["build"] == NEW_BUILD and job.snapshot()["digits"] == mac.build.sha256[:8]
    assert job.cancel() is False


# ------------------------------------------------------------------------------------------------------------ T9, T11
def starts_like_a_console(sim, *, marker_s):
    """Every restart sets the start marker and the uptime back; the marker goes after ``marker_s`` (None: it stays). Returns what
    each REBOOT frame found: (marker set, uptime)."""
    started, found = [], []

    def after(_sim):
        started.append(line_now())
        sim.flags |= 4
        sim.uptime = 0

    def status(_sim):
        if started:
            sim.uptime = int(line_now() - started[-1])
            if marker_s is not None and sim.uptime >= marker_s:
                sim.flags &= ~4

    sim.after_reboot = after
    sim.hooks["STATUS"] = status
    sim.hooks["REBOOT"] = lambda _sim: found.append((bool(sim.flags & 4), sim.uptime))
    return found


def test_the_second_restart_waits_until_the_start_marker_is_gone(mac):
    """A console that starts with its marker still on the card stays paused until a hand presses A (review F1)."""
    sim = mac.console()
    found = starts_like_a_console(sim, marker_s=12)
    job = moduleupdate.UpdateJob(mac.prepare(sim))
    job.run()
    assert (job.state, job.code) == ("done", "updated"), (job.snapshot(), found)
    assert len(found) == 2 and found[1][0] is False and found[1][1] >= 130, found


def test_one_lost_status_in_the_wait_does_not_cancel_the_second_restart(mac, monkeypatch):
    sim = mac.console()
    found = starts_like_a_console(sim, marker_s=12)
    prepared = mac.prepare(sim)
    status, lost = chatupdate.FsOps.status, []

    def once(self, *args, **kwargs):
        if sim.count("COMMIT") and 20 <= sim.uptime < 100 and not lost:
            lost.append(sim.uptime)
            return link.Settled(ResultKind.FAILED, "lost", "no answer")
        return status(self, *args, **kwargs)

    monkeypatch.setattr(chatupdate.FsOps, "status", once)
    job = moduleupdate.UpdateJob(prepared)
    job.run()
    assert lost and (job.state, job.code) == ("done", "updated") and len(found) == 2, (lost, job.snapshot(), found)


def test_a_start_marker_that_stays_means_no_second_restart(mac):
    sim = mac.console()
    found = starts_like_a_console(sim, marker_s=None)
    job = moduleupdate.UpdateJob(mac.prepare(sim))
    job.run()
    assert (job.state, job.code) == ("done", "updated_unproven"), (job.snapshot(), found)
    assert len(found) == 1 and night()["proofs"] == [] and "start-up marker" in job.message, (found, job.message)


@pytest.mark.parametrize("disk_full", [False, True])
def test_a_second_restart_without_a_known_end_is_unknown_also_when_its_latch_cannot_be_written(mac, monkeypatch, disk_full):
    sim = mac.console()
    prepared = mac.prepare(sim)
    write = latchfiles.write_pending

    def lost(lk):
        reboot = lk.reboot

        def second(*args, **kwargs):
            if sim.count("COMMIT"):
                return link.Settled(ResultKind.UNKNOWN, "unsettled", "no answer")
            return reboot(*args, **kwargs)
        return second

    def noted(lk, directory, inner=chatupdate._note_restarts):
        inner(lk, directory)
        lk.reboot = lost(lk)

    def full(text, *args, **kwargs):
        if disk_full and "second restart" in text:
            raise OSError(28, "disk full")
        return write(text, *args, **kwargs)

    monkeypatch.setattr(chatupdate, "_note_restarts", noted)
    monkeypatch.setattr(latchfiles, "write_pending", full)
    job = moduleupdate.UpdateJob(prepared)
    job.run()
    assert job.state == "unknown", job.snapshot()
    assert len(entries()) == (1 if disk_full else 2) and ("could not be written" in job.message) is disk_full, (entries(), job.message)


def test_a_break_before_the_first_frame_says_that_nothing_was_sent(mac, monkeypatch):
    sim = mac.console()
    prepared = mac.prepare(sim)

    def broken(*_args, **_kwargs):
        raise RuntimeError("before anything")

    monkeypatch.setattr(chatupdate.autoupdate, "run_flow", broken)
    job = moduleupdate.UpdateJob(prepared)
    job.run()
    assert (job.state, job.code) == ("failed", "interrupted") and "nothing was sent" in job.message, job.snapshot()
    assert entries() == []


def test_a_latch_that_cannot_be_written_says_what_stays_written_down(mac, monkeypatch):
    sim = mac.console()
    prepared = mac.prepare(sim)

    def full(*_args, **_kwargs):
        raise OSError(28, "disk full")

    monkeypatch.setattr(latchfiles, "write_pending", full)
    job = moduleupdate.UpdateJob(prepared)
    job.run()
    assert (job.state, job.code) == ("failed", "record") and sim.count("SELF_UPDATE") == 0, job.snapshot()
    assert len(night()["starts"]) == 1 and "12 hours" in job.message, (night(), job.message)


def test_t9_what_is_refused_sends_nothing_that_changes_the_console(mac):
    sim = mac.console()
    refused("bad_digits", lambda: mac.prepare(sim, digits="zz"))
    refused("not_approved", lambda: mac.prepare(sim, digits="0" * 8))
    refused("not_approved", lambda: mac.prepare(sim, number=NEW_BUILD + 1))
    refused("old_console", lambda: mac.prepare(sim, "o1"))
    refused("not_paired", lambda: chatupdate.prepare(N1, NEW_BUILD, mac.build.sha256[:8], target=None))
    shutil.copytree(mac.sets / "auto-pack", mac.sets / "again")
    refused("build_folder", lambda: mac.prepare(sim))
    shutil.rmtree(mac.sets / "again")
    sim.battery = {}
    refused("battery", lambda: mac.prepare(sim))
    sim.battery = {"battery_pct": 49, "charging": 0}
    assert "at least 49 %" in refused("battery", lambda: mac.prepare(sim))
    sim.battery = {"battery_pct": 49, "charging": 1}
    assert mac.prepare(sim).build.sha256 == mac.build.sha256  # the charger is enough
    latchfiles.write_pending("something ended UNKNOWN", config.console_state_dir(N1))
    refused("latched", lambda: mac.prepare(sim))
    mac.listed()
    refused("not_approved", lambda: mac.prepare(sim))
    assert set(sim.seen) <= {"STATUS", "PING"}, sim.seen
    assert night() == {"starts": [], "proofs": []}


def test_t9_a_battery_that_fell_before_the_stage_sends_nothing(mac):
    sim = mac.console()
    prepared = mac.prepare(sim)
    sim.battery = {"battery_pct": 20, "charging": 0}
    job = moduleupdate.UpdateJob(prepared)
    job.run()
    assert (job.state, job.code) == ("failed", "battery") and "at least 20 %" in job.message, job.snapshot()
    assert sim.count("SELF_UPDATE") == 0 and entries() == [] and night()["starts"] == []


def test_t11_of_two_builds_of_one_set_the_named_one_is_loaded(mac):
    data = bytearray(make_file(0x6000))
    data[0x800] = 0x2C
    other = mac.sets / "other"
    shutil.copytree(mac.sets / "auto-pack", other)
    (other / "rosalina-debug-auto-pack.cxi").write_bytes(bytes(data))
    manifest = json.loads((other / "MANIFEST-debug-auto-pack.json").read_text())
    manifest.update(sha256=hashlib.sha256(bytes(data)).hexdigest(), build_number=NEW_BUILD + 1)
    (other / "MANIFEST-debug-auto-pack.json").write_text(json.dumps(manifest))
    second = install.load_build(other, False, "auto-pack")
    mac.listed(mac.build, second)
    sim = mac.console()
    assert mac.prepare(sim).build.sha256 == mac.build.sha256
    assert mac.prepare(sim, number=NEW_BUILD + 1, digits=second.sha256[:8]).build.sha256 == second.sha256


# ------------------------------------------------------------------------------------------------------------ T10
def test_t10_a_second_console_takes_a_build_only_when_the_first_has_proven_it(mac):
    mac.listed(mac.build, second_console=True)
    mac.console()
    sim = mac.console("n2")
    start = 1_700_000_000.0
    first = config.console_state_dir(N1)

    def at(hours):
        return lambda: mac.prepare(sim, "n2", now=lambda: start + hours * HOUR)

    chatupdate._add_night(first, "starts", {"sha256": mac.build.sha256, "build": NEW_BUILD, "at": start})
    assert "within the last 12 hours" in refused("one_console", at(11))
    assert "no second restart" in refused("one_console", at(13))
    chatupdate._add_night(first, "proofs", {"sha256": mac.build.sha256, "build": NEW_BUILD, "committed_at": start,
                                            "at": start + HOUR})
    assert "not 12 hours old" in refused("one_console", at(12.5))
    store = LedgerStore(first)
    assert "no longer runs there" in refused("one_console", at(14))
    store.add_running(BuildRow(NEW_BUILD, mac.build.sha256, FROZEN, "auto-pack", start))
    assert at(14)().console_id == "n2"
    mac.listed(mac.build, second_console=False)
    assert "one console" in refused("one_console", at(14))
    mac.listed(mac.build, second_console=True)
    store.record_rollback("timer", start + 2 * HOUR, False)
    assert "rollback" in refused("one_console", at(14))
    assert set(sim.seen) <= {"STATUS", "PING"}, sim.seen


# ------------------------------------------------------------------------------------------------------------ T12
def test_t12_a_server_that_exits_mid_run_leaves_the_latch_and_the_next_call_is_refused(mac):
    sim = mac.console()
    held = Held(sim, "SELF_UPDATE")
    jobs = TreeJobs()
    job = moduleupdate.UpdateJob(mac.prepare(sim))
    jobs.start(job)
    assert held.reached.wait(20)
    assert [entry.cls for entry in entries()] == ["module_update"]  # written before anything was staged
    assert jobs.shutdown(0.1) is None  # it has its latch already: the exit adds none
    held.go.set()
    wait_for(job, sim)
    assert job.state == "cancelled" and sim.count("APPLY") == 0, (job.snapshot(), sim.seen)
    refused("latched", lambda: mac.prepare(sim))


def test_t12_a_run_killed_after_the_apply_leaves_the_latch_and_the_next_call_is_refused(mac, monkeypatch):
    def killed(*_args, **_kwargs):
        raise SystemExit

    sim = mac.console()
    prepared = mac.prepare(sim)
    monkeypatch.setattr(link.Link, "reboot", killed)
    with pytest.raises(SystemExit):
        moduleupdate.UpdateJob(prepared).run()
    assert sim.count("APPLY") == 1 and [entry.cls for entry in entries()] == ["module_update"]
    refused("latched", lambda: mac.prepare(sim))


# ------------------------------------------------------------------------------------------------------------ the tool, T13
class Touched:
    """Counts every way the tool could reach the console: the route lookup, the link target, the link factory."""

    def __init__(self, sim=None) -> None:
        self.sim, self.lookups, self.targets, self.links = sim, 0, 0, 0

    def detect(self):
        self.lookups += 1
        return det(caps=CAPS_ALL)

    def target(self):
        self.targets += 1
        return self.sim.target() if self.sim else link.LinkTarget("127.0.0.1", b"\0" * 8, 9)

    def factory(self, target):
        self.links += 1
        return factory(target)


def tool_rig(directory, sim=None):
    touched, jobs = Touched(sim), TreeJobs()
    specs = build_link_tools(RouteTable(touched.detect, lambda: 0.0), link_target=touched.target,
                             link_factory=touched.factory, jobs=jobs)
    specs += build_tree_tools(LinkFiles(None), None, jobs=jobs)
    screen = make_screen_rig(directory, extra_specs=specs)
    screen.harness.gate.set_job_probe(lambda: running.job_id if (running := jobs.running()) is not None else None)
    touched.lookups = 0  # a first look at start is not the tool's
    return screen, touched, jobs


@pytest.mark.anyio
async def test_the_tool_with_the_update_off_refuses_and_touches_nothing(isolated_env):
    screen, touched, jobs = tool_rig(isolated_env)
    text = await screen.text("n3ds_module_update", build=NEW_BUILD, digits="0" * 8)
    assert text.startswith("REFUSED module_update_off") and "nothing was sent" in text, text
    assert (touched.lookups, touched.targets, touched.links) == (0, 0, 0) and jobs.running() is None


@pytest.mark.anyio
async def test_t13_while_the_job_runs_other_calls_are_busy_and_cancel_stops_it_before_the_apply(mac, isolated_env, monkeypatch):
    monkeypatch.setattr(moduleupdate, "module_update_policy", lambda *_: "auto")
    sim = mac.console()
    held = Held(sim, "SELF_UPDATE")
    screen, _touched, jobs = tool_rig(isolated_env, sim)
    text = await screen.text("n3ds_module_update", build=NEW_BUILD, digits=mac.build.sha256[:8])
    assert "started" in text, text
    job = jobs.get(None)
    assert held.reached.wait(20), sim.seen
    again = await screen.text("n3ds_module_update", build=NEW_BUILD, digits=mac.build.sha256[:8])
    assert again.startswith("REFUSED busy") and f"module update {job.job_id} is running" in again, again
    assert jobs.running() is job  # the server still counts it, so the machine lock is not given up
    assert "will not be applied" in await screen.text("n3ds_job_cancel")
    held.go.set()
    wait_for(job, sim)
    assert job.state == "cancelled" and sim.count("APPLY") == 0, (job.snapshot(), sim.seen)
    assert f"build {NEW_BUILD}" in await screen.text("n3ds_job_status")


@pytest.mark.anyio
async def test_t13_after_the_apply_a_cancel_is_refused(mac, isolated_env, monkeypatch):
    monkeypatch.setattr(moduleupdate, "module_update_policy", lambda *_: "auto")
    sim = mac.console()
    held = Held(sim, "APPLY")
    screen, _touched, jobs = tool_rig(isolated_env, sim)
    assert "started" in await screen.text("n3ds_module_update", build=NEW_BUILD, digits=mac.build.sha256[:8])
    assert held.reached.wait(20), sim.seen
    text = await screen.text("n3ds_job_cancel")
    assert text.startswith("REFUSED busy") and "past the point" in text, text
    held.go.set()
    job = jobs.get(None)
    wait_for(job, sim)
    assert job.code == "updated", job.snapshot()


# ------------------------------------------------------------------------------------------------------------ settle
def test_settle_without_a_terminal_is_refused():
    out, err = io.StringIO(), io.StringIO()
    assert updatecmds.run_settle(out, err, target=None) == 2
    assert "Terminal" in err.getvalue() + out.getvalue()


# ------------------------------------------------------------------------------------------------------------ T15
def modules_of(node, package):
    """The full names an import statement can bind."""
    if isinstance(node, ast.Import):
        return [alias.name for alias in node.names]
    base = node.module or ""
    if node.level:
        base = ".".join(package.split(".")[: len(package.split(".")) - node.level + 1] + ([base] if base else []))
    return [base, *(f"{base}.{alias.name}" for alias in node.names)]


def lint(root: Path) -> list[str]:
    """The four rules over a package folder named ``threeds_mcp``; a list of "rule file:line"."""
    bad = []
    for path in sorted(root.rglob("*.py")):
        rel = path.relative_to(root).as_posix()
        package = ".".join(("threeds_mcp", *Path(rel).parts[:-1]))
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            where = f"{rel}:{getattr(node, 'lineno', 0)}"
            names = modules_of(node, package) if isinstance(node, (ast.Import, ast.ImportFrom)) else []
            if rel.startswith("server/"):
                words = {part for name in names for part in name.split(".")}
                words.update([node.id] if isinstance(node, ast.Name) else [node.attr] if isinstance(node, ast.Attribute) else [])
                if words & {"autoupdate", "run_flow", "updatecmds", "importlib", "__import__"}:
                    bad.append(f"a {where}")
            if rel != "server/moduleupdate.py" and any("chatupdate" in name.split(".") for name in names):
                bad.append(f"b {where}")
            if isinstance(node, ast.Call):
                called = getattr(node.func, "id", getattr(node.func, "attr", ""))
                if called != "run_flow":
                    continue
                if rel not in ("rosalina/updatecmds.py", "rosalina/chatupdate.py"):
                    bad.append(f"c {where}")
                if rel == "rosalina/chatupdate.py":
                    said = {kw.arg: kw.value.value for kw in node.keywords if isinstance(kw.value, ast.Constant)}
                    if said.get("sitting") is not False or said.get("no_commit") is not False:
                        bad.append(f"d {where}")
    return bad


def test_t15_the_package_keeps_the_four_rules():
    assert lint(PACKAGE) == []


@pytest.mark.parametrize(("rule", "name", "source"), [
    ("a", "server/x.py", "from threeds_mcp.rosalina import autoupdate\n"),
    ("a", "server/x.py", "import importlib\n"),
    ("a", "server/x.py", "from ..rosalina.updatecmds import run_apply\n"),
    ("a", "server/x.py", "def f(m):\n    return m.run_flow\n"),
    ("b", "files/x.py", "from threeds_mcp.rosalina import chatupdate\n"),
    ("b", "rosalina/x.py", "from .chatupdate import execute\n"),
    ("c", "files/x.py", "def f(a):\n    a.run_flow()\n"),
    ("d", "rosalina/chatupdate.py", "def f(a, s):\n    a.run_flow(sitting=s, no_commit=False)\n"),
    ("d", "rosalina/chatupdate.py", "def f(a):\n    a.run_flow(sitting=False)\n"),
])
def test_t15_each_rule_catches_its_bad_file(tmp_path, rule, name, source):
    path = tmp_path / name
    path.parent.mkdir(parents=True)
    path.write_text(source)
    assert [line.split()[0] for line in lint(tmp_path)][:1] == [rule], lint(tmp_path)
