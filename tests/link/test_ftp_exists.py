"""FTP-F2a: the route choice and ``n3ds_exists`` over FTP (FTP-PLAN section 6: T1 memory half, T5 through the tool, T6, T8, T23, and
the fences of 4.1 read half). The stock road is the fake debugger of ``test_files_tools`` (its ``log`` shows what it saw); the FTP
road is the loopback model of ftpd; the link is a scripted console where a test needs it up. Loopback only."""

from __future__ import annotations

import socket
import time
from types import SimpleNamespace

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeVFileStub, build_sdfiles, open_run
from tests.fakes.ftpd_model import ModelFtpd
from tests.link.scripted import status_payload
from tests.link.test_routing import KEY, SCALE, anyio_backend, det, make  # noqa: F401 - fixtures
from tests.link.waitclock import WaitClock
from tests.server_helpers import CALIBRATED, Harness
from threeds_mcp.config import state_dir
from threeds_mcp.files.ftpconn import Fault
from threeds_mcp.files.tools import LinkFiles, build_file_tools
from threeds_mcp.install.push import PushConnection, push_open
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.link.detect import Detection
from threeds_mcp.server.app import assemble
from threeds_mcp.server.ftprun import FBI_NOTE, FtpRunner, fault_result
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.results import Reason
from threeds_mcp.server.routing import NOT_PROVEN_NOTE, FtpLook, RouteTable

pytestmark = pytest.mark.anyio
LOG = "sdmc:/3ds-mcp/testapp/boot.txt"
CARD = {"/3ds-mcp/testapp/boot.txt": b"build-id: X\n"}


def stock_det(code: str = "unreachable") -> Detection:
    return Detection("stock", code, code, 0.0)


def free_port() -> int:
    probe = socket.create_server(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    return port


class Rig:
    """The file tools through the gate, with the stock road (fake debugger), the FTP road and, when ``console`` is given, a link."""

    def __init__(self, ftp_port: int, *, detection: Detection | None = None, console=None, holds_key: bool = False, consoles: int = 1) -> None:
        where = state_dir()
        self.stub = FakeVFileStub({LOG: b"build-id: X\n"})
        self.rig = make_rig(loaded(where, CALIBRATED))
        self.folder = open_run(self.rig, where / "runs" / "r1")
        sd = build_sdfiles(self.rig, self.stub)
        self.table = RouteTable(lambda: detection or stock_det(), lambda: 0.0)
        target = link.LinkTarget("127.0.0.1", KEY, console.port) if console is not None else None
        self.runner = LinkRunner(self.table, GrantView(), link_target=lambda: target,
                                 link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0))
        self.link_files = LinkFiles(self.runner, sd.policy)
        self.look = FtpLook(time.monotonic)
        self.ftp = FtpRunner("127.0.0.1", ftp_port, self.look, self.table, login=None, holds_key=lambda: holds_key, consoles=lambda: consoles)
        specs = build_file_tools(self.rig.console, sd, link_files=self.link_files, ftp=self.ftp)
        registry, gate = assemble(self.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=specs, directory=where)
        self.h = Harness(self.rig, registry, gate, registry.build_mcp())

    async def exists(self, path: str = LOG, **kw) -> str:
        return await self.h.text("n3ds_exists", path=path, **kw)


@pytest.fixture
def rigs():
    made: list[Rig] = []

    def build(port: int, **kw) -> Rig:
        made.append(Rig(port, **kw))
        return made[-1]

    yield build
    for item in made:
        item.stub.close()


@pytest.fixture
def card():
    with ModelFtpd(dict(CARD)) as fake:
        yield fake


# ---- the four lines of the brief -------------------------------------------------------------------------------------------------
async def test_no_route_and_the_link_up_makes_no_ftp_connection(make, rigs, card):
    seen: list[int] = []
    console = make(lambda conn: conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(boot=5)),
                                           frames.T_GRANT_LIST: lambda c, f: c.ok(bytes([0])),
                                           frames.T_FS_STAT: lambda c, f: (seen.append(f.type), c.err(frames.ErrorCode.NOT_FOUND))}))
    r = rigs(card.port, detection=det(), console=console)
    text = await r.exists()
    assert text.startswith("OK") and '"exists": false' in text and '"route": "link"' in text, text
    assert card.connections == 0 and r.look.looks == 0 and r.stub.log == [] and seen


async def test_no_link_nothing_on_port_5000_stock_up_one_look_then_stock_and_no_second_look(rigs):
    r = rigs(free_port())
    first = await r.exists()
    assert first.startswith("OK") and '"exists": true' in first and '"route": "stock"' in first, first
    assert r.look.looks == 1 and r.stub.log
    seen = len(r.stub.log)
    second = await r.exists()
    assert '"route": "stock"' in second and r.look.looks == 1  # a "no" is remembered 10 s: no second look
    assert len(r.stub.log) > seen


async def test_no_link_ftpd_greets_stock_up_ftp_is_the_road(rigs, card):
    r = rigs(card.port)
    text = await r.exists()
    assert text.startswith("OK") and '"exists": true' in text and '"route": "ftp"' in text and "over FTP" in text, text
    assert '"is_dir": false' in text and '"size": 12' in text
    assert r.stub.log == [] and card.connections == 1  # the stock fake saw nothing
    assert card.verbs[-1] == "QUIT"  # the connection was closed politely at the end
    assert card.path_commands() == ["MLST /3ds-mcp/testapp/boot.txt"]


async def test_route_stock_makes_no_look_at_all(rigs, card):
    r = rigs(card.port)
    text = await r.exists(route="stock")
    assert '"route": "stock"' in text and '"exists": true' in text
    assert card.connections == 0 and r.look.looks == 0


# ---- T8 ------------------------------------------------------------------------------------------------------------------------------
async def test_route_stock_makes_no_look_even_when_the_link_was_detected_and_ftp_answers_to_auto(rigs, card):
    r = rigs(card.port)
    assert '"route": "ftp"' in await r.exists()  # auto: detected first, then FTP: one connection
    assert card.connections == 1 and r.look.looks == 1
    text = await r.exists(route="stock")
    assert '"route": "stock"' in text and card.connections == 1 and r.look.looks == 1


async def test_t8_a_missing_name_is_false(rigs, card):
    r = rigs(card.port)
    text = await r.exists("sdmc:/3ds-mcp/testapp/none.txt")
    assert text.startswith("OK") and '"exists": false' in text and '"route": "ftp"' in text, text


async def test_t8_a_folder_is_a_folder(rigs, card):
    text = await rigs(card.port).exists("sdmc:/3ds-mcp/testapp")
    assert '"exists": true' in text and '"is_dir": true' in text, text


@pytest.mark.parametrize("code", [550, 450])
async def test_t8_an_error_that_is_not_absent_is_failed_with_its_number_and_never_its_words(rigs, code, monkeypatch):
    monkeypatch.setattr(ModelFtpd, "error_text", staticmethod(lambda number: "Error"))  # a bare number: not "No such file or directory"
    with ModelFtpd(dict(CARD), fail_at=[("MLST", code)]) as fake:
        text = await rigs(fake.port).exists()
    assert text.startswith("FAILED ftp_error") and f"ftpd answered {code}" in text and "Error" not in text, text
    assert '"route": "ftp"' in text and f'"code": {code}' in text


# ---- T6 and the named road -----------------------------------------------------------------------------------------------------------
async def test_t6_route_ftp_with_nothing_on_the_port_is_refused_and_never_falls_back(rigs):
    r = rigs(free_port())
    text = await r.exists(route="ftp")
    assert text.startswith("REFUSED ftp_unreachable") and '"route": "ftp"' in text, text
    assert r.stub.log == []  # the stock fake saw nothing


async def test_route_link_with_the_link_down_is_refused_and_sends_nothing(rigs, card):
    r = rigs(card.port)
    text = await r.exists(route="link")
    assert text.startswith("REFUSED") and card.connections == 0 and r.stub.log == [], text


async def test_a_bad_road_word_is_a_bad_argument(rigs, card):
    text = await rigs(card.port).exists(route="ftps")
    assert text.startswith("REFUSED bad_argument") and "auto, link, ftp, stock" in text and card.connections == 0


# ---- T1 memory half -----------------------------------------------------------------------------------------------------------------
async def test_t1_a_silent_listener_gets_one_look_ten_calls_and_route_ftp_looks_again(rigs):
    with ModelFtpd(dict(CARD), silent=True) as fake:
        r = rigs(fake.port)
        first = await r.exists()
        assert '"route": "stock"' in first and FBI_NOTE in first, first
        for _ in range(9):
            again = await r.exists()
            assert '"route": "stock"' in again and FBI_NOTE not in again
        assert fake.connections == 1 and fake.bytes_received == 0
        forced = await r.exists(route="ftp")
        assert forced.startswith("REFUSED ftp_unreachable") and FBI_NOTE in forced, forced
        assert fake.connections == 2 and fake.bytes_received == 0


# ---- T23 ----------------------------------------------------------------------------------------------------------------------------
async def test_t23_no_look_while_a_push_is_open_and_one_after_it_closes(rigs):
    with ModelFtpd(dict(CARD), silent=True) as fake:
        r = rigs(fake.port)
        r.look = r.ftp.look = FtpLook(time.monotonic, pushing=lambda: push_open("127.0.0.1", fake.port))
        push = await PushConnection.open("127.0.0.1", 200, port=fake.port)
        try:
            assert push_open("127.0.0.1", fake.port) and fake.connections == 1
            text = await r.exists()
            assert '"route": "stock"' in text and fake.connections == 1  # no second connection
            forced = await r.exists(route="ftp")
            assert forced.startswith("REFUSED ftp_unreachable") and "push" in forced and fake.connections == 1
        finally:
            await push.close()
        assert not push_open("127.0.0.1", fake.port)
        await r.exists()
        assert fake.connections == 2


async def test_the_push_record_counts_each_connection_and_close_is_idempotent():
    with ModelFtpd(silent=True) as fake:
        one = await PushConnection.open("127.0.0.1", 100, port=fake.port)
        two = await PushConnection.open("127.0.0.1", 100, port=fake.port)
        await one.close()
        await one.close()
        assert push_open("127.0.0.1", fake.port)
        await two.close()
        assert not push_open("127.0.0.1", fake.port) and not push_open("127.0.0.1")


# ---- the fences, read half --------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", ["sdmc:/luma/mcp/key.bin", "/luma/MCP", "/luma/mcp/grants.txt", "sdmc:/3ds-mcp/kit/../../luma/mcp/key.bin"])
async def test_the_key_folder_is_refused_over_ftp_and_no_path_command_is_sent(rigs, path):
    with ModelFtpd({"/luma/mcp/key.bin": b"k", **CARD}) as fake:
        text = await rigs(fake.port).exists(path)
        assert text.startswith("REFUSED path_policy"), text
        assert fake.path_commands() == []


async def test_a_game_image_name_is_refused_before_any_look(rigs, card):
    r = rigs(card.port)
    text = await r.exists("sdmc:/games/game.gba")
    assert text.startswith("REFUSED path_policy") and card.connections == 0 and r.look.looks == 0


async def test_a_path_outside_the_read_list_is_refused_over_ftp_with_the_policy_words(rigs, card):
    text = await rigs(card.port).exists("sdmc:/private/x.txt")
    assert text.startswith("REFUSED path_policy") and card.path_commands() == [], text
    assert '"route"' not in text.replace('"route": "ftp"', "")  # never the link's route word


# ---- 4.7: the right console -------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("kw", [{"consoles": 2}, {"detection": stock_det("not_paired"), "holds_key": True},
                                {"detection": stock_det("bad_key")}])
async def test_reads_carry_the_note_when_ftp_cannot_prove_the_console(rigs, card, kw):
    text = await rigs(card.port, **kw).exists()
    assert '"route": "ftp"' in text and NOT_PROVEN_NOTE in text, text


async def test_reads_carry_no_note_when_the_table_says_it_is_our_console(rigs, card):
    assert NOT_PROVEN_NOTE not in await rigs(card.port, detection=stock_det("not_paired")).exists()


# ---- the runner itself (a plain session, no gate) ------------------------------------------------------------------------------------
def plain_session(left: float = 10.0):
    events: list[str] = []
    return SimpleNamespace(
        events=events, time_left_s=lambda: left, mark_state_sent=lambda: events.append("sent"),
        mark_effect_pending=lambda text, reason=None: events.append(f"effect:{reason.value}"),
        clear_effect_pending=lambda: events.append("clear"),
    )


def runner_for(port: int, **kw) -> tuple[FtpRunner, RouteTable]:
    table = RouteTable(lambda: stock_det(), lambda: 0.0)
    table.refresh()
    return FtpRunner("127.0.0.1", port, FtpLook(time.monotonic), table, login=None, **kw), table


async def test_fewer_than_three_seconds_left_is_refused_deadline_with_nothing_sent(card):
    runner, _ = runner_for(card.port)
    out = await runner.run(plain_session(2.5), "x", lambda conn, marks: pytest.fail("work ran"))
    assert out.result.reason is Reason.DEADLINE and card.connections == 0


async def test_the_connection_is_closed_when_the_work_raises_and_a_set_effect_mark_stays(card):
    runner, _ = runner_for(card.port)
    session = plain_session()

    def work(conn, marks):
        marks.effect("a change may be under way")
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError):
        await runner.run(session, "x", work)
    assert session.events == ["effect:ftp_unsettled"]  # not cleared: the gate ends it UNKNOWN
    time.sleep(0.2)
    assert card.verbs[-1] == "QUIT"


async def test_the_effect_mark_is_cleared_when_the_work_returns(card):
    runner, _ = runner_for(card.port)
    session = plain_session()

    def work(conn, marks):
        marks.state_sent()
        marks.effect("a change may be under way")
        from threeds_mcp.server.results import ok

        return ok("done")

    out = await runner.run(session, "x", work, change=True)
    assert out.result.data["route"] == "ftp" and "over FTP" in out.result.text
    assert session.events == ["sent", "effect:ftp_unsettled", "clear"]


@pytest.mark.parametrize("detection", ["bad_key", "busy", "version", "protocol", "refused"])
async def test_a_change_is_refused_not_proven_before_any_path_command(card, detection):
    table = RouteTable(lambda: stock_det(detection), lambda: 0.0)
    table.refresh()
    runner = FtpRunner("127.0.0.1", card.port, FtpLook(time.monotonic), table, login=None)
    out = await runner.run(plain_session(), "put", lambda conn, marks: pytest.fail("work ran"), change=True)
    assert out.result.reason is Reason.FTP_NOT_PROVEN and card.path_commands() == [] and card.verbs[-1] == "QUIT"


async def test_two_consoles_refuse_a_change_and_one_allows_it(card):
    runner, _ = runner_for(card.port, consoles=lambda: 2)
    out = await runner.run(plain_session(), "put", lambda conn, marks: pytest.fail("work ran"), change=True)
    assert out.result.reason is Reason.FTP_NOT_PROVEN
    runner, _ = runner_for(card.port)
    from threeds_mcp.server.results import ok

    assert (await runner.run(plain_session(), "put", lambda conn, marks: ok("done"), change=True)).result.reason is None


async def test_no_look_when_the_link_has_no_address(card):
    table = RouteTable(lambda: stock_det("no_host"), lambda: 0.0)
    table.refresh()
    runner = FtpRunner("127.0.0.1", card.port, FtpLook(time.monotonic), table, login=None)
    assert (await runner.run(plain_session(), "x", lambda c, m: pytest.fail("ran"))).result is None
    assert (await runner.run(plain_session(), "x", lambda c, m: pytest.fail("ran"), forced=True)).result.reason is Reason.FTP_UNREACHABLE
    assert card.connections == 0


# ---- the one mapping from a Fault to a result ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize(("kind", "reason", "cls"), [
    ("unreachable", Reason.FTP_UNREACHABLE, "REFUSED"), ("silent", Reason.FTP_UNREACHABLE, "REFUSED"),
    ("not_ftpd", Reason.FTP_UNREACHABLE, "REFUSED"), ("login", Reason.FTP_LOGIN, "REFUSED"),
    ("lost", Reason.FTP_LOST, "FAILED"), ("deadline", Reason.FTP_LOST, "FAILED"),
    ("error", Reason.FTP_ERROR, "FAILED"), ("data_port", Reason.FTP_ERROR, "FAILED"), ("unsafe", Reason.FTP_ERROR, "FAILED"),
    ("too_big", Reason.FTP_ERROR, "FAILED"), ("short", Reason.FTP_ERROR, "FAILED"), ("config", Reason.FTP_ERROR, "FAILED"),
])
def test_fault_kinds_map_to_the_six_reasons(kind, reason, cls):
    got = fault_result(Fault(kind, "our words", 550 if kind == "error" else None), "exists /x")
    assert got.reason is reason and got.cls.name == cls
    assert got.data["route"] == "ftp" and "over FTP" in got.text and "our words" in got.text


def test_the_six_reasons_have_fix_lines_and_unsettled_is_the_unknown_one():
    from threeds_mcp.server.fixlines import FIX_LINES as MC_FIX_LINES

    names = (Reason.FTP_UNREACHABLE, Reason.FTP_LOGIN, Reason.FTP_LOST, Reason.FTP_ERROR, Reason.FTP_UNSETTLED, Reason.FTP_NOT_PROVEN)
    assert all(name in MC_FIX_LINES for name in names)
    assert [name.value for name in names] == ["ftp_unreachable", "ftp_login", "ftp_lost", "ftp_error", "ftp_unsettled", "ftp_not_proven"]
    first = list(Reason).index(names[0])  # together and in this order; later reasons come after them
    assert list(Reason)[first:first + 6] == list(names)


# ---- the text helper ----------------------------------------------------------------------------------------------------------------------
def test_the_text_helper_hides_title_ids_and_game_files_where_only_the_list_scope_opened_the_folder():
    from threeds_mcp.files.ftpfence import shown_path
    from threeds_mcp.files.policy import Policy

    files = LinkFiles(None, Policy(lambda: [], lambda: [], lambda: []))  # type: ignore[arg-type]
    assert shown_path(files, "/3ds/0004000000123400/readme.txt") == "/3ds/[a title id]/readme.txt"
    assert shown_path(files, "/3ds-mcp/x.txt") == "/3ds-mcp/x.txt"
