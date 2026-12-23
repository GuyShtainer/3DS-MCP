"""K10 (mcp-310): the kit app's request, result and journal files over the link (``LinkKitFiles``), against the real console core
(``fakeconsole``); the failure answers are driven through a ``FsOps`` stand-in that returns the settled result a case needs."""

from __future__ import annotations

import pytest

from tests.link.waitclock import WaitClock
from tests.link._shared import KEY as FAKE_KEY
from tests.link.test_routing import SCALE, anyio_backend, det  # noqa: F401 - fixtures
from threeds_mcp.kit import transport_link as tl
from threeds_mcp.kit.transport_link import LinkKitFiles
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.link.frames import FsEntry
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.results import Reason, Refused, Unknown
from threeds_mcp.server.routing import RouteTable

pytestmark = pytest.mark.anyio
RES = "/luma/kit/res-7.txt"
REPLAYED = "/luma/kit/res-7-replayed.txt"
JOURNAL = "/luma/kit/journal.txt"
OK = link.ResultKind.OK
REAL_CAPS = {n: getattr(tl, n) for n in ("PUT_CAP_S", "STAT_CAP_S", "WRITE_CAP_S", "RENAME_CAP_S", "READ_CAP_S")}
FAST = 40.0  # the rig's clock runs 200x fast, so a real cap of 15 clock-seconds is 75 ms of real time: the caps are scaled up for the rig


@pytest.fixture(autouse=True)
def _scaled_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    for name, value in REAL_CAPS.items():
        monkeypatch.setattr(tl, name, value * FAST)


def settled(kind: link.ResultKind, code: str, **kw) -> link.Settled:  # noqa: ANN003
    return link.Settled(kind, code, "console_reply", message=kw.pop("message", code), **kw)


class Rig:
    def __init__(self, fake, *, detection: bool = True, target: bool = True, down: bool = False) -> None:
        self.fake = fake()
        self.decides: list[tuple[str, bool]] = []
        self.opened = 0
        table = RouteTable((lambda: det("stock", "unreachable") if down else det()) if detection else None, lambda: 0.0)
        if detection:
            table.refresh()
        tgt = link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port)
        self.links: list[link.Link] = []

        def factory(t):  # noqa: ANN001, ANN202
            lk = link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0)
            self.links.append(lk)
            self.opened += 1
            return lk

        self.runner = LinkRunner(table, GrantView(), link_target=(lambda: tgt) if target else (lambda: None), link_factory=factory)
        real = self.runner.decide

        async def spy(tool, *, bit=None, link_only=False):  # noqa: ANN001, ANN202
            self.decides.append((tool, link_only))
            return await real(tool, link_only=link_only) if bit is None else await real(tool, bit=bit, link_only=link_only)

        self.runner.decide = spy  # type: ignore[method-assign]
        self.files = LinkKitFiles(self.runner)
        self.mkdirs("/3ds-mcp/kit")  # the app's inbox (nothing in the Mac code makes it; see the report)

    def mkdirs(self, folder: str) -> None:
        with link.Link(link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
            ops = FsOps(lk)
            parts = folder.split("/")[1:]
            for i in range(1, len(parts) + 1):
                one = "/" + "/".join(parts[:i])
                if ops.stat(one).code == "not_found":
                    assert ops.mkdir(one).kind is OK

    def seed(self, path: str, data: bytes) -> None:
        """Put a file on the console's card as the kit app would (the tests' own link; folders made on the way)."""
        self.mkdirs(path.rsplit("/", 1)[0])
        with link.Link(link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
            assert FsOps(lk).write(path, data).kind is OK

    def peek(self, path: str) -> link.Settled:
        with link.Link(link.LinkTarget("127.0.0.1", FAKE_KEY, self.fake.port), clock=WaitClock(SCALE), io_timeout=10.0) as lk:
            return FsOps(lk).get(path, 1 << 20)

    def close(self) -> None:
        for lk in self.links:
            lk.close()


@pytest.fixture
def rig(fake):
    made: list[Rig] = []

    def make(**kw):  # noqa: ANN003, ANN202
        made.append(Rig(fake, **kw))
        return made[-1]

    yield make
    for r in made:
        r.close()


class Script:
    """A ``FsOps`` stand-in: the real one for every call but the ones overridden by name; records the budget of each call."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **over) -> None:  # noqa: ANN003
        self.calls: list[tuple[str, float | None]] = []
        script = self

        class Fake(FsOps):
            pass

        for name in ("stat", "write", "rename", "get", "read_range", "delete"):
            def make(name=name):  # noqa: ANN001, ANN202
                def call(self_, *args, **kw):  # noqa: ANN001, ANN002, ANN003
                    budget = args[-1] if name in ("stat", "write", "rename") and isinstance(args[-1], float) else kw.get("budget_s")
                    if name == "get":
                        budget = args[2] if len(args) > 2 else kw.get("budget_s")
                    script.calls.append((name, budget))
                    if name in over:
                        value = over[name]
                        return value(*args) if callable(value) else value
                    return getattr(FsOps, name)(self_, *args, **kw)
                return call
            setattr(Fake, name, make())
        monkeypatch.setattr(tl, "FsOps", Fake)

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


# ---- the happy path ---------------------------------------------------------------------------------------------------
async def test_a_request_is_written_to_its_exact_name_and_read_back(rig):
    r = rig()
    await r.files.put_request(5, b"KIT1\nop=status\n")
    assert r.peek("/3ds-mcp/kit/req-5.txt").value == b"KIT1\nop=status\n"
    assert r.peek("/3ds-mcp/kit/req-5.txt.tmp").code == "not_found"  # renamed away, none left


class Card:
    """The kit's own folder (``/luma/kit``), which the console's wall keeps out of every ordinary write, as a stand-in for the reads."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def install(self, monkeypatch: pytest.MonkeyPatch) -> Script:
        def stat(path, *_a):  # noqa: ANN001, ANN002, ANN202
            if path not in self.files:
                return settled(link.ResultKind.FAILED, "not_found")
            return link.Settled(OK, "ok", "console_reply", value=FsEntry(path.rsplit("/", 1)[1], len(self.files[path]), False, 0))

        def get(path, cap, *_a):  # noqa: ANN001, ANN002, ANN202
            if path not in self.files:
                return settled(link.ResultKind.FAILED, "not_found")
            return link.Settled(OK, "ok", "console_reply", value=self.files[path][:cap])

        def read_range(path, offset, length):  # noqa: ANN001, ANN202
            return link.Settled(OK, "ok", "console_reply", value=self.files[path][offset:offset + length])

        return Script(monkeypatch, stat=stat, get=get, read_range=read_range)


async def test_results_and_the_journal_tail_are_read(rig, monkeypatch):
    r = rig()
    big = bytes(range(256)) * 80  # 20480 bytes
    script = Card({RES: b"result-seven", REPLAYED: b"replayed-seven", JOURNAL: big}).install(monkeypatch)
    assert await r.files.read_result("res-7.txt") == b"result-seven"
    assert await r.files.read_result("res-7-replayed.txt") == b"replayed-seven"
    assert await r.files.read_journal_tail() == big[-8192:]
    assert "write" not in script.names() and "rename" not in script.names()


async def test_a_short_journal_is_read_whole_and_a_missing_one_is_none(rig, monkeypatch):
    r = rig()
    card = Card({})
    card.install(monkeypatch)
    assert await r.files.read_journal_tail() is None
    card.files[JOURNAL] = b"begin 1\n"
    assert await r.files.read_journal_tail() == b"begin 1\n"


async def test_a_result_that_is_not_there_is_none(rig):
    assert await rig().files.read_result("res-9.txt") is None


# ---- the road ---------------------------------------------------------------------------------------------------------
async def test_the_road_is_link_only_and_a_route_refusal_is_refused_with_nothing_sent(rig):
    r = rig(down=True)  # detection says the link is down
    with pytest.raises(Refused):
        await r.files.put_request(1, b"x\n")
    with pytest.raises(Refused):
        await r.files.read_result("res-1.txt")
    with pytest.raises(Refused):
        await r.files.read_journal_tail()
    assert r.opened == 0 and r.decides and all(d == ("kit", True) for d in r.decides)


async def test_a_link_that_could_not_start_is_refused_link_unreachable_for_a_put(rig):
    r = rig(target=False)  # no key stored: nothing can be opened
    with pytest.raises(Refused) as caught:
        await r.files.put_request(1, b"x\n")
    assert caught.value.reason is Reason.LINK_UNREACHABLE


async def test_a_link_that_could_not_start_never_reads_as_no_result(rig):
    r = rig(target=False)
    with pytest.raises(Unknown) as caught:
        await r.files.read_result("res-1.txt")
    assert caught.value.reason is Reason.KIT_NO_RESULT
    with pytest.raises(OSError):
        await r.files.read_journal_tail()


async def test_a_not_started_answer_from_the_first_call_is_refused_and_marks_the_route_lost(rig, monkeypatch):
    r = rig()
    Script(monkeypatch, stat=settled(link.ResultKind.REFUSED, "unreachable"))
    with pytest.raises(Refused) as caught:
        await r.files.put_request(1, b"x\n")
    assert caught.value.reason is Reason.LINK_UNREACHABLE


# ---- put_request failures ---------------------------------------------------------------------------------------------
async def test_a_name_already_taken_is_an_oserror_and_the_file_is_untouched(rig):
    r = rig()
    r.seed("/3ds-mcp/kit/req-3.txt", b"theirs")
    with pytest.raises(OSError):
        await r.files.put_request(3, b"mine\n")
    assert r.peek("/3ds-mcp/kit/req-3.txt").value == b"theirs"


async def test_a_write_that_failed_before_the_rename_is_an_oserror_and_no_rename_is_sent(rig, monkeypatch):
    r = rig()
    script = Script(monkeypatch, write=settled(link.ResultKind.FAILED, "io_error"))
    with pytest.raises(OSError):
        await r.files.put_request(3, b"mine\n")
    assert "rename" not in script.names()


async def test_a_rename_that_finds_the_name_taken_is_an_oserror(rig, monkeypatch):
    r = rig()
    Script(monkeypatch, rename=settled(link.ResultKind.FAILED, "exists"))
    with pytest.raises(OSError):
        await r.files.put_request(3, b"mine\n")


async def test_a_rename_that_was_sent_but_did_not_settle_is_unknown_kit_no_result(rig, monkeypatch):
    r = rig()
    Script(monkeypatch, rename=settled(link.ResultKind.UNKNOWN, "not_received"))
    with pytest.raises(Unknown) as caught:
        await r.files.put_request(3, b"mine\n")
    assert caught.value.reason is Reason.KIT_NO_RESULT


async def test_a_lost_link_at_the_rename_is_unknown_too(rig, monkeypatch):
    r = rig()
    Script(monkeypatch, rename=settled(link.ResultKind.FAILED, "link_lost"))
    with pytest.raises(Unknown):
        await r.files.put_request(3, b"mine\n")


async def test_busy_after_the_retries_before_the_rename_is_an_oserror(rig, monkeypatch):
    r = rig()
    script = Script(monkeypatch, stat=settled(link.ResultKind.FAILED, "busy"))
    with pytest.raises(OSError):
        await r.files.put_request(3, b"mine\n")
    assert script.names().count("stat") == 4 and "write" not in script.names()  # one call and three retries


async def test_a_rename_failure_that_settled_is_an_oserror(rig, monkeypatch):
    r = rig()
    Script(monkeypatch, rename=settled(link.ResultKind.FAILED, "io_error"))
    with pytest.raises(OSError):
        await r.files.put_request(3, b"mine\n")


# ---- read failures ----------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kind,code", [(link.ResultKind.FAILED, "io_error"), (link.ResultKind.FAILED, "busy"),
                                       (link.ResultKind.UNKNOWN, "not_received")])
async def test_a_result_read_error_is_unknown_never_none(rig, monkeypatch, kind, code):
    r = rig()
    Script(monkeypatch, get=settled(kind, code), stat=settled(kind, code))
    with pytest.raises(Unknown) as caught:
        await r.files.read_result("res-7.txt")
    assert caught.value.reason is Reason.KIT_NO_RESULT


async def test_a_journal_read_error_is_an_oserror(rig, monkeypatch):
    r = rig()
    Script(monkeypatch, stat=settled(link.ResultKind.FAILED, "io_error"))
    with pytest.raises(OSError):
        await r.files.read_journal_tail()


# ---- the exact names --------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["journal.txt", "res-7.txt.tmp", "res-.txt", "res-7-other.txt", "../luma/kit/res-7.txt", "res-7.txt/", "/luma/kit/res-7.txt",
                                  "res-a.txt", "", "console", "res-7.TXT", "res-12345678901.txt", "res-7\n.txt"])
async def test_every_other_read_name_is_refused_with_nothing_sent(rig, name):
    r = rig()
    with pytest.raises(Refused) as caught:
        await r.files.read_result(name)
    assert caught.value.reason is Reason.PATH_POLICY
    assert r.opened == 0 and r.decides == []


@pytest.mark.parametrize("n", [0, -1, 2**32, True, "5", 1.5, None])
async def test_every_other_request_number_is_refused_with_nothing_sent(rig, n):
    r = rig()
    with pytest.raises(Refused) as caught:
        await r.files.put_request(n, b"x\n")  # type: ignore[arg-type]
    assert caught.value.reason is Reason.PATH_POLICY
    assert r.opened == 0 and r.decides == []


async def test_an_empty_request_is_refused_with_nothing_sent(rig):
    r = rig()
    with pytest.raises(Refused):
        await r.files.put_request(1, b"")
    assert r.opened == 0


async def test_only_the_named_paths_are_ever_sent_and_nothing_is_deleted(rig, monkeypatch):
    r = rig()
    paths: list[str] = []
    script = Card({RES: b"r", JOURNAL: b"j\n"}).install(monkeypatch)
    real_calls = script.calls
    # record the path of every call through the stand-in
    for name in ("stat", "write", "rename", "get", "read_range", "delete"):
        original = getattr(tl.FsOps, name)

        def spy(self_, *a, _o=original, **kw):  # noqa: ANN001, ANN002, ANN003, ANN202
            paths.extend(x for x in a if isinstance(x, str))
            return _o(self_, *a, **kw)

        setattr(tl.FsOps, name, spy)
    await r.files.put_request(2, b"x\n")
    await r.files.read_result("res-7.txt")
    await r.files.read_journal_tail()
    assert real_calls and "delete" not in script.names(), "the Mac deletes nothing in the kit tree"
    allowed = {"/3ds-mcp/kit/req-2.txt", "/3ds-mcp/kit/req-2.txt.tmp", RES, JOURNAL}
    assert paths and set(paths) <= allowed, set(paths) - allowed


async def test_each_calls_cap_is_passed_to_fsops(rig, monkeypatch):
    r = rig()
    script = Card({RES: b"r", JOURNAL: b"j\n"}).install(monkeypatch)
    await r.files.put_request(2, b"x\n")
    put = {name: budget for name, budget in script.calls}
    assert 0 < put["stat"] <= tl.STAT_CAP_S and 0 < put["write"] <= tl.WRITE_CAP_S and 0 < put["rename"] <= tl.RENAME_CAP_S
    assert REAL_CAPS["STAT_CAP_S"] + REAL_CAPS["WRITE_CAP_S"] + REAL_CAPS["RENAME_CAP_S"] <= REAL_CAPS["PUT_CAP_S"]
    assert (REAL_CAPS["STAT_CAP_S"], REAL_CAPS["WRITE_CAP_S"], REAL_CAPS["RENAME_CAP_S"], REAL_CAPS["PUT_CAP_S"], REAL_CAPS["READ_CAP_S"]) == (3.0, 7.0, 5.0, 15.0, 8.0)
    script.calls.clear()
    await r.files.read_result("res-7.txt")
    assert [c for c in script.calls if c[0] == "get"] == [("get", tl.READ_CAP_S)] and tl.RESULT_CAP_BYTES == 64 * 1024
    script.calls.clear()
    await r.files.read_journal_tail()
    assert dict(script.calls)["stat"] == tl.READ_CAP_S and tl.JOURNAL_TAIL_BYTES == 8 * 1024


async def test_the_plan_budget_fits_inside_the_kit_call_budget():
    from threeds_mcp.kit.client import WAIT_S
    from threeds_mcp.kit.tools import KIT_CALL_BUDGET_S

    one_pass = REAL_CAPS["PUT_CAP_S"] + 20.0 + WAIT_S + 3 * REAL_CAPS["READ_CAP_S"]
    assert one_pass <= KIT_CALL_BUDGET_S
