"""M6b "File tools and grants on the Mac": the link route of the file tools, the grant tools and the CLI, against the real
console core (``fakeconsole``, clang-built) and the scripted console for lost replies. Throwaway keys, loopback only, a temp
config folder (``isolated_env``): nothing here opens the user's config folder."""

import hashlib
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.link.waitclock import WaitClock
from tests.fakes.screens import make_screen_rig
from tests.link.scripted import status_payload
from tests.link._shared import KEY as FAKE_KEY
from tests.link.test_routing import KEY, SCALE, anyio_backend, det, make  # noqa: F401 - fixtures
from threeds_mcp.files.grants import GrantLog, build_grant_tools, cli_grants, grant_change, grant_many
from threeds_mcp.files.policy import Policy, wall_allows
from threeds_mcp.files.tools import LinkFiles, build_link_file_tools
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.client import ResultKind
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.manifests.schema import ManifestError, parse_manifest
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
WORDS = "yes, let it write to the stuff folder"


def open_link(fake, scale: float = SCALE) -> link.Link:
    return link.Link(link.LinkTarget("127.0.0.1", FAKE_KEY, fake.port), clock=WaitClock(scale), io_timeout=10.0)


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


class Rig:
    """The grant and link file tools through the real gate, over a fakeconsole."""

    def __init__(self, fake, directory, *options: str):
        self.fake = fake(*options)
        self.view = GrantView()
        table = RouteTable(lambda: det(), lambda: 0.0)
        table.refresh()
        self.links: list[link.Link] = []
        target = link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port)

        def factory(t):
            lk = link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0)
            self.links.append(lk)
            return lk

        self.runner = LinkRunner(table, self.view, link_target=lambda: target, link_factory=factory)
        self.log = GrantLog()
        stub = SimpleNamespace(run=SimpleNamespace(current=lambda: None))
        specs = [*build_grant_tools(self.runner, self.view, self.log), *build_link_file_tools(LinkFiles(self.runner), stub)]
        self.rig = make_screen_rig(directory, extra_specs=specs)

    async def text(self, tool, **kw):
        return await self.rig.text(tool, **kw)

    def log_lines(self) -> list[dict]:
        return [json.loads(x) for x in self.log.path.read_text().splitlines()] if self.log.path.exists() else []


@pytest.fixture
def rig_for(fake, isolated_env):
    return lambda *options: Rig(fake, isolated_env, *options)


# ---- the grant tools: one test per row of PLAN 6.3a's result table ---------------------------------------------------
async def test_grant_ok_reads_back_and_writes_one_log_line(rig_for):
    rig = rig_for()
    text = await rig.text("n3ds_grant_folder", folders=["sdmc:/stuff/"], user_words=WORDS)
    assert text.startswith("OK"), text
    assert rig.view.folders == ["/stuff"]
    lines = rig.log_lines()
    assert len(lines) == 1 and lines[0]["user_words"] == WORDS and lines[0]["folder"] == "/stuff" and lines[0]["action"] == "add"
    assert oct(os.stat(rig.log.path).st_mode & 0o777) == "0o600"
    assert (await rig.text("n3ds_grants")).startswith("OK")
    assert (await rig.text("n3ds_grant_folder", folders=["/stuff"], user_words=WORDS)).startswith("OK")  # again: OK, no change
    assert rig.view.folders == ["/stuff"]


@pytest.mark.parametrize("folder", ["/", "/luma", "/luma/mcp", "/Nintendo 3DS/x", "/gm9", "/boot9strap", "/3ds-mcp/link", "/boot.firm", "/a/../b"])
async def test_grant_of_a_never_grantable_folder_is_refused_and_nothing_is_sent(rig_for, folder):
    rig = rig_for()
    text = await rig.text("n3ds_grant_folder", folders=[folder], user_words=WORDS)
    assert text.startswith("REFUSED"), text
    assert not rig.links and not rig.log_lines()  # no connection was even opened


@pytest.mark.parametrize("words", ["", "   "])
async def test_grant_without_the_users_words_is_refused(rig_for, words):
    rig = rig_for()
    assert (await rig.text("n3ds_grant_folder", folders=["/stuff"], user_words=words)).startswith("REFUSED")
    assert (await rig.text("n3ds_grant_revoke", folder="/stuff", user_words=words)).startswith("REFUSED")
    assert not rig.links


async def test_grant_with_allow_write_off_is_not_ok_and_changes_nothing(rig_for):
    rig = rig_for("--no-write")
    text = await rig.text("n3ds_grant_folder", folders=["/stuff"], user_words=WORDS)
    assert text.startswith("REFUSED") and "perm_off" in text.lower(), text
    assert (await rig.text("n3ds_grants")).startswith("OK") and rig.view.folders == []


async def test_grant_stops_at_the_first_folder_that_is_not_ok_and_lists_each(rig_for):
    rig = rig_for()
    folders = [f"/g{i}" for i in range(16)]
    assert (await rig.text("n3ds_grant_folder", folders=folders[:8], user_words=WORDS)).startswith("OK")
    assert (await rig.text("n3ds_grant_folder", folders=folders[8:], user_words=WORDS)).startswith("OK")
    text = await rig.text("n3ds_grant_folder", folders=["/one-too-many", "/another"], user_words=WORDS)
    assert text.startswith("FAILED") and "too_big" in text.lower(), text  # the 17th: the console says TOO_BIG
    assert "/another" not in text and "/one-too-many" in text  # stopped at the first
    assert len(rig.view.folders) == 16
    assert rig.log_lines()[-1]["result"].startswith("FAILED")


async def test_revoke_by_tool_one_and_all(rig_for):
    rig = rig_for()
    await rig.text("n3ds_grant_folder", folders=["/a", "/b"], user_words=WORDS)
    assert (await rig.text("n3ds_grant_revoke", folder="/a", user_words="take /a back")).startswith("OK")
    assert rig.view.folders == ["/b"]
    assert (await rig.text("n3ds_grant_revoke", all=True, user_words="all of them")).startswith("OK")
    assert rig.view.folders == []
    assert (await rig.text("n3ds_grant_revoke", user_words="x")).startswith("REFUSED")  # neither folder nor all
    assert [x["action"] for x in rig.log_lines()].count("revoke") == 2


async def test_a_grant_whose_log_cannot_be_written_is_never_ok(rig_for, isolated_env):
    rig = rig_for()
    bad = GrantLog(lambda: Path("/proc/none/never"))  # a folder that cannot be made
    with pytest.raises(OSError):
        bad.append("add", "/x", "w", "OK")
    broken = make_screen_rig(isolated_env, extra_specs=build_grant_tools(rig.runner, rig.view, bad))
    text = await broken.text("n3ds_grant_folder", folders=["/stuff"], user_words=WORDS)
    assert "UNKNOWN link_unsettled" in text and "log line" in text, text  # done on the console, never OK without the record
    assert "LATCH SET" in text, text


# ---- the wall and the roots ------------------------------------------------------------------------------------------
async def test_a_change_outside_the_roots_is_refused_not_granted_with_nothing_sent_then_granted_works(rig_for):
    rig = rig_for()
    text = await rig.text("n3ds_mkdir", path="sdmc:/stuff/new")
    assert text.startswith("REFUSED") and "not_granted" in text and "n3ds_grant_folder" in text and "/stuff" in text, text
    other = await rig.text("n3ds_rename", source="/stuff/a.txt", target="/stuff/b.txt")
    assert other.startswith("REFUSED") and "not_granted" in other
    # nothing was sent: the folder does not exist on the card
    with open_link(rig.fake) as lk:
        assert FsOps(lk).stat("/stuff/new").code == "not_found"
    assert (await rig.text("n3ds_grant_folder", folders=["/stuff"], user_words=WORDS)).startswith("OK")
    assert (await rig.text("n3ds_mkdir", path="sdmc:/stuff")).startswith("OK")  # the granted folder itself may be made
    assert (await rig.text("n3ds_mkdir", path="sdmc:/stuff/new")).startswith("OK")
    again = await rig.text("n3ds_mkdir", path="sdmc:/stuff/new")
    assert again.startswith("FAILED") and "exists" in again  # the console's EXISTS: a known state, nothing changed
    assert (await rig.text("n3ds_mkdir", path="/luma/x")).startswith("REFUSED")  # never, grant or not


async def test_mkdir_rename_hash_on_the_own_folder(rig_for):
    rig = rig_for()
    assert (await rig.text("n3ds_mkdir", path="/3ds-mcp/t6")).startswith("OK")
    with open_link(rig.fake) as lk:
        assert FsOps(lk).write("/3ds-mcp/t6/a.bin", b"abc" * 1000).kind is ResultKind.OK
    text = await rig.text("n3ds_hash", path="/3ds-mcp/t6/a.bin")
    assert text.startswith("OK") and hashlib.sha256(b"abc" * 1000).hexdigest() in text, text
    assert (await rig.text("n3ds_rename", source="/3ds-mcp/t6/a.bin", target="/3ds-mcp/t6/b.bin")).startswith("OK")
    assert (await rig.text("n3ds_hash", path="/3ds-mcp/t6/a.bin")).startswith("FAILED")  # gone
    assert (await rig.text("n3ds_rename", source="/3ds-mcp/t6/b.bin", target="/luma/b.bin")).startswith("REFUSED")


async def test_crash_list_and_get(rig_for):
    rig = rig_for()
    text = await rig.text("n3ds_crash_list")
    assert text.startswith("OK") and "0 crash dumps" in text, text  # no dump folder yet
    assert (await rig.text("n3ds_crash_get", name="../key.bin")).startswith("REFUSED")
    assert (await rig.text("n3ds_crash_get", name="missing.dmp", dir="arm9")).startswith("FAILED")


# ---- FsOps against the real core: upload, resume, download ------------------------------------------------------------
def blob(n: int) -> bytes:
    return hashlib.sha256(b"seed").digest() * (n // 32)


def test_upload_is_hash_equal_and_download_matches(lk_for):
    _, lk = lk_for()
    data = blob(300_000)
    done = FsOps(lk).write("/3ds-mcp/up.bin", data)
    assert done.kind is ResultKind.OK and done.value["sha256"] == hashlib.sha256(data).hexdigest() and done.value["resumes"] == 0
    assert FsOps(lk).hash("/3ds-mcp/up.bin").value == (hashlib.sha256(data).hexdigest(), len(data))
    got = FsOps(lk).get("/3ds-mcp/up.bin", 1 << 20)
    assert got.kind is ResultKind.OK and got.value == data


def test_a_dropped_upload_resumes_to_a_hash_equal_file(lk_for):
    _, lk = lk_for("--fs-drop-at", "100000", "--fs-arena", "65536")
    data = blob(400_000)
    done = FsOps(lk).write("/3ds-mcp/big.bin", data)
    assert done.kind is ResultKind.OK, done
    assert done.value["resumes"] >= 1
    assert FsOps(lk).hash("/3ds-mcp/big.bin").value[0] == hashlib.sha256(data).hexdigest()
    assert FsOps(lk).get("/3ds-mcp/big.bin", 1 << 20).value == data


def test_a_write_outside_the_roots_is_not_sent_by_the_wall_and_a_card_error_is_failed(lk_for):
    assert not wall_allows("write", "/other/x.bin", ())
    _, lk = lk_for("--fs-fail-write-at", "1000")
    done = FsOps(lk).write("/3ds-mcp/fail.bin", blob(200_000))
    assert done.kind is ResultKind.FAILED and done.code == "io", done  # the ERR-once rule: the one ERR is the whole answer
    assert FsOps(lk).stat("/3ds-mcp/fail.bin").code == "not_found"  # the target was never made


def test_a_failed_download_leaves_the_link_answering_file_commands(lk_for):
    _, lk = lk_for()
    assert FsOps(lk).write("/3ds-mcp/s.bin", b"x" * 100).kind is ResultKind.OK
    bad = FsOps(lk).read_range("/3ds-mcp/missing.bin", 0, 10)
    assert bad.kind is ResultKind.FAILED and bad.code == "not_found", bad
    again = FsOps(lk).stat("/3ds-mcp/s.bin")
    assert again.kind is ResultKind.OK and again.value.size == 100  # not BUSY
    assert FsOps(lk).get("/3ds-mcp/nope.bin", 1000).code == "not_found"
    assert FsOps(lk).stat("/3ds-mcp/s.bin").kind is ResultKind.OK


def test_ls_pages_and_delete_and_free(lk_for):
    _, lk = lk_for()
    ops = FsOps(lk)
    assert ops.mkdir("/3ds-mcp/d").kind is ResultKind.OK
    for i in range(3):
        assert ops.write(f"/3ds-mcp/d/f{i}", b"1" * (i + 1)).kind is ResultKind.OK
    listed = ops.list("/3ds-mcp/d")
    assert sorted(e.name for e in listed.value) == ["f0", "f1", "f2"]
    assert ops.delete("/3ds-mcp/d/f1").kind is ResultKind.OK
    assert ops.delete("/3ds-mcp/d/f1").kind is ResultKind.FAILED  # already gone: the console says not found
    assert ops.free().kind is ResultKind.OK


# ---- the CLI ----------------------------------------------------------------------------------------------------------
def test_cli_list_and_revoke(lk_for, isolated_env):
    f, lk = lk_for()
    assert grant_many(lk, ["/a", "/b"], 30.0)[0].kind is ResultKind.OK
    target = link.LinkTarget("127.0.0.1", FAKE_KEY, f.port)
    make_link = lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0)  # noqa: E731
    log = GrantLog()
    code, text = cli_grants("list", None, target=target, factory=make_link, log=log)
    assert code == 0 and "/a" in text and "/b" in text
    assert cli_grants("revoke", "/a", target=target, factory=make_link, log=log)[0] == 0
    assert cli_grants("list", None, target=target, factory=make_link, log=log)[1] == "/b"
    assert cli_grants("revoke", None, all_folders=True, target=target, factory=make_link, log=log)[0] == 0
    assert "no folders" in cli_grants("list", None, target=target, factory=make_link, log=log)[1]
    assert [x["action"] for x in (json.loads(l) for l in log.path.read_text().splitlines())] == ["revoke", "revoke"]


# ---- lost replies (PLAN 6.3a table, PLAN 9.3): GRANT_LIST settles, else UNKNOWN ---------------------------------------
def lost_reply(folders_after: list[str] | None, states: tuple[int, ...] = (int(frames.OpState.DONE_OK),), *, hidden_until_done: bool = False, boot_later: int | None = None):
    """Connection 0 drops at GRANT_ADD with no reply. Later ones answer OP_QUERY with ``states`` in turn (the last repeats) and
    GRANT_LIST with ``folders_after`` (None: never again). ``hidden_until_done``: the list shows ``folders_after`` only after an
    OP_QUERY answered done ok (the console swaps its list after the SD rewrite)."""
    asked: list[int] = []

    def scenario(conn):
        if conn.index > 0 and folders_after is None:
            raise ConnectionError

        def add(c, f):
            raise ConnectionError

        def listing(c, f):
            done = bool(asked) and states[min(len(asked) - 1, len(states) - 1)] == int(frames.OpState.DONE_OK)
            shown = [] if hidden_until_done and not done else folders_after or []
            c.ok(bytes([len(shown)]) + b"".join(frames.encode_path(x) for x in shown))

        def query(c, f):
            asked.append(1)
            c.ok(bytes([states[min(len(asked) - 1, len(states) - 1)]]))

        boot = 5 if conn.index == 0 or boot_later is None else boot_later  # ``boot_later``: the boot count the reconnect reports
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=boot)), frames.T_GRANT_ADD: add, frames.T_GRANT_LIST: listing,
                    frames.T_OP_QUERY: query})

    scenario.asked = asked  # type: ignore[attr-defined]
    return scenario


NOT_SEEN, STARTED, DONE_OK, PENDING = (int(frames.OpState.NOT_SEEN), int(frames.OpState.STARTED), int(frames.OpState.DONE_OK),
                                       int(frames.OpState.PENDING))


@pytest.mark.parametrize(("after", "states", "kind", "code"), [
    (["/stuff"], (DONE_OK,), ResultKind.OK, "ok"),
    (["/stuff"], (PENDING, PENDING, DONE_OK), ResultKind.OK, "ok"),  # pending: asked again, never the list first
    (["/stuff"], (STARTED,), ResultKind.UNKNOWN, "started_timeout"),  # started: the worker is on the SD rewrite, asked again, never the list
    ([], (STARTED,), ResultKind.UNKNOWN, "started_timeout"),  # M6b re-check 2 S2: never FAILED not_in_place for a grant that may land
    ([], (NOT_SEEN,), ResultKind.FAILED, "not_received"),
    ([], (DONE_OK,), ResultKind.UNKNOWN, "read_back_mismatch"),  # done on the console but the list disagrees: never weaker
    (None, (DONE_OK,), ResultKind.UNKNOWN, "no_reconnect"),
])
def test_a_lost_grant_reply_is_asked_with_op_query_then_settled_by_the_list(make, after, states, kind, code):
    console = make(lost_reply(after, states, hidden_until_done=True))
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        settled = grant_change(lk, add=True, folder="/stuff", budget_s=120.0)
    assert (settled.kind, settled.code) == (kind, code), settled
    assert settled.latches == (kind is ResultKind.UNKNOWN)


def test_a_started_grant_that_finishes_while_asked_again_is_ok(make):
    """STARTED twice (the worker is on the SD rewrite, the list still shows nothing), then done ok and the list shows the folder."""
    scenario = lost_reply(["/stuff"], (STARTED, STARTED, DONE_OK), hidden_until_done=True)
    console = make(scenario)
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        settled = grant_change(lk, add=True, folder="/stuff", budget_s=60.0)
    assert (settled.kind, settled.code) == (ResultKind.OK, "ok"), settled
    assert len(scenario.asked) >= 3


def test_a_started_grant_with_a_short_budget_is_unknown_never_failed(make):
    console = make(lost_reply([], (STARTED,), hidden_until_done=True))
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        settled = grant_change(lk, add=True, folder="/stuff", budget_s=20.0)
    assert settled.kind is ResultKind.UNKNOWN and settled.latches, settled


def test_a_started_grant_after_a_reboot_is_unknown_started_new_boot_never_failed(make):
    """M6 re-check 3 N4: the console reloads grants.txt at boot, so a grant that was STARTED may have landed: UNKNOWN, which latches.
    FAILED `cancelled` here would report no change for a change that may have happened (`new_boot_failed` must stay False)."""
    console = make(lost_reply(["/stuff"], (STARTED,), hidden_until_done=True, boot_later=6))
    with link.Link(link.LinkTarget("127.0.0.1", KEY, console.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
        settled = grant_change(lk, add=True, folder="/stuff", budget_s=120.0)
    assert (settled.kind, settled.code) == (ResultKind.UNKNOWN, "started_new_boot") and settled.latches, settled


async def test_an_unknown_grant_latches_through_the_gate(make, isolated_env):
    console = make(lost_reply(None))
    table = RouteTable(lambda: det(), lambda: 0.0)
    table.refresh()
    view = GrantView()
    target = link.LinkTarget("127.0.0.1", KEY, console.port)
    runner = LinkRunner(table, view, link_target=lambda: target,
                        link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0))
    rig = make_screen_rig(isolated_env, extra_specs=build_grant_tools(runner, view, GrantLog()))
    text = await rig.text("n3ds_grant_folder", folders=["/stuff"], user_words=WORDS)
    assert "UNKNOWN link_unsettled" in text and "LATCH SET" in text, text
    again = await rig.text("n3ds_grants")
    assert "REFUSED latch_set" in again, again


# ---- the allowed roots in policy.py and schema.py -----------------------------------------------------------------------
def test_manifest_writable_may_lie_below_a_granted_folder():
    text = 'title = "T"\ntitle_id = "000400000F3DE7AA"\nprocess_name = "T"\nwritable = ["sdmc:/stuff/t/out"]\n'
    with pytest.raises(ManifestError):
        parse_manifest("t", text)
    assert parse_manifest("t", text, granted=["/stuff"]).writable == ("sdmc:/stuff/t/out",)
    with pytest.raises(ManifestError):
        parse_manifest("t", text, granted=["/other"])
