"""M6b fix round 1: the grant view, the proven OK of a lost upload, the Mac's first wall and read scope on the link, the budget
on every blocking step, and the ERR-once rule of an upload. Scripted console (frames counted) or the fake clock; throwaway
keys, loopback only, temp config folder (``isolated_env``)."""

import hashlib
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.screens import make_screen_rig
from tests.link.scripted import status_payload
from tests.link.test_routing import KEY, SCALE, anyio_backend, det, make  # noqa: F401 - fixtures
from threeds_mcp.files.grants import GrantLog, build_grant_tools
from threeds_mcp.files.tools import LinkFiles, build_file_tools, build_link_file_tools
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.fsops import FsOps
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

    def __init__(self, console, directory, tmp: Path, *, target_ok: bool = True):
        self.view = GrantView()
        self.table = RouteTable(lambda: det(), lambda: 0.0)
        self.table.refresh()
        target = link.LinkTarget("127.0.0.1", KEY, console.port) if target_ok else None
        self.runner = LinkRunner(self.table, self.view, link_target=lambda: target,
                                 link_factory=lambda t: link.Link(t, clock=link.Clock(SCALE), io_timeout=10.0))
        self.link_files = LinkFiles(self.runner)
        stub = SimpleNamespace(run=SimpleNamespace(current=lambda: None, record=lambda event: None))
        files = SimpleNamespace(cap_bytes=1000)
        specs = [*build_file_tools(stub, files, put_sources=lambda: [str(tmp)], link_files=self.link_files),  # type: ignore[arg-type]
                 *build_link_file_tools(self.link_files, stub), *build_grant_tools(self.runner, self.view, GrantLog())]
        self.rig = make_screen_rig(directory, extra_specs=specs)
        self.source_file = tmp / "up.bin"
        self.source_file.write_bytes(b"abc" * 100)

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)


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
    assert text.startswith("REFUSED") and "not_granted" in text, text
    assert t.view.folders == [] and not t.view.known and not seen


async def test_the_view_is_emptied_when_the_route_is_lost(tools_for):
    t, _ = tools_for(["/stuff"])
    assert (await t.text("n3ds_grants")).startswith("OK") and t.view.folders == ["/stuff"]
    t.table.mark_lost("test")
    assert t.view.folders == [] and not t.view.known


def test_the_stock_policy_gets_no_grants():
    from threeds_mcp.files.policy import Policy

    assert not Policy(lambda: [], lambda: [], lambda: []).can_write("sdmc:/stuff/a.bin")  # wiring builds it with no grants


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
    assert seen == [frames.T_FS_WRITE_BEGIN]  # the grant opened the wall: the console was asked (and said no, in this script)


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
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=link.Clock(SCALE), io_timeout=10.0) as lk:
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
    runner = LinkRunner(table, GrantView(), link_target=lambda: target, link_factory=lambda t: link.Link(t, clock=link.Clock(SCALE), io_timeout=10.0))
    events: list[str] = []
    session = SimpleNamespace(time_left_s=lambda: 30.0, mark_effect_pending=lambda text: events.append("mark"),
                              clear_effect_pending=lambda: events.append("clear"))

    def call(lk, budget_s):
        events.append("work")
        return link.Settled(ResultKind.OK, "ok", "console_reply")

    await runner.run(session, "n3ds_put", "put", call, effect="x")  # type: ignore[arg-type]
    assert events == ["mark", "work", "clear"]
