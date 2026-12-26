"""B5-W6-E: the network fixture on the emulator's batch path (T33), on a fake ``lazpy-py --pyjob`` wrapper, and the boot script's stub on
a real loopback socket. No emulator, no PC, no console: every verdict here is the Python judge's, not an EMULATOR result."""

from __future__ import annotations

import json
import socket
from pathlib import Path

import pytest

from tests.test_emu_batch import BOOT_SCRIPT, FakeWrapper, config
from tests.test_netfix_steps import NETFIX_ID, _plan, _shipped
from threeds_mcp.recipes.backend_emu_batch import run_emulator_batch
from threeds_mcp.server.results import Reason

pytestmark = pytest.mark.anyio

# Recorded from one real job on the PC (EMULATOR, the changed netfix app, script "basic", two presses): the two pulled files and the times.
RECORDED_SCRIPT_WALL_S, RECORDED_JOB_WALL_S = 0.752, 1.635
RECORDED_COUNTS = {
    "routes": {
        "api/GET /ping": {"requests": 2, "faults_served": 0},
        "api/* /data": {"requests": 2, "faults_served": 1},
        "raw/hello": {"requests": 2, "faults_served": 0},
        "echo/hello": {"requests": 2, "faults_served": 0},
    },
    "unexpected": 0, "rejected": 0, "log_capped": 0, "log_errors": 0, "hook_errors": 0,
}
LOG = (
    b'{"t_ms":858,"service":"api","peer":"emulator","method":"GET","path":"/ping","matched":"GET /ping","reply":"200","unexpected":false}' b"\n"
    b'{"t_ms":858,"service":"api","peer":"emulator","method":"GET","path":"/data","matched":"* /data","reply":"503 fault status","unexpected":false}' b"\n"
    b'{"t_ms":858,"service":"raw","peer":"emulator","method":"","path":"","matched":"hello","reply":"","unexpected":false}' b"\n"
    b'{"t_ms":875,"service":"echo","peer":"emulator","method":"","path":"","matched":"hello","reply":"","unexpected":false}' b"\n"
    b'{"t_ms":1078,"service":"api","peer":"emulator","method":"GET","path":"/ping","matched":"GET /ping","reply":"200","unexpected":false}' b"\n"
    b'{"t_ms":1078,"service":"api","peer":"emulator","method":"GET","path":"/data","matched":"* /data","reply":"200","unexpected":false}' b"\n"
    b'{"t_ms":1078,"service":"raw","peer":"emulator","method":"","path":"","matched":"hello","reply":"","unexpected":false}' b"\n"
    b'{"t_ms":1078,"service":"echo","peer":"emulator","method":"","path":"","matched":"hello","reply":"","unexpected":false}' b"\n"
)

_HEAD = f'format = 1\nname = "net"\nrevision = 1\ntitle = "t"\napp = "netfix"\ntitle_id = "{NETFIX_ID}"\n[build]\nexpect = "none"\n'
_PRESS = '[[step]]\ndo = "press"\nbuttons = ["A"]\n[[step]]\ndo = "sleep"\nseconds = 2\n'


def _expect(sid: str, service: str, extra: str) -> str:
    return f'[[step]]\nid = "{sid}"\ndo = "expect_net"\nservice = "{service}"\n{extra}\n'


def _recipe(*late: str, early: str = "", phase: str = "") -> str:
    """fixture, launch, press, [early check], press, late checks."""
    return (_HEAD + '[[step]]\ndo = "net_fixture"\nscript = "basic"\n[[step]]\ndo = "launch"\n' + _PRESS + early + phase + _PRESS
            + "".join(late))


EARLY = _expect("early", "api", 'route = "GET /ping"\ncount = 1\nop = "eq"')  # true before the second press; false on the whole log
LATE = _expect("late", "api", 'route = "* /data"\ncount = 2\nop = "eq"')
LAST = _expect("last", "api", 'since = "last"\nfaults_served = { op = "ge", value = 1 }')
PHASE = '[[step]]\nid = "outage"\ndo = "net_fixture"\nphase = "outage"\n'


class NetWrapper(FakeWrapper):
    """``FakeWrapper`` for a net recipe: it checks the stub's inputs and writes the two files the real job leaves."""

    def __init__(self, counts: object = None, log: bytes | None = LOG, raw_counts: bytes | None = None) -> None:
        super().__init__(reply={"wall_s": RECORDED_SCRIPT_WALL_S}, res={"wall_s": RECORDED_JOB_WALL_S})
        self.counts = RECORDED_COUNTS if counts is None else counts
        self.log, self.raw_counts = log, raw_counts
        self.plans: list[dict] = []

    def check_spec(self, argv, spec) -> None:
        assert spec["owner"] == "3dsmcp" and spec["pull"] == ["net.jsonl", "net_counts.json"]
        assert spec["cas"]["emu_batch_boot.py"] == str(BOOT_SCRIPT)
        assert all(Path(spec["cas"][n]).is_file() for n in ("stub.py", "netlog.py", "net_plan.json"))
        args = spec["argv"]
        assert args[args.index("--net-plan") + 1] == "{I}/net_plan.json"
        assert args[args.index("--net-address") + 1] == "3ds-mcp/netfix/net.txt"
        self.plans.append(json.loads(Path(spec["cas"]["net_plan.json"]).read_text()))

    def __call__(self, argv, env, timeout):
        done = super().__call__(argv, env, timeout)
        into = Path(self.specs[-1]["into"])
        if self.log is not None:
            (into / "net.jsonl").write_bytes(self.log)
        if self.raw_counts is not None:
            (into / "net_counts.json").write_bytes(self.raw_counts)
        elif self.counts != "missing":
            (into / "net_counts.json").write_text(json.dumps(self.counts))
        return done


async def _go(tmp_path, wrapper, text, name="net"):
    cfg = config(tmp_path, wrapper)
    planned = _plan(text, name=name)
    return await run_emulator_batch(planned, tmp_path / "run", lambda: cfg, run_id="emu-n")


def _by_id(got):
    return {r.id: r for r in got.records}


async def test_t33_a_late_check_is_judged_on_the_final_counters_and_an_early_one_is_skipped(tmp_path):
    wrapper = NetWrapper()
    got = await _go(tmp_path, wrapper, _recipe(LATE, LAST, early=EARLY, phase=PHASE))
    records = _by_id(got)
    assert records["early"].skipped == "not on the emulator", records["early"]
    assert records["late"].cls.name == "OK" and not records["late"].skipped
    assert records["last"].skipped == records["outage"].skipped == "not on the emulator"
    assert got.verdict == "UNPROVEN" and {"early", "last", "outage"} <= set(got.skipped) and "late" not in got.skipped
    doc = json.loads((tmp_path / "run" / "results.json").read_text())
    assert doc["route"] == "emulator"
    assert wrapper.plans[0]["services"][0]["name"] == "api"  # the script "basic" went up as the JSON plan
    assert (tmp_path / "run" / "net-emu.jsonl").read_bytes() == LOG


async def test_only_late_checks_can_pass_and_the_reply_says_emulator(tmp_path):
    got = await _go(tmp_path, NetWrapper(), _recipe(LATE, _expect("raw", "raw", 'exchange = "hello"\ncount = 2\nop = "eq"')))
    assert got.verdict == "PASS" and got.skipped == ()
    doc = json.loads((tmp_path / "run" / "results.json").read_text())
    assert doc["route"] == "emulator" and "emulator" in doc["tags"]
    assert _by_id(got)["late"].text.startswith("EMULATOR: ")


async def test_a_missed_late_check_fails_as_a_net_check_not_as_an_internal_fault(tmp_path):
    after = '[[step]]\ndo = "sleep"\nseconds = 1\n'
    got = await _go(tmp_path, NetWrapper(), _recipe(after, _expect("late", "api", 'route = "GET /ping"\ncount = 1\nop = "eq"')))
    assert got.verdict == "FAIL" and "replay" not in got.reason
    assert _by_id(got)["late"].reason is Reason.NET_CHECK_FAILED and "requests is 2" in _by_id(got)["late"].text


_PING = _expect("early", "api", 'route = "GET /ping"')
_FIXTURE = _HEAD + '[[step]]\ndo = "net_fixture"\nscript = "basic"\n'


@pytest.mark.parametrize("text", [
    _FIXTURE + _PING + '[[step]]\ndo = "launch"\n[[step]]\ndo = "sleep"\nseconds = 5\n',
    _FIXTURE + '[[step]]\ndo = "launch"\n' + _PRESS + _PING + '[[step]]\ndo = "sleep"\nseconds = 30\n',
    _FIXTURE + _PING + '[[step]]\ndo = "launch"\n',
    _FIXTURE + '[[step]]\ndo = "launch"\n' + _PRESS + _PING + '[[step]]\ndo = "audio"\nseconds = 5\n',
], ids=["before-the-launch", "before-a-later-sleep", "only-a-launch-after", "only-audio-after"])
async def test_a_check_before_later_guest_time_is_skipped(tmp_path, text):
    got = await _go(tmp_path, NetWrapper(), text)
    assert _by_id(got)["early"].skipped == "not on the emulator", _by_id(got)["early"]
    assert got.verdict == "UNPROVEN"


async def test_the_shipped_emulator_recipe_passes_on_the_recorded_job(tmp_path):
    got = await _go(tmp_path, NetWrapper(), _shipped("net-late"), name="net-late")
    assert got.verdict == "PASS" and got.skipped == (), (got.reason, got.skipped)


async def test_a_request_off_the_script_fails_a_late_check(tmp_path):
    got = await _go(tmp_path, NetWrapper({**RECORDED_COUNTS, "unexpected": 1}), _recipe(LATE))
    assert got.verdict == "FAIL" and _by_id(got)["late"].reason is Reason.NET_CHECK_FAILED


@pytest.mark.parametrize("wrapper", [
    NetWrapper("missing"), NetWrapper(raw_counts=b'{"routes": {'), NetWrapper(log=None), NetWrapper(log=LOG + b'{"t_ms":2'),
], ids=["no-counts", "torn-counts", "no-log", "torn-log"])
async def test_a_missing_or_torn_pulled_file_leaves_the_checks_unproven(tmp_path, wrapper):
    got = await _go(tmp_path, wrapper, _recipe(LATE))
    assert got.verdict == "UNPROVEN" and _by_id(got)["late"].skipped.startswith("the stub's result")
    assert _by_id(got)["late"].cls.name == "OK"  # skipped, not UNKNOWN: nothing latches


def _boot():
    import importlib.util  # noqa: PLC0415

    spec = importlib.util.spec_from_file_location("emu_batch_boot_net", BOOT_SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _windows_default_loop():
    raise NotImplementedError("Windows' default loop has no add_reader")


def test_the_boot_scripts_stub_serves_loopback_and_leaves_its_two_files(tmp_path, monkeypatch):
    import shutil  # noqa: PLC0415
    import sys  # noqa: PLC0415

    from threeds_mcp.netfix import netlog, script, stub  # noqa: PLC0415

    inputs = tmp_path / "in"
    inputs.mkdir()
    for module in (stub, netlog):
        shutil.copy(module.__file__, inputs)
    basic = Path(__file__).resolve().parents[1] / "recipes" / "netfix" / "net" / "basic.toml"
    (inputs / "net_plan.json").write_text(json.dumps(script.load(basic)))
    monkeypatch.setattr(sys, "path", list(sys.path))
    monkeypatch.delattr("os.fchmod")  # the PC's Python 3.10 has none (Windows)
    monkeypatch.setattr("asyncio.new_event_loop", _windows_default_loop)  # nor does its default loop have add_reader
    for name in ("stub", "netlog"):  # the job imports the uploaded copies by these names
        monkeypatch.delitem(sys.modules, name, raising=False)
    served = _boot().NetStub(str(inputs / "net_plan.json"), str(tmp_path / "net.jsonl"), str(tmp_path / "net_counts.json"))
    served.start()
    try:
        address = served.write_address(str(tmp_path / "sd"), "3ds-mcp/netfix/net.txt")
        lines = Path(address).read_text().splitlines()
        assert len(lines[0]) == len("nonce=") + 32 and [ln.split("=")[0] for ln in lines[1:]] == ["api", "raw", "echo"]
        port = int(lines[1].rsplit(":", 1)[1])
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.sendall(b"GET /ping HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
            assert b"pong" in conn.makefile("rb").read()
    finally:
        served.stop()
    counts = json.loads((tmp_path / "net_counts.json").read_text())
    assert counts["routes"]["api/GET /ping"]["requests"] == 1 and counts["unexpected"] == 0
    read = netlog.read_log(str(tmp_path / "net.jsonl"))
    assert read.ok and [e["matched"] for e in read.entries] == ["GET /ping"]
