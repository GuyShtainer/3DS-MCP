"""FTP-F2b part 1: ls, get and hash over FTP, the one title-id mask, the cut listing, the 4.5 notice and the read fences of all three
tools (FTP-PLAN section 6: T7, T9, T10, T11 read half). The FTP road is the loopback model of ftpd; the stock road is the fake debugger
(its ``log`` shows it saw nothing). Game file CONTENT is never read here and only their names are shown."""

from __future__ import annotations

import hashlib
import json
import random
import time

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeVFileStub, build_sdfiles, open_run
from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_exists import free_port, stock_det
from tests.link.test_routing import SCALE, anyio_backend, det, make  # noqa: F401 - fixtures
from tests.link.waitclock import WaitClock
from tests.server_helpers import CALIBRATED, Harness
from threeds_mcp.config import DEFAULT_LIST_ROOTS, state_dir
from threeds_mcp.files import ftpconn
from threeds_mcp.files.ftpconn import Done, Fault, FtpConn
from threeds_mcp.files.paths import strip_unprintable, title_mask
from threeds_mcp.files.policy import ListSettings
from threeds_mcp.files.tools import FTP_GET_CAP_BYTES, FTP_HASH_CAP_BYTES, LinkFiles, build_file_tools, build_link_file_tools
from threeds_mcp.link import client as link
from threeds_mcp.server.app import assemble
from threeds_mcp.server.ftprun import NO_LOGIN_NOTICE, FtpRunner
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.linkrun import GrantView, LinkRunner
from threeds_mcp.server.routing import FtpLook, RouteTable

pytestmark = pytest.mark.anyio
TID = "0004000000AABBCC"  # tools/r14_fake_ids.txt
TID2 = "0004000000112233"
LOG = "sdmc:/3ds-mcp/testapp/boot.txt"
MASK = "[a title id]"


def body(text: str) -> dict:
    return json.loads(text[text.index("{"):])


class Rig:
    """The file tools through the gate: the stock road (fake debugger, no process list: debugger off), the FTP road, no link."""

    def __init__(self, ftp_port: int, *, scope: str = "all", read_paths: tuple[str, ...] = ("sdmc:/luma",), detection=None, console=None, extra=()) -> None:
        where = state_dir()
        self.stub = FakeVFileStub({LOG: b"build-id: X\n"})
        self.rig = make_rig(loaded(where, CALIBRATED))
        open_run(self.rig, where / "runs" / "r1")
        self.folder = where / "runs" / "r1"
        sd = build_sdfiles(self.rig, self.stub, read_paths=read_paths, list_settings=lambda: ListSettings(scope, DEFAULT_LIST_ROOTS))
        self.table = RouteTable(lambda: detection or stock_det(), lambda: 0.0)
        target = link.LinkTarget("127.0.0.1", b"k" * 32, console.port) if console is not None else None
        self.runner = LinkRunner(self.table, GrantView(), link_target=lambda: target,
                                 link_factory=lambda t: link.Link(t, clock=WaitClock(SCALE), io_timeout=10.0))
        self.link_files = LinkFiles(self.runner, sd.policy)
        self.look = FtpLook(time.monotonic)
        self.ftp = FtpRunner("127.0.0.1", ftp_port, self.look, self.table, login=None, holds_key=lambda: False, consoles=lambda: 1)
        specs = [*build_file_tools(self.rig.console, sd, link_files=self.link_files, ftp=self.ftp),
                 *build_link_file_tools(self.link_files, self.rig.console, ftp=self.ftp), *(extra(self) if callable(extra) else extra)]
        registry, gate = assemble(self.rig.console, identity=ServerIdentity(4711, "test", "KQZT"), extra_specs=specs, directory=where)
        self.h = Harness(self.rig, registry, gate, registry.build_mcp())

    async def text(self, tool: str, **kw) -> str:
        return await self.h.text(tool, **kw)


@pytest.fixture
def rigs():
    made: list[Rig] = []

    def build(port: int, **kw) -> Rig:
        made.append(Rig(port, **kw))
        return made[-1]

    yield build
    for item in made:
        item.stub.close()


# ---- step 1: the one mask ------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("name", [TID, f"{TID}.cia", f"{TID}.cia.mcp-ftp-old", f"{TID}.cia.mcp-ftp-new", f"{TID[:8]}\u200b{TID[8:]}", f"\x1b[1m{TID}", TID.lower()])
def test_the_mask_catches_a_title_id_in_every_spelling_ftpd_can_show(name):
    assert title_mask(name) == MASK


@pytest.mark.parametrize("name", ["tool.3dsx", "notes.txt.mcp-ftp-old", "x.gba", "x" + TID, TID + "0", "plain", "0004000000AABB"])
def test_the_mask_leaves_other_names_alone(name):
    assert title_mask(name) is None


def test_strip_unprintable_drops_ansi_and_zero_width():
    assert strip_unprintable("a\x1b[31mb\u200bc") == "abc"


async def test_ls_masks_title_ids_with_suffixes_and_hidden_characters_and_keeps_the_rest(rigs):
    files = {f"/cias/{TID}.cia.mcp-ftp-old": b"x", f"/cias/{TID2[:6]}\u200b{TID2[6:]}": b"x", "/cias/tool.3dsx": b"t",
             "/cias/notes.txt.mcp-ftp-old": b"n", f"/cias/{TID}/inner.txt": b"i", "/cias/x.gba/inner.txt": b"i"}
    with ModelFtpd(files) as fake:
        text = await rigs(fake.port).text("n3ds_ls", path="sdmc:/cias")
    got = body(text)["entries"]
    names = sorted(e["name"] for e in got)
    assert names.count(MASK) == 3 and "tool.3dsx" in names and "notes.txt.mcp-ftp-old" in names and "x.gba" in names, text
    assert TID not in text and TID2 not in text and "AABBCC" not in text, text


# ---- step 2: a cut MLSD -------------------------------------------------------------------------------------------------------------
def test_a_listing_cut_in_the_middle_of_a_line_is_a_fault_not_a_short_list():
    files = {f"/d/{'long-name-' * 5}{i:02}.txt": b"x" for i in range(12)}
    with ModelFtpd(files, cut_at=("MLSD", "data")) as fake:
        opened = FtpConn.open("127.0.0.1", fake.port, login=None)
        assert isinstance(opened, Done)
        got = opened.value.list("/d")
    assert isinstance(got, Fault) and got.kind == "short", got


async def test_the_tool_reports_a_cut_listing_as_failed(rigs):
    files = {f"/d/{'long-name-' * 5}{i:02}.txt": b"x" for i in range(12)}
    with ModelFtpd(files, cut_at=("MLSD", "data")) as fake:
        text = await rigs(fake.port).text("n3ds_ls", path="sdmc:/d")
    assert text.startswith("FAILED"), text


# ---- step 3: ls over FTP ------------------------------------------------------------------------------------------------------------
async def test_t7_ls_over_ftp_with_the_debugger_off_masks_names_and_sends_nothing_to_the_stock_road(rigs):
    files = {f"/cias/{TID}/a.txt": b"a", f"/cias/{TID}.cia.mcp-ftp-old": b"x", "/cias/r.gba": b"r", "/cias/r.gba.mcp-ftp-old": b"r",
             "/cias/tool.3dsx": b"tool", "/cias/sub/b.txt": b"b"}
    with ModelFtpd(files) as fake:
        r = rigs(fake.port)
        text = await r.text("n3ds_ls", path="sdmc:/cias")
        assert text.startswith("OK") and '"route": "ftp"' in text and "over FTP" in text, text
        assert TID not in text
        rows = body(text)["entries"]
        assert [row["name"] for row in rows].count(MASK) == 2  # the folder (no cdir row) and the suffixed copy
        assert {"r.gba", "r.gba.mcp-ftp-old"} <= {row["name"] for row in rows}  # game file names are shown (Guy, 2026-12-22)
        assert "tool.3dsx" in [row["name"] for row in rows] and next(row for row in rows if row["name"] == "sub")["is_dir"] is True
        assert all(set(row) == {"name", "size", "is_dir", "mtime"} and row["mtime"] is None for row in rows if row["name"] in ("tool.3dsx", "sub"))
        assert next(row for row in rows if row["name"] == "tool.3dsx")["size"] == 4
        assert not any(row.get("size") for row in rows if row["name"] == MASK)  # a masked row keeps no size
        assert r.stub.log == [] and fake.path_commands() == ["MLSD /cias"]
        assert fake.verbs[-1] == "QUIT"


async def test_a_failed_listing_of_a_path_with_a_title_id_names_the_id_nowhere(rigs):
    with ModelFtpd({f"/cias/{TID}/a.txt": b"a"}, fail_at=[("MLSD", 550)]) as fake:
        text = await rigs(fake.port).text("n3ds_ls", path=f"sdmc:/cias/{TID}")
    assert text.startswith("FAILED") and TID not in text and "AABBCC" not in text and MASK in text, text


async def test_a_listing_of_501_entries_gives_500_and_says_it_was_cut(rigs):
    files = {f"/big/f{i:04}.txt": b"" for i in range(501)}
    with ModelFtpd(files) as fake:
        text = await rigs(fake.port).text("n3ds_ls", path="sdmc:/big")
    got = body(text)
    assert len(got["entries"]) == 500 and got["truncated"] is True and got["seen"] == 500 and "truncated" in text.lower(), text


async def test_a_name_with_a_control_character_is_cleaned_not_hidden(rigs):
    with ModelFtpd({"/d/a\x1b[1mb.txt": b"x", "/d/ok.txt": b"y"}) as fake:
        text = await rigs(fake.port).text("n3ds_ls", path="sdmc:/d")
    assert "\\u001b" not in text and "ok.txt" in text and body(text)["truncated"] is False, text


async def test_ls_with_no_link_and_no_ftpd_is_the_link_refusal_with_the_ftpd_hint(rigs):
    r = rigs(free_port())
    text = await r.text("n3ds_ls", path="sdmc:/3ds-mcp")
    assert text.startswith("REFUSED") and text.rstrip().split("\n")[0].endswith("or open ftpd on the console") or "or open ftpd on the console" in text, text
    assert r.stub.log == []


async def test_ls_route_stock_is_refused_with_no_connection(rigs):
    with ModelFtpd({"/d/a.txt": b"a"}) as fake:
        r = rigs(fake.port)
        text = await r.text("n3ds_ls", path="sdmc:/d", route="stock")
        assert text.startswith("REFUSED bad_argument") and "the stock route has no listing; use the link or ftpd" in text
        assert fake.connections == 0 and r.look.looks == 0


async def test_ls_route_ftp_with_nothing_on_the_port_is_refused_and_never_falls_back(rigs):
    r = rigs(free_port())
    text = await r.text("n3ds_ls", path="sdmc:/d", route="ftp")
    assert text.startswith("REFUSED ftp_unreachable") and r.stub.log == []


# ---- step 4: get over FTP -----------------------------------------------------------------------------------------------------------
BIG = random.Random(11).randbytes(300 * 1024)


async def test_t9_get_a_300_kib_file_over_ftp_is_saved_and_checked_by_length(rigs):
    with ModelFtpd({"/luma/big.bin": BIG}) as fake:
        r = rigs(fake.port)
        text = await r.text("n3ds_get", path="sdmc:/luma/big.bin")
        got = body(text)
        assert text.startswith("OK") and got["route"] == "ftp" and got["size"] == len(BIG) and got["verified"] == "length", text
        assert got["sha256"] == hashlib.sha256(BIG).hexdigest() and got["sha1"] == hashlib.sha1(BIG).hexdigest()
        assert "SHA-256 is this Mac's own" in text
        saved = [p for p in (r.folder / "files").iterdir()]
        assert len(saved) == 1 and saved[0].read_bytes() == BIG
        lines = r.rig.run.records("get")
        assert len(lines) == 1 and lines[0]["route"] == "ftp" and lines[0]["size"] == len(BIG) and lines[0]["sha1"] == got["sha1"]
        assert r.stub.log == [] and fake.verbs.count("RETR") == 1


async def test_t10_a_cut_transfer_is_failed_with_no_bytes_no_file_and_no_get_line(rigs):
    with ModelFtpd({"/luma/big.bin": BIG}, cut_at=("RETR", "data")) as fake:
        r = rigs(fake.port)
        text = await r.text("n3ds_get", path="sdmc:/luma/big.bin")
        assert text.startswith("FAILED"), text
        assert not (r.folder / "files").exists() or list((r.folder / "files").iterdir()) == []
        assert r.rig.run.records("get") == []


async def test_t10_a_listed_size_over_the_limit_is_refused_and_no_retr_is_sent(rigs):
    with ModelFtpd({"/luma/huge.bin": b"\0" * (FTP_GET_CAP_BYTES + 1)}) as fake:
        text = await rigs(fake.port).text("n3ds_get", path="sdmc:/luma/huge.bin")
        assert text.startswith("REFUSED") and str(FTP_GET_CAP_BYTES + 1) in text and str(FTP_GET_CAP_BYTES) in text, text
        assert "RETR" not in fake.verbs


async def test_get_a_missing_name_and_a_folder_are_failed_bad_argument(rigs):
    with ModelFtpd({"/luma/dir/a.txt": b"a"}) as fake:
        r = rigs(fake.port)
        missing = await r.text("n3ds_get", path="sdmc:/luma/none.txt")
        folder = await r.text("n3ds_get", path="sdmc:/luma/dir")
    assert missing.startswith("FAILED bad_argument") and "does not exist" in missing, missing
    assert folder.startswith("FAILED bad_argument") and "is a folder" in folder, folder
    assert "RETR" not in fake.verbs


async def test_get_with_a_range_over_ftp_is_refused_before_any_connection(rigs):
    with ModelFtpd({"/luma/a.txt": b"abc"}) as fake:
        text = await rigs(fake.port).text("n3ds_get", path="sdmc:/luma/a.txt", offset=1, length=1)
    assert text.startswith("REFUSED") and "a range read needs the Rosalina link" in text and fake.connections == 0, text


async def test_get_route_stock_carries_its_road_and_makes_no_look(rigs):
    with ModelFtpd({LOG[len("sdmc:"):]: b"build-id: X\n"}) as fake:
        r = rigs(fake.port)
        text = await r.text("n3ds_get", path=LOG, route="stock")
        assert text.startswith("OK") and '"route": "stock"' in text and fake.connections == 0 and r.look.looks == 0, text
        assert len(list((r.folder / "files").iterdir())) == 1


# ---- step 5: hash over FTP ----------------------------------------------------------------------------------------------------------
async def test_hash_over_ftp_equals_hashlib_and_saves_nothing(rigs):
    with ModelFtpd({"/luma/big.bin": BIG}) as fake:
        r = rigs(fake.port)
        text = await r.text("n3ds_hash", path="sdmc:/luma/big.bin")
        got = body(text)
        assert text.startswith("OK") and got["sha256"] == hashlib.sha256(BIG).hexdigest() and got["size"] == len(BIG), text
        assert got["route"] == "ftp" and got["verified"] == "length"
        assert not (r.folder / "files").exists()


async def test_hash_over_the_limit_is_refused_and_no_retr_is_sent(rigs):
    with ModelFtpd({"/luma/huge.bin": b"\0" * (FTP_HASH_CAP_BYTES + 1)}) as fake:
        text = await rigs(fake.port).text("n3ds_hash", path="sdmc:/luma/huge.bin")
        assert text.startswith("REFUSED") and "RETR" not in fake.verbs, text


async def test_hash_route_stock_is_refused_with_nothing_sent(rigs):
    with ModelFtpd({"/luma/a.txt": b"a"}) as fake:
        r = rigs(fake.port)
        text = await r.text("n3ds_hash", path="sdmc:/luma/a.txt", route="stock")
        assert text.startswith("REFUSED") and fake.connections == 0 and r.stub.log == [], text


async def test_hash_with_no_link_and_no_ftpd_says_to_open_ftpd(rigs):
    text = await rigs(free_port()).text("n3ds_hash", path="sdmc:/luma/a.txt")
    assert text.startswith("REFUSED") and "or open ftpd on the console" in text, text


# ---- T11: the read fences of the three tools ------------------------------------------------------------------------------------------
FENCED = [
    "sdmc:/luma/mcp", "sdmc:/luma/mcp/key.bin", "sdmc:/luma/MCP/KEY.BIN", "sdmc:/luma/mcp/grants.txt",
    "sdmc:/3ds-mcp/probe", "sdmc:/3ds-mcp/probe/answer.txt",
    "sdmc:/3ds-mcp/kit", "sdmc:/3ds-mcp/kit/req-1.txt", "sdmc:/luma/kit", "sdmc:/luma/kit/journal.txt",
    "sdmc:/luma/dumps/../mcp/key.bin", "sdmc:/luma/x.gba", "sdmc:/luma/x.cia",
]
FILES = {"/cias/a.txt": b"a", "/luma/mcp/key.bin": b"k", "/luma/mcp/grants.txt": b"g", "/3ds-mcp/probe/answer.txt": b"p", "/3ds-mcp/kit/req-1.txt": b"q",
         "/luma/kit/journal.txt": b"j", "/luma/x.gba": b"g", "/luma/x.cia": b"c", "/luma/readme.txt": b"hello", "/3ds-mcp/testapp/boot.txt": b"build-id: X\n"}


@pytest.mark.parametrize("tool", ["n3ds_ls", "n3ds_get", "n3ds_hash"])
@pytest.mark.parametrize("path", FENCED)
async def test_t11_a_fenced_path_is_refused_by_every_read_tool_and_no_path_command_is_sent(rigs, tool, path):
    with ModelFtpd(dict(FILES)) as fake:
        text = await rigs(fake.port).text(tool, path=path)
        assert text.startswith("REFUSED path_policy"), text
        assert fake.path_commands() == [] and "RETR" not in fake.verbs


@pytest.mark.parametrize("tool,path,word", [("n3ds_ls", "sdmc:/cias", "OK"), ("n3ds_get", "sdmc:/luma/readme.txt", "OK"), ("n3ds_hash", "sdmc:/luma/readme.txt", "OK"),
                                            ("n3ds_get", LOG, "OK"), ("n3ds_hash", LOG, "OK"), ("n3ds_ls", "sdmc:/", "OK")])
async def test_t11_the_readable_places_are_not_refused(rigs, tool, path, word):
    with ModelFtpd(dict(FILES)) as fake:
        text = await rigs(fake.port).text(tool, path=path)
        assert text.startswith(word) and '"route": "ftp"' in text, text


@pytest.mark.parametrize("tool", ["n3ds_get", "n3ds_hash"])
async def test_t11_the_card_root_is_not_a_readable_file(rigs, tool):
    with ModelFtpd(dict(FILES)) as fake:
        text = await rigs(fake.port).text(tool, path="sdmc:/")
        assert text.startswith("REFUSED") and fake.path_commands() == [], text


# ---- step 6: the notice of 4.5 ------------------------------------------------------------------------------------------------------
async def test_the_no_password_notice_comes_once_and_describe_holds_it_after_the_first_read(rigs):
    with ModelFtpd(dict(FILES)) as fake:
        r = rigs(fake.port)
        assert "ftp" not in r.table.describe()  # no look yet
        first = await r.text("n3ds_get", path="sdmc:/luma/readme.txt")
        second = await r.text("n3ds_get", path="sdmc:/luma/readme.txt")
        assert NO_LOGIN_NOTICE in first and NO_LOGIN_NOTICE not in second, (first, second)
        held = r.table.describe()["ftp"]
        assert held["found"] is True and held["notice"] == NO_LOGIN_NOTICE
        assert fake.connections == 2  # describe never connected


async def test_the_notice_is_on_a_failed_first_reply_too(rigs):
    with ModelFtpd(dict(FILES)) as fake:
        r = rigs(fake.port)
        first = await r.text("n3ds_get", path="sdmc:/luma/none.txt")
        assert first.startswith("FAILED") and NO_LOGIN_NOTICE in first, first
        assert NO_LOGIN_NOTICE not in await r.text("n3ds_get", path="sdmc:/luma/none.txt")


async def test_describe_has_no_ftp_entry_when_the_look_found_nothing(rigs):
    r = rigs(free_port())
    await r.text("n3ds_ls", path="sdmc:/d")
    assert "ftp" not in r.table.describe()


# ---- FULL-FTP-PLAN 4.1: with route="ftp" the whole card but the closed places is read -----------------------------------------------
CLOSED_FTP = ["sdmc:/luma/mcp/key.bin", "sdmc:/backup/luma/mcp/key.bin", "sdmc:/3ds/ftpd/ftpd.cfg", "sdmc:/3ds-mcp/card-tag.txt",
              "sdmc:/luma/kit/journal.txt", "sdmc:/luma/mcp~1/key.bin"]
WIDE = {"/backup/luma/mcp/key.bin": b"k", "/3ds/ftpd/ftpd.cfg": b"c", "/3ds-mcp/card-tag.txt": b"t", "/cias/a.txt": b"a"}


@pytest.mark.parametrize("tool", ["n3ds_ls", "n3ds_get", "n3ds_hash", "n3ds_exists"])
@pytest.mark.parametrize("path", CLOSED_FTP)
async def test_t15_route_ftp_keeps_the_closed_places_closed(rigs, tool, path):
    with ModelFtpd({**FILES, **WIDE}) as fake:
        text = await rigs(fake.port).text(tool, path=path, route="ftp")
        assert text.startswith("REFUSED"), text
        assert fake.path_commands() == [] and "RETR" not in fake.verbs


async def test_t15_route_ftp_reads_outside_the_read_list_and_auto_does_not(rigs):
    with ModelFtpd({**FILES, **WIDE}) as fake:
        rig = rigs(fake.port)
        assert (await rig.text("n3ds_get", path="sdmc:/cias/a.txt", route="ftp")).startswith("OK")
        assert (await rig.text("n3ds_get", path="sdmc:/cias/a.txt")).startswith("REFUSED path_policy")


# ---- FULL-FTP-PLAN 4.1: what a reply holds ------------------------------------------------------------------------------------------
LONG_ID = "0123456789abcdef0123456789abcdef"


async def test_t15_ls_masks_a_32_digit_name_and_names_the_tree_call_when_cut(rigs):
    files = {f"/cias/f{i:03}": b"x" for i in range(501)}
    with ModelFtpd({**files, f"/3ds/{LONG_ID}.bin": b"x"}) as fake:
        rig = rigs(fake.port)
        text = await rig.text("n3ds_ls", path="sdmc:/3ds", route="ftp")
        assert LONG_ID not in text and MASK in text, text
        assert "n3ds_tree_get" in await rig.text("n3ds_ls", path="sdmc:/cias", route="ftp")


async def test_t15_no_preview_outside_the_read_list_or_from_gm9_out(rigs):
    with ModelFtpd({"/cias/a.txt": b"plain-words", "/gm9/out/a.txt": b"secret-words", "/luma/readme.txt": b"hello"}) as fake:
        rig = rigs(fake.port, read_paths=("sdmc:/luma", "sdmc:/gm9"))
        newly = await rig.text("n3ds_get", path="sdmc:/cias/a.txt", route="ftp")
        gm9 = await rig.text("n3ds_get", path="sdmc:/gm9/out/a.txt", route="ftp")
        listed = await rig.text("n3ds_get", path="sdmc:/luma/readme.txt", route="ftp")
        assert newly.startswith("OK") and "plain-words" not in newly and "preview" not in newly, newly
        assert gm9.startswith("OK") and "secret-words" not in gm9 and "preview" not in gm9, gm9
        assert '"preview": "hello"' in listed, listed


async def test_t15_get_names_the_tree_call_for_a_game_and_for_a_big_file(rigs):
    with ModelFtpd({"/3ds/big.bin": bytes(FTP_GET_CAP_BYTES + 1)}) as fake:
        rig = rigs(fake.port)
        assert "n3ds_tree_get" in await rig.text("n3ds_get", path="sdmc:/roms/game.nds", route="ftp")
        assert "n3ds_tree_get" in await rig.text("n3ds_get", path="sdmc:/3ds/big.bin", route="ftp")
