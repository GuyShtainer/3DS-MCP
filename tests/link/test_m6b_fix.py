"""M6b fix round 1: the grant view, the proven OK of a lost upload, the Mac's first wall and read scope on the link, the budget
on every blocking step, and the ERR-once rule of an upload. Scripted console (frames counted) or the fake clock; throwaway
keys, loopback only, temp config folder (``isolated_env``)."""

import hashlib
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.link.waitclock import WaitClock, advance, line_now
from tests.fakes.screens import make_screen_rig
from tests.link.scripted import status_payload
from tests.link.test_routing import KEY, SCALE, anyio_backend, det, make  # noqa: F401 - fixtures
from threeds_mcp.files.grants import GrantLog, build_grant_tools, grant_change
from threeds_mcp.files.policy import Policy
from threeds_mcp.files.tools import LinkFiles, build_file_tools, build_link_file_tools
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server import linkrun
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
WORDS = "yes, let it write to the stuff folder"
COMMANDS = (frames.T_FS_WRITE_BEGIN, frames.T_FS_DELETE, frames.T_FS_MKDIR, frames.T_FS_RENAME, frames.T_FS_STAT, frames.T_FS_READ,
            frames.T_FS_LIST, frames.T_FS_HASH)


def console_with(make, granted: list[str], seen: list[int]):
    """A scripted console that lists ``granted``, notes every file command it gets and refuses it (nothing is done)."""

    def note(c, f):
        seen.append(f.type)
        c.err(frames.ErrorCode.NOT_FOUND)

    def listing(c, f):
        c.ok(bytes([len(granted)]) + b"".join(frames.encode_path(x) for x in granted))

    def scenario(conn):
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_GRANT_LIST: listing,
                    **{t: note for t in COMMANDS}})

    return make(scenario)


class Tools:
    """The file, link-file and grant tools through the gate against ``console``."""

    def __init__(self, console, directory, tmp: Path, *, target_ok: bool = True, policy: Policy | None = None):
        self.view = GrantView()
        self.table = RouteTable(lambda: det(), lambda: 0.0)
        self.table.refresh()
        target = link.LinkTarget("127.0.0.1", KEY, console.port) if target_ok else None
        self.runner = LinkRunner(self.table, self.view, link_target=lambda: target,
                                 link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0))
        self.link_files = LinkFiles(self.runner, policy)
        stub = SimpleNamespace(run=SimpleNamespace(current=lambda: None, record=lambda event: None))
        files = SimpleNamespace(cap_bytes=1000)
        specs = [*build_file_tools(stub, files, put_sources=lambda: [str(tmp)], link_files=self.link_files),  # type: ignore[arg-type]
                 *build_link_file_tools(self.link_files, stub), *build_grant_tools(self.runner, self.view, GrantLog())]
        self.rig = make_screen_rig(directory, extra_specs=specs)
        self.source_file = tmp / "up.bin"
        self.source_file.write_bytes(b"abc" * 100)

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)


LOGS_POLICY = lambda: Policy(lambda: [Manifest("demo", "000400000F3DE7AA", "demo", logs=("sdmc:/3ds/demo/logs",))], lambda: [], lambda: [])  # noqa: E731


@pytest.fixture
def tools_for(make, isolated_env, tmp_path):
    def build(granted: list[str], **kw):
        seen: list[int] = []
        return Tools(console_with(make, granted, seen), isolated_env, tmp_path, **kw), seen

    return build


# ---- B1: grants widen the link wall only, and only while the list was read ------------------------------------------------
async def test_a_failed_grant_list_empties_the_view_and_the_old_grant_is_refused(make, isolated_env, tmp_path):
    reads = {"n": 0}

    def listing(c, f):
        reads["n"] += 1
        if reads["n"] > 1:
            c.err(frames.ErrorCode.BUSY)
        else:
            c.ok(bytes([1]) + frames.encode_path("/stuff"))

    seen: list[int] = []
    console = make(lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_GRANT_LIST: listing,
                                           frames.T_FS_WRITE_BEGIN: lambda c, f: seen.append(f.type)}))
    t = Tools(console, isolated_env, tmp_path)
    assert (await t.text("n3ds_grants")).startswith("OK") and t.view.folders == ["/stuff"]
    text = await t.text("n3ds_put", local=str(t.source_file), path="/stuff/x.bin")  # this connect's GRANT_LIST fails
    assert text.startswith("FAILED") and "not_granted" not in text, text  # re-check 2 N1: the read failed, the user is not asked again
    assert t.view.folders == [] and not t.view.known and not seen


async def test_the_view_is_emptied_when_the_route_is_lost(tools_for):
    t, _ = tools_for(["/stuff"])
    assert (await t.text("n3ds_grants")).startswith("OK") and t.view.folders == ["/stuff"]
    t.table.mark_lost("test")
    assert t.view.folders == [] and not t.view.known


def test_the_stock_policy_has_no_grants_parameter_and_wiring_gives_it_none():
    """Re-check 2 S1: the grants widen the link wall mirror only. ``Policy`` cannot take them (so no later edit of the wiring can
    reopen the old B1), and the stock ``SdFiles`` policy refuses a granted folder even with the view filled."""
    import inspect

    from threeds_mcp.files.policy import Policy

    assert "grants" not in inspect.signature(Policy.__init__).parameters
    assert not hasattr(Policy, "in_allowed_roots") and not hasattr(Policy, "granted_folders")
    assert not Policy(lambda: [], lambda: [], lambda: []).can_write("sdmc:/stuff/a.bin")


# ---- B3 and the read scope: the Mac's first wall, nothing sent --------------------------------------------------------------
@pytest.mark.parametrize(("tool", "kw"), [
    ("n3ds_put", {"path": "/3ds-mcp/probe/x/commit.bin"}), ("n3ds_put", {"path": "/3ds-mcp/testapp/boot.txt"}),
    ("n3ds_rm", {"path": "/3ds-mcp/testapp/boot.txt"}), ("n3ds_rm", {"path": "/3ds-mcp/probe/x/answer.bin"}),
    ("n3ds_rm", {"path": "/3ds/edges.csv"}), ("n3ds_mkdir", {"path": "/3ds-mcp/probe/new"}),
    ("n3ds_rename", {"source": "/3ds-mcp/a.txt", "target": "/3ds-mcp/frames.csv"}),
])
async def test_the_probe_tree_and_the_evidence_logs_are_refused_with_no_command_frame(tools_for, tool, kw):
    t, seen = tools_for([])
    if tool == "n3ds_put":
        kw = {**kw, "local": str(t.source_file)}
    text = await t.text(tool, **kw)
    assert text.startswith("REFUSED") and "path_policy" in text, text
    assert not seen


@pytest.mark.parametrize(("tool", "path"), [(tool, path) for tool in ("n3ds_get", "n3ds_ls", "n3ds_exists", "n3ds_hash")
                                            for path in ("/luma/mcp/grants.txt", "/luma/mcp/mcp.ini", "/luma/mcp/key.bin", "/stuff/x.bin")])
async def test_the_link_reads_only_the_policy_read_list_and_dumps(tools_for, tool, path):
    t, seen = tools_for(["/stuff"])  # a granted folder is write-only: not readable either
    text = await t.text(tool, path=path)
    assert text.startswith("REFUSED") and "path_policy" in text, text
    assert not seen


@pytest.mark.parametrize(("tool", "path"), [(tool, path) for tool in ("n3ds_get", "n3ds_ls", "n3ds_exists", "n3ds_hash")
                                            for path in ("/3ds-mcp/t/a.bin", "/luma/dumps/arm11/crash.dmp")])
async def test_the_own_folder_and_the_crash_dumps_are_read_through_the_link(tools_for, tool, path):
    t, seen = tools_for([])
    await t.text(tool, path=path)
    assert seen  # not refused by the Mac: the frame went to the console


async def test_a_put_through_the_gate_is_granted_or_not_granted(tools_for):
    t, seen = tools_for(["/stuff"])
    text = await t.text("n3ds_put", local=str(t.source_file), path="/other/x.bin")
    assert text.startswith("REFUSED") and "not_granted" in text and "n3ds_grant_folder" in text and not seen
    await t.text("n3ds_put", local=str(t.source_file), path="/stuff/x.bin")
    assert seen == [frames.T_FS_STAT, frames.T_FS_WRITE_BEGIN]  # the grant opened the wall: the console was asked (and said no, in this script)


async def test_a_new_top_level_folder_asks_for_the_grant(tools_for):
    t, seen = tools_for([])
    text = await t.text("n3ds_mkdir", path="/stuff")
    assert text.startswith("REFUSED") and "not_granted" in text and "n3ds_grant_folder" in text and not seen


async def test_grant_tools_are_refused_when_not_paired(tools_for):
    t, _ = tools_for([], target_ok=False)
    for tool, kw in (("n3ds_grant_folder", {"folders": ["/stuff"], "user_words": WORDS}), ("n3ds_grant_revoke", {"folder": "/stuff", "user_words": WORDS}),
                     ("n3ds_grants", {})):
        text = await t.text(tool, **kw)
        assert text.startswith("REFUSED"), (tool, text)


# ---- B2: a lost upload reply settled OK by proof is a full OK --------------------------------------------------------------
DATA = b"hello world" * 1000
SHA = hashlib.sha256(DATA).digest()


def upload_console(make, state: int, hash_equal: bool):
    asked = {"n": 0}

    def begin(c, f):
        c.ok(b"\0" * 8 + bytes(32))

    def end(c, f):
        raise ConnectionError  # the reply is lost

    def query(c, f):
        c.ok(bytes([state]))

    def fshash(c, f):
        c.ok((SHA if hash_equal else bytes(32)) + len(DATA).to_bytes(8, "little"))

    def scenario(conn):
        asked["n"] += 1
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_FS_WRITE_BEGIN: begin, frames.T_DATA: lambda c, f: None,
                    frames.T_FS_WRITE_END: end, frames.T_OP_QUERY: query, frames.T_FS_HASH: fshash})

    return make(scenario)


@pytest.mark.parametrize(("state", "hash_equal", "kind"), [(int(frames.OpState.DONE_OK), False, ResultKind.OK),
                                                           (int(frames.OpState.STARTED), True, ResultKind.OK),
                                                           (int(frames.OpState.STARTED), False, ResultKind.FAILED)])
def test_a_lost_write_end_reply_settled_by_proof(make, state, hash_equal, kind):
    console = upload_console(make, state, hash_equal)
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        done = FsOps(lk).write("/3ds-mcp/up.bin", DATA, 600.0)
    assert done.kind is kind, done
    if kind is ResultKind.OK:
        assert done.value == {"size": len(DATA), "sha256": SHA.hex(), "resumes": 0}


async def test_the_tool_answers_ok_after_a_lost_write_end_reply(make, isolated_env, tmp_path):
    console = upload_console(make, int(frames.OpState.DONE_OK), False)
    t = Tools(console, isolated_env, tmp_path)
    t.source_file.write_bytes(DATA)
    text = await t.text("n3ds_put", local=str(t.source_file), path="/3ds-mcp/up.bin")
    assert text.startswith("OK") and SHA.hex() in text, text


# ---- ERR-once, S1, S4, S5: against a stub link and a fake clock --------------------------------------------------------------
class FakeClock:
    def __init__(self):
        self.t = 0.0

    def now(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class StubClient:
    def __init__(self, clock, *, err_after=None, per_chunk=1.0):
        self.clock, self.err_after, self.per_chunk = clock, err_after, per_chunk
        self.sent: list[int] = []
        self.chunks = 0
        self.closed = False

    def call_s(self, frame_type, payload, *, silence_s=60.0, deadline=None, flags=0):
        self.sent.append(frame_type)
        if frame_type == frames.T_FS_WRITE_BEGIN:
            return b"\0" * 8 + bytes(32)
        return b""

    def send_data(self, chunk, timeout_s=None):
        self.clock.t += self.per_chunk
        self.chunks += 1

    def poll_console_error(self):
        if self.err_after is not None and self.chunks >= self.err_after:
            raise link.ConsoleError(frames.ErrorCode.IO, 0)

    def close(self):
        self.closed = True


class StubLink:
    def __init__(self, client):
        self.clock, self.client_ = client.clock, client
        self.settled: list = []

    def new_op_id(self, **_):
        return bytes(16)

    def client(self, role=0):
        return self.client_

    def close_role(self, role):
        pass

    def settle(self, op, since=None):
        self.settled.append(op)
        return link._failed("cancelled", "op_query:cancelled", "undone")


def stub_write(per_chunk, budget, err_after=None, size=8 * 65536):
    clock = FakeClock()
    client = StubClient(clock, err_after=err_after, per_chunk=per_chunk)
    stub = StubLink(client)
    return FsOps(stub), client, stub, clock  # type: ignore[arg-type]


def test_an_err_seen_during_the_data_settles_the_upload_with_no_write_end():
    ops, client, stub, _ = stub_write(0.1, 100.0, err_after=2)
    done = ops.write("/3ds-mcp/x.bin", b"x" * (8 * 65536), 100.0)
    assert done.kind is ResultKind.FAILED and done.code == "io", done
    assert frames.T_FS_WRITE_END not in client.sent and frames.T_ABORT not in client.sent and not stub.settled


def test_a_slow_upload_ends_before_the_budget_and_never_sends_write_end():
    ops, client, stub, clock = stub_write(5.0, 30.0)
    done = ops.write("/3ds-mcp/x.bin", b"x" * (40 * 65536), 30.0)
    assert done.kind is not ResultKind.OK and done.kind is not ResultKind.REFUSED, done  # S4: never REFUSED after frames went out
    assert clock.now() <= 30.0 and client.closed and frames.T_FS_WRITE_END not in client.sent
    assert len(stub.settled) == 1  # settled by OP_QUERY (the console writes `cancel` for the drop), not guessed


# ---- S1: the runner marks the effect pending and clears it on the async side ------------------------------------------------
async def test_the_runner_marks_the_effect_before_the_thread_and_clears_it_after(make, isolated_env):
    console = make(lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)),
                                           frames.T_GRANT_LIST: lambda c, f: c.ok(bytes([0]))}))
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", KEY, console.port)
    runner = LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0))
    events: list[str] = []
    session = SimpleNamespace(time_left_s=lambda: 30.0, mark_effect_pending=lambda text: events.append("mark"),
                              clear_effect_pending=lambda: events.append("clear"))

    def call(lk, budget_s):
        events.append("work")
        return link.Settled(ResultKind.OK, "ok", "console_reply")

    await runner.run(session, "n3ds_put", "put", call, effect="x")  # type: ignore[arg-type]
    assert events == ["mark", "work", "clear"]


# ---- re-check 2 B1: a folder rename or delete must not move the evidence out of the wall, or plant a fake ----------------------
@pytest.mark.parametrize(("tool", "kw"), [
    ("n3ds_put", {"path": "/3ds/demo/logs/run.csv"}), ("n3ds_rm", {"path": "/3ds/demo/logs/run.csv"}),  # manifest `logs`, the direct paths
    ("n3ds_rename", {"source": "/3ds/demo", "target": "/3ds/moved"}),  # the ancestor of the logs folder moves away
    ("n3ds_rename", {"source": "/3ds/fake", "target": "/3ds/demo"}),  # a planted folder takes the ancestor's place
    ("n3ds_rename", {"source": "/3ds/demo/logs", "target": "/3ds/demo/old"}),
    ("n3ds_rename", {"source": "/3ds-mcp/testapp", "target": "/3ds-mcp/old"}),  # the test app's evidence moves away
    ("n3ds_rename", {"source": "/3ds-mcp/old", "target": "/3ds-mcp/testapp"}),
    ("n3ds_rename", {"source": "/3ds-mcp/fsmatrix", "target": "/3ds-mcp/old"}),
    ("n3ds_rm", {"path": "/3ds/demo"}), ("n3ds_rm", {"path": "/3ds-mcp/testapp"}),  # a delete of a folder that holds evidence
    # re-check 3 N3: case, trailing slash and `sdmc:` variants of the same folders
    ("n3ds_rename", {"source": "/3DS/Demo/", "target": "/3ds/m"}),
    ("n3ds_rename", {"source": "/3ds/fake", "target": "SDMC:/3DS/DEMO/"}),
    ("n3ds_rm", {"path": "/3Ds/dEmo/"}),
    ("n3ds_rename", {"source": "/3ds-mcp/TestApp/", "target": "/3ds-mcp/o"}),
    # re-check 3 N6: a file put at an evidence folder's own path, or at an ancestor, would stand where the app makes its folder
    ("n3ds_put", {"path": "/3ds/demo"}), ("n3ds_put", {"path": "/3ds-mcp/testapp"}), ("n3ds_put", {"path": "/3ds/DEMO/"}),
])
async def test_a_folder_that_holds_evidence_is_never_renamed_or_removed(tools_for, tool, kw):
    t, seen = tools_for([], policy=LOGS_POLICY())
    if tool == "n3ds_put":
        kw = {**kw, "local": str(t.source_file)}
    text = await t.text(tool, **kw)
    assert text.startswith("REFUSED") and "path_policy" in text, text
    assert not seen


async def test_a_file_type_logs_entry_protects_its_folder_too(tools_for):
    """Re-check 3 N3: a manifest whose ``logs`` names a file keeps that file's folder in place, whatever the case."""
    policy = Policy(lambda: [Manifest("demo", "000400000F3DE7AA", "demo", logs=("sdmc:/3ds/other/boot.txt",))], lambda: [], lambda: [])
    t, seen = tools_for([], policy=policy)
    text = await t.text("n3ds_rename", source="/3ds/x", target="/3ds/Other")
    assert text.startswith("REFUSED") and "path_policy" in text, text
    assert not seen


@pytest.mark.parametrize(("tool", "kw", "frame"), [
    ("n3ds_rename", {"source": "/3ds/other", "target": "/3ds/other2"}, frames.T_FS_RENAME),  # a sibling folder: still allowed
    ("n3ds_rename", {"source": "/3ds/demo2", "target": "/3ds/demo3"}, frames.T_FS_RENAME),  # a name that only starts like the ancestor
    ("n3ds_rm", {"path": "/3ds/demo2/a.txt"}, frames.T_FS_DELETE),
])
async def test_a_sibling_of_an_evidence_folder_is_still_changeable(tools_for, tool, kw, frame):
    t, seen = tools_for([], policy=LOGS_POLICY())
    await t.text(tool, **kw)
    assert frame in seen  # the Mac's wall let it through: the (scripted) console got the command


# ---- re-check 2 S2: a malformed GRANT_LIST is FAILED, sends nothing and sets no latch -----------------------------------------
@pytest.mark.parametrize("reply", [b"", bytes([1]) + b"\x05\x00ab", bytes([0]) + b"extra"])
async def test_a_malformed_grant_list_fails_the_call_with_nothing_sent_and_no_latch(make, isolated_env, tmp_path, reply):
    seen: list[int] = []

    def note(c, f):
        seen.append(f.type)
        c.err(frames.ErrorCode.NOT_FOUND)

    console = make(lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)),
                                           frames.T_GRANT_LIST: lambda c, f: c.ok(reply), **{t: note for t in COMMANDS}}))
    t = Tools(console, isolated_env, tmp_path)
    text = await t.text("n3ds_put", local=str(t.source_file), path="/stuff/x.bin")
    assert text.startswith("FAILED") and "LATCH" not in text and "UNKNOWN" not in text, text
    assert not seen
    again = await t.text("n3ds_exists", path="/3ds-mcp/x.bin")
    assert "latch_set" not in again, again


# ---- re-check 2 N3: a cleared view forgets its last answer -----------------------------------------------------------------
def test_clear_forgets_the_last_grant_list_answer():
    view = GrantView()
    view.last = link.Settled(ResultKind.OK, "ok", "console_reply", value=["/stuff"])
    view.set(["/stuff"])
    view.clear()
    assert view.last is None and view.folders == [] and not view.known


# ---- re-check 2 N4: resume, cap and send timeout ---------------------------------------------------------------------------------
def test_a_resume_whose_reconnect_is_not_paired_never_turns_refused(make):
    """The first attempt sent data and dropped; the console is then unpaired, so the resume cannot connect: the answer is the
    settled one of the first attempt (FAILED cancelled here), never REFUSED."""
    def scenario(conn):
        def begin(c, f):
            c.ok(b"\0" * 8 + bytes(32))

        def data(c, f):
            c.console.key = b""  # the key is gone from now on: HELLO_R says unpaired
            raise ConnectionError

        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_FS_WRITE_BEGIN: begin, frames.T_DATA: data,
                    frames.T_OP_QUERY: lambda c, f: c.ok(bytes([int(frames.OpState.CANCELLED)]))})

    console = make(scenario)
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        done = FsOps(lk).write("/3ds-mcp/up.bin", DATA, 600.0)
    assert done.kind in (ResultKind.FAILED, ResultKind.UNKNOWN), done
    assert done.kind is not ResultKind.REFUSED


async def test_a_put_over_the_link_cap_is_refused_with_nothing_sent(tools_for):
    from threeds_mcp.files.tools import LINK_PUT_CAP_BYTES

    t, seen = tools_for(["/stuff"])
    t.source_file.write_bytes(b"x" * (LINK_PUT_CAP_BYTES + 1))
    text = await t.text("n3ds_put", local=str(t.source_file), path="/3ds-mcp/big.bin")
    assert text.startswith("REFUSED") or text.startswith("FAILED"), text
    assert not seen


def test_a_send_that_blocks_is_cut_at_its_timeout():
    """``LinkClient._send(timeout_s)`` puts the timeout on ``sendall``: a socket that never takes the bytes raises within it."""
    class Blocked:
        timeout = None

        def settimeout(self, value):
            self.timeout = value

        def sendall(self, raw):
            raise TimeoutError

        def close(self):
            pass

    client = link.LinkClient("127.0.0.1", 1, bytes(frames.KEY_LEN), clock=link.Clock(SCALE))
    blocked = Blocked()
    client._sock = blocked  # type: ignore[assignment]
    started = time.monotonic()
    with pytest.raises(link.LinkLost):
        client.send_data(b"x" * 10, timeout_s=5.0)
    assert blocked.timeout == pytest.approx(5.0 / SCALE) and time.monotonic() - started < 4.5 and not client.is_open


# ---- re-check 2 S1 (old): every wait ends with the call's budget ----------------------------------------------------------------
def slow_console(make, delay_s: float):
    """Every reply takes ``delay_s`` clock seconds (the Mac's clock runs SCALE times faster than the wall)."""

    def slow(reply):
        def handler(c, f):
            c.hold(delay_s)
            reply(c, f)

        return handler

    def scenario(conn):
        conn.serve({frames.T_STATUS: slow(lambda c, f: c.ok(status_payload(boot=5))),
                    frames.T_GRANT_LIST: slow(lambda c, f: c.ok(bytes([0]))),
                    frames.T_FS_WRITE_BEGIN: slow(lambda c, f: c.ok(b"\0" * 8 + bytes(32))),
                    frames.T_DATA: lambda c, f: None, frames.T_FS_WRITE_END: slow(lambda c, f: c.ok()),
                    frames.T_OP_QUERY: slow(lambda c, f: c.ok(bytes([int(frames.OpState.STARTED)]))),
                    frames.T_FS_HASH: slow(lambda c, f: c.ok(bytes(32) + bytes(8)))})

    return make(scenario)


def test_a_put_with_slow_replies_returns_within_its_budget_plus_one_poll(make):
    console = slow_console(make, 9.0)
    clock = WaitClock(SCALE)
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=clock, io_timeout=10.0) as lk:
        started = clock.now()
        lk.set_limit(started + 10.0)
        done = FsOps(lk).write("/3ds-mcp/up.bin", DATA, 10.0)
        elapsed = clock.now() - started
    assert done.kind is not ResultKind.OK and done.kind is not ResultKind.REFUSED, done
    assert elapsed <= 10.0 + link.POLL_S + 1.5, elapsed  # the budget, one poll, and the poll loop's own granularity


def test_the_grant_list_read_ends_with_the_limit_not_after_sixty_seconds(make):
    console = slow_console(make, 40.0)
    clock = WaitClock(SCALE)
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=clock, io_timeout=10.0) as lk:
        started = clock.now()
        lk.set_limit(started + 10.0)
        settled = GrantView().refresh(lk)
        elapsed = clock.now() - started
    assert settled.kind is ResultKind.FAILED, settled
    assert elapsed <= 10.0 + link.POLL_S + 1.5, elapsed


def test_no_connect_starts_past_the_limit(make):
    console = slow_console(make, 0.0)
    clock = WaitClock(SCALE)
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=clock, io_timeout=10.0) as lk:
        lk.set_limit(clock.now() - 1.0)
        settled = GrantView().refresh(lk)
    assert settled.kind is not ResultKind.OK and not console.connections, settled


# ---- re-check 2 S6 gaps ------------------------------------------------------------------------------------------------------------
def test_a_grant_answered_ok_whose_list_cannot_be_read_back_is_unknown_read_back_missing(make):
    """GRANT_ADD is answered OK and then the console never answers GRANT_LIST again: the grant is not proven, so UNKNOWN (latches)."""
    def scenario(conn):
        def listing(c, f):
            raise ConnectionError

        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_GRANT_ADD: lambda c, f: c.ok(), frames.T_GRANT_LIST: listing})

    console = make(scenario)
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        settled = grant_change(lk, add=True, folder="/stuff", budget_s=5.0)
    assert (settled.kind, settled.code) == (ResultKind.UNKNOWN, "read_back_missing") and settled.latches, settled


def test_the_cli_writes_the_pending_latch_when_a_revoke_is_unknown(isolated_env, monkeypatch, capsys):
    from threeds_mcp import cli
    from threeds_mcp.server import latchfiles

    monkeypatch.setattr("threeds_mcp.files.grants.cli_grants", lambda *a, **k: (3, "UNKNOWN: the revoke could not be proven."))
    assert latchfiles.read_latch() is None
    assert cli.main(["grants", "revoke", "/stuff"]) == 3
    assert latchfiles.read_latch() is not None and "grants revoke" in latchfiles.read_latch()  # type: ignore[operator]
    assert "UNKNOWN" in capsys.readouterr().err


@pytest.mark.parametrize("kind", ["pending", "guard", "unreadable"])
def test_grants_revoke_at_a_set_latch_sends_nothing_and_leaves_the_latch_as_it_was(isolated_env, monkeypatch, capsys, kind):
    """SITFIX M3: the revoke is refused before cli_grants is called; `grants list` still answers at the same latch."""
    from tests.rosalina.test_consolehold import lock_is_free, plant
    from threeds_mcp import cli
    from threeds_mcp.config import state_dir

    calls: list[str] = []
    monkeypatch.setattr("threeds_mcp.files.grants.cli_grants", lambda cmd, *a, **k: calls.append(cmd) or (0, "listed"))
    path = plant(state_dir(), kind)
    before = path.read_bytes()
    assert cli.main(["grants", "revoke", "/stuff"]) == 2
    err = capsys.readouterr().err
    assert "locked after an unclear answer" in err and "Nothing was sent." in err and calls == []
    assert path.read_bytes() == before and lock_is_free(state_dir())
    assert cli.main(["grants", "list"]) == 0 and calls == ["list"]  # the way to the truth stays open
    assert path.read_bytes() == before


def test_grants_revoke_while_another_session_holds_the_console_sends_nothing(isolated_env, monkeypatch, capsys):
    from threeds_mcp import cli
    from threeds_mcp.config import state_dir
    from threeds_mcp.server.machinelock import MachineLock

    calls: list[str] = []
    monkeypatch.setattr("threeds_mcp.files.grants.cli_grants", lambda cmd, *a, **k: calls.append(cmd) or (0, "x"))
    other = MachineLock(state_dir())
    assert other.acquire() is None
    try:
        assert cli.main(["grants", "revoke", "/stuff"]) == 2
        assert "another session holds the console" in capsys.readouterr().err and calls == [] and other.held
    finally:
        other.release()


def test_grants_revoke_frees_the_lock_after_an_ok_and_after_an_unknown_one(isolated_env, monkeypatch):
    from tests.rosalina.test_consolehold import lock_is_free
    from threeds_mcp import cli
    from threeds_mcp.config import state_dir

    monkeypatch.setattr("threeds_mcp.files.grants.cli_grants", lambda *a, **k: (0, "revoked"))
    assert cli.main(["grants", "revoke", "/stuff"]) == 0 and lock_is_free(state_dir())
    monkeypatch.setattr("threeds_mcp.files.grants.cli_grants", lambda *a, **k: (3, "UNKNOWN"))
    assert cli.main(["grants", "revoke", "/stuff"]) == 3 and lock_is_free(state_dir())


async def test_a_refused_decision_empties_the_view_so_a_stock_call_after_a_link_call_sees_no_grants():
    from threeds_mcp.server.results import Reason, refused
    from threeds_mcp.server.routing import RouteDecision

    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    view = GrantView()
    runner = LinkRunner(table, view, link_target=lambda: None)
    session = SimpleNamespace(time_left_s=lambda: 30.0, mark_effect_pending=lambda text: None, clear_effect_pending=lambda: None)
    view.set(["/stuff"])  # an earlier link call read the list
    assert view.folders == ["/stuff"]
    refusal = refused(Reason.LINK_NOT_PAIRED, "stock road")
    await runner.run(session, "n3ds_exists", "exists", lambda lk, b: link.Settled(ResultKind.OK, "ok", "console_reply"),  # type: ignore[arg-type]
                     decision=RouteDecision("stock", "auto", refusal=refusal))
    assert view.folders == [] and not view.known
    assert not Policy(lambda: [], lambda: [], lambda: []).can_write("sdmc:/stuff/a.bin")  # the stock policy never learns of a grant


def test_a_download_that_gets_err_io_in_the_middle_is_failed_io(make):
    import struct

    entry = frames.encode_path("/3ds-mcp/big.bin") + struct.pack("<QBQ", 100, 0, 0)

    def read(c, f):
        c.ok(struct.pack("<I", 100))
        c.send(frames.T_DATA, b"x" * 40)
        c.err(frames.ErrorCode.IO)

    console = make(lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)),
                                           frames.T_FS_STAT: lambda c, f: c.ok(entry), frames.T_FS_READ: read}))
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        done = FsOps(lk).get("/3ds-mcp/big.bin", 1000, 30.0)
    assert (done.kind, done.code) == (ResultKind.FAILED, "io"), done
    assert done.kind is not ResultKind.UNKNOWN


# ---- M6 re-check 3 N1 and N2: the runner itself wires the deadline, counted from the call's own start -----------------------
def runner_for(console, factory=None):
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    target = link.LinkTarget("127.0.0.1", KEY, console.port)
    return LinkRunner(table, GrantView(), link_target=lambda: target,
                      link_factory=factory or (lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0)))


async def test_the_runner_ends_a_slow_put_with_its_budget_and_clears_the_mark(make, isolated_env):
    """N1: the runner (not a hand-set limit) keeps a put with 9 s replies inside budget + one poll, and the mark is cleared
    because the thread returned normally. Without ``lk.set_limit`` in ``work`` the worker overruns and the test fails."""
    console = slow_console(make, 9.0)
    clock = WaitClock(SCALE)
    events: list[str] = []
    session = SimpleNamespace(time_left_s=lambda: 16.0, mark_effect_pending=lambda text: events.append("mark"),
                              clear_effect_pending=lambda: events.append("clear"))
    seen: list[link.Settled] = []

    def call(lk, budget_s):
        done = FsOps(lk).write("/3ds-mcp/up.bin", DATA, budget_s)
        seen.append(done)
        return done

    runner = runner_for(console, lambda t: link.Link(t, clock=clock, io_timeout=10.0))
    started = clock.now()
    await runner.run(session, "n3ds_put", "put", call, effect="x", margin_s=6.0)  # type: ignore[arg-type]
    elapsed = clock.now() - started
    assert seen and seen[0].kind not in (ResultKind.OK, ResultKind.REFUSED), seen
    assert elapsed <= 10.0 + link.POLL_S + 1.5, elapsed
    assert events == ["mark", "clear"]


async def test_the_limit_and_the_call_budget_end_together_after_a_slow_thread_start(make, isolated_env, monkeypatch):
    """N2: a slow start (here a factory that takes 0.4 s) is taken off the limit as well as off the call's budget."""
    console = slow_console(make, 0.0)
    clock = WaitClock()
    monkeypatch.setattr(linkrun, "time", SimpleNamespace(monotonic=line_now))
    box: dict[str, float] = {}

    def factory(target):
        advance(0.4)
        return link.Link(target, clock=clock, io_timeout=10.0)

    session = SimpleNamespace(time_left_s=lambda: 10.0, mark_effect_pending=lambda text: None, clear_effect_pending=lambda: None)

    def call(lk, budget_s):
        box["limit_left"] = lk._limit - clock.now()
        box["budget"] = budget_s
        return link.Settled(ResultKind.OK, "ok", "console_reply")

    await runner_for(console, factory).run(session, "n3ds_put", "put", call, margin_s=0.0)  # type: ignore[arg-type]
    assert box["limit_left"] == pytest.approx(10.0 - 0.4), box  # without the fix the limit sits a whole 10 s past the call's start
    assert box["budget"] == pytest.approx(box["limit_left"]), box


# ---- item 320, 2026-12-29 13:20: a 512 MB file's hash ended "deadline passed" ------------------------------------------------
async def test_a_long_hash_ends_well_only_with_the_time_the_caller_asked_for(make, isolated_env):
    """The console reads for 60 s and reports progress. The usual 30 s end FAILED and name the option; 300 s end OK."""

    def long_hash(c, f):
        for _ in range(12):
            c.hold(5.0)
            c.progress()
        c.ok(bytes(32) + bytes(8))

    console = make(lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)), frames.T_FS_HASH: long_hash}))
    specs = build_link_file_tools(LinkFiles(runner_for(console)), SimpleNamespace(run=SimpleNamespace(current=lambda: None)))
    spec = next(s for s in specs if s.name == "n3ds_hash")

    async def ask(**more):
        args = {"path": "/3ds-mcp/big.bin", "route": "link", **more}
        return await spec.fn(SimpleNamespace(time_left_s=lambda: spec.budget_for(args).deadline_s), **args)

    short, long = await ask(), await ask(timeout_s=300)
    assert short.cls.value == "FAILED" and "larger `timeout_s`" in short.text, short
    assert long.cls.value == "OK", long
    with pytest.raises(ValueError, match="30 to 900"):
        spec.budget_for({"timeout_s": 901})
