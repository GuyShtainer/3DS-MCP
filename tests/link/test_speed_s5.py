"""Fast control S5: the chat's own install runs as a job; every other caller waits for the proven end (T14 to T16).

The fake console and the install rig of the M7-2 tests; made-up title ids and generated CIA files."""

import dataclasses
import hashlib
import json
import subprocess
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import anyio
import pytest

from tests.fakes.console import make_rig
from tests.fakes.clock import FakeClock
from tests.fakes.screens import make_screen_rig
from tests.link.test_m7_2 import TID, TRig, cia_file, manifest_of, trig  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from tests.server_helpers import loaded
from threeds_mcp.config import ConsoleConfig, write_console_config
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.files.treetools import build_tree_tools
from threeds_mcp.install.job import InstallJob
from threeds_mcp.install.link_install import LinkTitles
from threeds_mcp.install.link_tools import build_link_title_tools
from threeds_mcp.link import client as link
from threeds_mcp.run.transcript import RunStore
from threeds_mcp.server import app
from threeds_mcp.server import gate as gate_module
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.dispatch import ConsoleSlot, Dispatcher
from threeds_mcp.server.gate import GateSession, ServerIdentity, StepTag
from threeds_mcp.server.results import Reason, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec
from threeds_mcp.server.wiring import build_wiring
from threeds_mcp.unattended import positions as pos

pytestmark = pytest.mark.anyio

RECORD = "install-open.json"


class Jobbed:
    """The install rig with a job registry, as the server wires it. ``hold`` stops a job just before its latch read."""

    def __init__(self, t: TRig, monkeypatch, *, held: bool = False) -> None:
        self.t, self.jobs = t, TreeJobs()
        self.at_the_look, self.go = threading.Event(), threading.Event()
        if not held:
            self.go.set()
        self.latch: str | None = None
        self.latched_by_job: list[str] = []
        self.latch_on_disk = True
        self.sends: list[int] = []
        self.seen: dict[str, ToolResult] = {}
        real = LinkTitles.install

        def spy(ops, data, *args, **kw):  # noqa: ANN001
            self.sends.append(len(data))
            self.record_at_send = (t.dir_state / RECORD).exists()
            return real(ops, data, *args, **kw)

        monkeypatch.setattr(LinkTitles, "install", spy)
        directory = t.dir_state

        def latched() -> str | None:
            self.at_the_look.set()
            self.go.wait(10.0)
            return self.latch

        def on_unknown(reason: str) -> bool:
            self.latched_by_job.append(reason)
            return self.latch_on_disk

        tools = build_link_title_tools(t.runner, SimpleNamespace(), manifest_of=manifest_of, confirms=t.confirms, jobs=self.jobs,
                                       records=directory, latched=latched, on_unknown=on_unknown)
        install = next(s for s in tools if s.name == "n3ds_title_install")

        def keep(who: str, result: ToolResult) -> ToolResult:
            self.seen[who] = result
            return ok("kept")

        async def as_reset_to(session: GateSession, path: str) -> ToolResult:  # the body, in the caller's own call
            return keep("reset", await install.fn(session, path, "app1"))

        async def as_recipe(session: GateSession, path: str) -> ToolResult:  # a step through the gate
            out = await session._gate.run_step(session, install, {"path": path, "app": "app1"}, tag=StepTag("r", 0, "s", 0, False, True))  # noqa: SLF001
            return keep("recipe", out.result)

        wrappers = [ToolSpec(name, fn, Kind.CONSOLE, name, ToolBudget.of(900.0))
                    for name, fn in (("n3ds_t_reset", as_reset_to), ("n3ds_t_recipe", as_recipe))]
        job_tools = [s for s in build_tree_tools(MagicMock(), SimpleNamespace(), jobs=self.jobs) if s.name.startswith("n3ds_job_")]
        self.rig = make_screen_rig(directory, extra_specs=[*tools, *wrappers, *job_tools])
        self.gate = self.rig.harness.gate
        registry = self.rig.harness.registry
        self.gate.bind_validator(registry.validate_args)
        # served through the dispatcher as the server is (slots.py): only that path marks the chat's own call
        slot = ConsoleSlot("n1", SimpleNamespace(console=self.rig.rig.console, routes=None), registry, self.gate)
        self.install, self.dispatcher = install, Dispatcher([slot])
        registry.bind_dispatcher(self.dispatcher)
        self.rig.harness.mcp = registry.build_mcp()
        self.gate.set_job_probe(lambda: job.job_id if (job := self.jobs.running()) is not None else None)

    async def start(self, path: str) -> str:
        return await self.rig.text("n3ds_title_install", path=path, app="app1")

    async def end(self):
        job = self.jobs.get(None)
        with anyio.fail_after(30):
            while job.active:
                await anyio.sleep(0.01)
        return job


@pytest.fixture
def jobbed(trig, monkeypatch, tmp_path):  # noqa: F811 - the imported fixture
    def make(**kw) -> Jobbed:
        t = trig("--delete-setting", "1")  # the later callers install over the same title
        t.dir_state = tmp_path / "gate"
        t.dir_state.mkdir(exist_ok=True)
        return Jobbed(t, monkeypatch, **kw)

    return make


async def test_the_chat_gets_a_job_and_every_other_caller_the_proven_end(jobbed):
    """T14. Red before S5: build_link_title_tools takes no jobs; a version that asks only ``by_client`` fails the reset caller."""
    j = jobbed(held=True)
    path = cia_file(j.t, pad=20000)
    sha1 = hashlib.sha1(Path(path).read_bytes()).hexdigest()
    first = await j.start(path)
    job = j.jobs.get(None)
    assert job is not None, first
    assert first.startswith("OK") and f"job {job.job_id} started" in first and "installed" not in first and "cia_sha1" not in first, first
    with anyio.fail_after(10):
        await anyio.to_thread.run_sync(j.at_the_look.wait)
    busy = await j.rig.text("n3ds_title_list")
    assert busy.startswith("REFUSED busy") and f"title install {job.job_id}" in busy, busy
    status = await j.rig.text("n3ds_job_status")
    assert f"title install {job.job_id}: running" in status and "installed" not in status, status
    assert not j.sends and not (j.t.dir_state / RECORD).exists()
    j.go.set()
    assert (await j.end()).state == "done"
    assert j.record_at_send is True and not (j.t.dir_state / RECORD).exists() and not j.latched_by_job
    status = await j.rig.text("n3ds_job_status", job_id=job.job_id)
    assert f"{job.job_id}: done" in status and "installed" in status and sha1 in status, status

    for tool in ("n3ds_t_reset", "n3ds_t_recipe"):
        said = await j.rig.text(tool, path=path)
        assert said.startswith("OK"), (said, {k: v.render() for k, v in j.seen.items()})
    # a group, a recipe step or a runner reaches the dispatcher without the client's mark
    j.seen["group"] = await j.dispatcher.call(j.install, {"path": path, "app": "app1"}, None, None)
    assert set(j.seen) == {"reset", "recipe", "group"}
    for who, result in j.seen.items():
        assert result.cls.value == "OK" and result.data["cia_sha1"] == sha1 and "job_id" not in result.data, (who, result.render())
    assert j.jobs.get(None) is job and len(j.sends) == 4


async def test_a_job_stops_before_the_first_byte_on_a_latch_the_switch_or_a_cancel(jobbed):
    """T16. Red without the job's last look (``before_first_byte`` returning None): the title is sent."""
    j = jobbed()
    path = cia_file(j.t, pad=20000)
    everything_on = dict.fromkeys(pos.SWITCHES, pos.ON)
    pos.save(dataclasses.replace(pos.Positions(), levels=everything_on))

    async def stopped(change, undo) -> str:  # noqa: ANN001
        j.at_the_look.clear()
        j.go.clear()
        assert (await j.start(path)).startswith("OK")
        with anyio.fail_after(10):
            await anyio.to_thread.run_sync(j.at_the_look.wait)
        await change()
        j.go.set()
        job = await j.end()
        undo()
        assert job.state in ("failed", "cancelled") and "not sent" in job.message, (job.state, job.message)
        assert not j.sends and not (j.t.dir_state / RECORD).exists()
        return f"{job.state} {job.code}"

    async def latch() -> None:
        j.latch = "a test latch"

    async def switch_off() -> None:
        pos.save(dataclasses.replace(pos.Positions(), levels={**everything_on, "install": pos.OFF}))

    async def cancel() -> None:
        assert "will not be sent" in await j.rig.text("n3ds_job_cancel")

    assert await stopped(latch, lambda: setattr(j, "latch", None)) == "failed latch_set"
    assert await stopped(switch_off, lambda: pos.save(dataclasses.replace(pos.Positions(), levels=everything_on))) == "failed switched_off"
    assert await stopped(cancel, lambda: None) == "cancelled cancelled"
    assert j.t.ops().list().value.find(TID) is None


@pytest.mark.parametrize("on_disk", [True, False])
async def test_an_unknown_end_latches_and_the_record_stays_until_the_latch_is_on_disk(jobbed, monkeypatch, on_disk):
    """T15, the live half. Red for a job that drops its record on any end."""
    j = jobbed()
    j.latch_on_disk = on_disk
    monkeypatch.setattr(LinkTitles, "install", lambda *_a, **_k: link._unknown("proof_unreadable", "INSTALL may have run"))  # noqa: SLF001
    assert (await j.start(cia_file(j.t, pad=20000))).startswith("OK")
    job = await j.end()
    assert job.state == "unknown" and len(j.latched_by_job) == 1 and "n3ds_title_install" in j.latched_by_job[0]
    assert (j.t.dir_state / RECORD).exists() is not on_disk


@pytest.mark.parametrize("writable", [True, False])
async def test_a_server_that_finds_a_dead_servers_record_latches(isolated_env, tmp_path, writable):
    """T15. Red before S5: the start reads no record. The record goes only once the latch is on disk."""
    dead = subprocess.Popen(["true"])  # noqa: ASYNC220 - a pid that is over
    dead.wait()
    (tmp_path / RECORD).write_text(json.dumps({"pid": dead.pid, "job_id": "install-000000-0000"}))
    rig = make_rig(loaded(tmp_path / "cal", ""))
    if not writable:
        def refuse(*_args, **_kwargs):
            raise OSError("no room")

        rig.guard.latch_pending = refuse
    _registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=[], directory=tmp_path)
    if writable:
        assert len(rig.guard.pending) == 1 and "title install" in rig.guard.pending[0] and gate.memory_latch is None
    else:
        assert gate.memory_latch is not None and "title install" in gate.memory_latch and gate.latch_reason()
    assert (tmp_path / RECORD).exists() is not writable


async def test_a_running_server_latches_on_a_record_a_dead_server_left(jobbed, monkeypatch):
    """Review M1. Red when only the start looks: the press or the next install goes on and wipes the trace."""
    j = jobbed()
    path = cia_file(j.t, pad=20000)
    assert (await j.rig.text("n3ds_title_list")).startswith("OK")  # this server is up and has used the console
    dead = subprocess.Popen(["true"])  # noqa: ASYNC220 - a pid that is over
    dead.wait()
    (j.t.dir_state / RECORD).write_text(json.dumps({"pid": dead.pid, "job_id": "install-000000-0000"}))
    pending = j.rig.harness.rig.guard.pending
    monkeypatch.setattr(gate_module, "read_latch", lambda _dir: next(iter(pending), None))  # the fake guard keeps it in memory
    said = await j.start(path)
    assert "REFUSED latch_set" in said and "title install" in said, said
    assert not j.sends and not (j.t.dir_state / RECORD).exists() and "title install" in j.gate.latch_reason()


def test_a_job_keeps_another_installs_record_and_sends_nothing(tmp_path):
    """Review M1, the job's half. Red when the job writes over a record it did not make."""
    (tmp_path / RECORD).write_text('{"pid": 1, "job_id": "install-000000-0000"}')
    job = InstallJob("n1", "install x", None, budget_s=60.0, records=tmp_path, latched=lambda: None,  # type: ignore[arg-type]
                     on_unknown=lambda _r: True, switched_off=lambda: None, on_end=lambda _r: None)
    off = job.before_first_byte()
    assert off is not None and "not sent" in off.text, off
    job.drop_record()
    assert "install-000000-0000" in (tmp_path / RECORD).read_text()


@pytest.mark.parametrize("writable", [True, False])
async def test_a_server_that_exits_in_mid_send_leaves_one_latch(isolated_env, tmp_path, writable):
    """Review missing test 2. Red for an exit that keeps the record once its latch is on disk (the next start latches again), and for a live job
    of our own taken for a dead server's."""

    async def no_neutral() -> bool:
        return True

    write_console_config(ConsoleConfig("127.0.0.1", "L+Y", tools=None))
    wiring = build_wiring(neutral=no_neutral)
    _registry, gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    sending, release = threading.Event(), threading.Event()

    async def send(_session, before_first_byte):  # noqa: ANN001
        assert before_first_byte() is None
        sending.set()
        release.wait(10.0)
        return ok("installed")

    job = InstallJob("n1", "install x", send, budget_s=60.0, records=gate.directory, latched=lambda: None,
                     on_unknown=lambda _r: True, switched_off=lambda: None, on_end=lambda _r: None)
    classes: list[str] = []
    real = wiring.console.guard.latch_pending

    def latch_pending(console_id, reason, *, cls="other", **kw):  # noqa: ANN001
        classes.append(cls)
        if not writable:
            raise OSError("no room")
        return real(console_id, reason, cls=cls, **kw)

    wiring.console.guard.latch_pending = latch_pending
    wiring.jobs.start(job)
    try:
        with anyio.fail_after(10):
            await anyio.to_thread.run_sync(sending.wait)
        gate.recover_install_record()  # what a gated call does: our own live job's record is not a dead server's
        assert not classes and (gate.directory / RECORD).exists(), (classes, gate.latch_reason())
        said = await anyio.to_thread.run_sync(wiring.shutdown_jobs, 0.1)
        assert said is not None and "title install" in said and classes == ["install"], (said, classes)
        assert (gate.directory / RECORD).exists() is not writable
        assert "title install" in gate.latch_reason() and (gate.memory_latch is None) is writable
    finally:
        release.set()


def test_a_run_whose_install_job_failed_cannot_pass(tmp_path, isolated_env):
    """Review m4. Red when the job's end leaves no line, or the PASS rule does not read it: the chat's call said OK."""
    rig = make_rig(loaded(tmp_path / "cal", ""))
    _registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=[], directory=tmp_path)
    for cls, passes in (("OK", True), ("FAILED", False)):
        store = RunStore(tmp_path / cls, FakeClock(), inflight=lambda: 0)
        store.start("install")
        store.record({"tool": "n3ds_title_install", "class": "OK", "latch": ""})  # "job started"
        gate.console = dataclasses.replace(rig.console, run=store)
        job = InstallJob("n1", "install x", _ends(cls), budget_s=60.0, records=tmp_path, latched=lambda: None,
                         on_unknown=lambda _r: True, switched_off=lambda: None,
                         on_end=lambda r: gate.note_job_end("install-1", r.cls.value, "", "c1"))
        job.run()
        refusal = store.pass_refusal(None)
        assert (refusal is None) is passes and (passes or "ended FAILED" in refusal), (cls, refusal)


def _ends(cls: str):
    async def send(_session, _before):  # noqa: ANN001
        return ok("installed") if cls == "OK" else failed(Reason.LINK_ERROR, "the console refused it")

    return send


def test_a_job_whose_thread_cannot_start_is_taken_out_again():
    """Review m6. Red when the job stays registered: the console answers BUSY for the server's life."""

    def no_thread(**_kwargs):
        raise RuntimeError("can't start new thread")

    jobs = TreeJobs(thread_factory=no_thread)
    with pytest.raises(RuntimeError):
        jobs.start(SimpleNamespace(job_id="install-1", active=True, run=lambda: None))  # type: ignore[arg-type]
    assert jobs.running() is None and jobs.get(None) is None
