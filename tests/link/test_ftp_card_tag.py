"""The card tag with two consoles (FULL-FTP-PLAN 4.6, T14): when a change over FTP is allowed, how the tag is written over the link,
and that a resumed download does not take another card, or another file of the same size, for the one it was copying."""

from __future__ import annotations

import asyncio
import re
from types import SimpleNamespace

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_read import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_ftp_routing import link_up, stock
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp import cli
from threeds_mcp.config import state_dir
from threeds_mcp.files import cardtag, ftpls
from threeds_mcp.files.ftpconn import Done, FtpConn
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.files.treetools import build_tree_tools
from threeds_mcp.link import client
from threeds_mcp.link.client import ResultKind

pytestmark = pytest.mark.anyio
TAG = cardtag.TAG_PATH


def two_consoles(rig: Rig, detection, tmp_path, other: str = "bbbb"):
    """Give ``rig`` two configured consoles, this Mac's tag for this one, another's for the other, and the link's answer."""
    mine, theirs = tmp_path / "mine", tmp_path / "theirs"
    mine.mkdir(), theirs.mkdir()
    (mine / cardtag.STORE_NAME).write_text("aaaa")
    (theirs / cardtag.STORE_NAME).write_text(other)
    rig.ftp._consoles, rig.ftp._tag_dir, rig.ftp._other_tag_dirs = lambda: 2, mine, lambda: [theirs]
    rig.table._detector = lambda: detection
    rig.table.refresh()


@pytest.mark.parametrize("card,detection,ok,word", [
    (b"aaaa", stock("unreachable"), True, ""),
    (None, stock("unreachable"), False, "no tag"),
    (b"bbbb", stock("unreachable"), False, "another console's"),
    (b"cccc", stock("unreachable"), False, "different tag"),
    (None, link_up(), True, ""),
    (b"aaaa", stock("bad_key"), False, "ftp_not_proven"),
])
async def test_t14_with_two_consoles_a_change_needs_a_fresh_link_answer_or_the_cards_tag(rigs, tmp_path, card, detection, ok, word):
    files = {"/3ds/a": b"x"} | ({TAG: card} if card else {})
    with ModelFtpd(files) as fake:
        rig = rigs(fake.port)
        two_consoles(rig, detection, tmp_path)
        text = await rig.text("n3ds_mkdir", path="sdmc:/3ds/n", route="ftp")
        assert text.startswith("OK") is ok and word in text, text
        assert ("/3ds/n" in fake.dirs) is ok
        assert "aaaa" not in text and "bbbb" not in text, text


def test_t14_each_connection_of_a_job_is_proven_again(rigs, tmp_path):
    with ModelFtpd({TAG: b"aaaa"}, swap_on_connect={2: {TAG: b"bbbb"}}) as fake:
        rig = rigs(fake.port)
        two_consoles(rig, stock("unreachable"), tmp_path)
        said = []
        for _ in range(2):
            opened = FtpConn.open("127.0.0.1", fake.port, login=None)
            assert isinstance(opened, Done)
            said.append(rig.ftp.prove(opened.value))
            opened.value.close()
        assert said[0] is None and "another console's" in said[1], said


@pytest.mark.parametrize("path", [f"sdmc:{TAG}", "sdmc:/3ds-mcp/CARD-TAG.TXT"])
async def test_t14_no_tool_writes_renames_or_deletes_the_tag(rigs, path):
    with ModelFtpd({TAG: b"aaaa"}) as fake:
        rig = rigs(fake.port)
        for tool, args in (("n3ds_rm", {"path": path}), ("n3ds_rename", {"source": path, "target": "sdmc:/3ds-mcp/x"})):
            text = await rig.text(tool, route="ftp", **args)
            assert text.startswith("REFUSED path_policy"), text
        assert rig.link_files.mac_refusal("write", path[5:], None) is not None
        assert not rig.link_files.policy.can_write(path[5:])
        assert fake.files == {TAG: b"aaaa"}


class Settled:
    def __init__(self, kind=ResultKind.OK):
        self.kind = kind


class Ops:
    def __init__(self):
        self.made, self.written = [], []

    def mkdir(self, path, budget_s):
        self.made.append(path)
        return Settled()

    def write(self, path, data, budget_s):
        self.written.append((path, bytes(data)))
        return Settled()


def test_t14_the_tag_is_written_over_the_link_once_and_only_with_two_consoles(tmp_path):
    consoles, ops = [1], Ops()
    writer = cardtag.LinkTagWriter(tmp_path, lambda: consoles[0])
    writer(ops, 5.0)
    assert ops.written == [] and cardtag.stored(tmp_path) is None
    consoles[0] = 2
    writer(ops, 5.0)
    writer(ops, 5.0)
    assert ops.written == [(TAG, cardtag.stored(tmp_path).encode())] and len(cardtag.stored(tmp_path)) == 32


@pytest.mark.parametrize("lost", ["mkdir", "write"])
async def test_an_unknown_from_the_tag_write_is_passed_on_and_the_write_gets_the_time_left(rigs, tmp_path, lost):
    clock, budgets = [100.0], []

    class Unsure(Ops):
        def mkdir(self, path, budget_s):
            budgets.append(budget_s)
            clock[0] += 3.0
            return Settled(ResultKind.UNKNOWN if lost == "mkdir" else ResultKind.OK)

        def write(self, path, data, budget_s):
            budgets.append(budget_s)
            return Settled(ResultKind.UNKNOWN)

    writer = cardtag.LinkTagWriter(tmp_path, lambda: 2)
    answer = writer(Unsure(), 5.0, lambda: clock[0])
    assert answer is not None and answer.kind is ResultKind.UNKNOWN and not writer.written
    assert budgets == ([5.0] if lost == "mkdir" else [5.0, 2.0])
    with ModelFtpd({}) as fake:
        rig = rigs(fake.port)
    rig.link_files.tag_writer = lambda ops, budget_s, now: client.Settled(ResultKind.UNKNOWN, "no_reconnect", "none", "no answer")
    change = rig.link_files.tagged(lambda lk, budget_s: client.Settled(ResultKind.OK, "ok", "console_reply"))
    settled = change(SimpleNamespace(clock=SimpleNamespace(now=lambda: 0.0)), 5.0)
    assert settled.kind is ResultKind.UNKNOWN and "tag write could not be proven" in settled.message


@pytest.mark.parametrize("typed,card,code", [("1", None, 0), ("7", None, 1), ("1", b"bbbb", 1)])
def test_t14_a_person_writes_the_tag_after_saying_which_console_answers(tmp_path, monkeypatch, capsys, typed, card, code):
    other = tmp_path / "other"
    other.mkdir()
    (other / cardtag.STORE_NAME).write_text("bbbb")
    with ModelFtpd({TAG: card} if card else {}) as fake:
        monkeypatch.setattr(ftpls, "FTPD_PORT", fake.port)
        monkeypatch.setattr(cli, "resolve_host", lambda override, console_id=None: "127.0.0.1")
        monkeypatch.setattr(cli, "console_state_dir", lambda console_id: other if console_id == "n2" else tmp_path / "mine")
        monkeypatch.setattr(cli.consoles, "configured_ids", lambda: ["n1", "n2"])
        args = cli._build_parser().parse_args(["ftp-tag", "--console", "n1"])
        args.host = None
        assert cli._ftp_tag(args, isatty=lambda fd: True, ask=lambda prompt: typed) == code
        kept = cardtag.stored(tmp_path / "mine")
        assert (fake.files.get(TAG) == (kept or "").encode()) is (code == 0)
        if code == 1 and card is None:
            assert fake.connections == 0  # the wrong number: nothing is sent
    said = capsys.readouterr()
    assert "127.0.0.1" not in said.out + said.err and (kept is None or kept not in said.out + said.err)


def test_t14_without_a_terminal_no_tag_is_written():
    assert cli._ftp_tag(cli._build_parser().parse_args(["ftp-tag"]), isatty=lambda fd: False, ask=None) == 2


# ---- what a resumed download trusts -------------------------------------------------------------------------------------------------
def copier(rigs, fake, target):
    """A rig with ``n3ds_tree_get``, and a function that copies ``sdmc:/data`` to ``target`` and returns the job's last status."""
    jobs = TreeJobs()

    def specs(rig: Rig):
        return build_tree_tools(rig.link_files, rig.rig.console, jobs=jobs, ftp=rig.ftp, records=state_dir(), latched=lambda: None,
                                on_unknown=lambda reason: None)

    rig = rigs(fake.port, extra=specs)

    async def copy() -> str:
        text = await rig.text("n3ds_tree_get", path="sdmc:/data", local=str(target))
        assert text.startswith("OK"), text
        for _ in range(500):
            if jobs.running() is None:
                break
            await asyncio.sleep(0.01)
        return await rig.text("n3ds_job_status", job_id=re.search(r"copy (\S+) to", text)[1])

    return copy


@pytest.mark.parametrize("change", ["nothing", "same size, written later", "another card"])
async def test_a_second_copy_reads_again_what_is_not_the_same_file_on_the_same_card(rigs, tmp_path, change):
    big = b"o" * (5 * 1024 * 1024)  # over the size that is always read again
    with ModelFtpd({"/data/big.nds": big, "/data/z.txt": b"z", TAG: b"aaaa"}, fail_at=[("RETR", 550, "z.txt")]) as fake:
        copy = copier(rigs, fake, tmp_path / "got")
        got = await copy()
        assert '"files_done": 1' in got and '"state": "done"' not in got, got  # unfinished: the done list is kept
        first = sum("big.nds" in c for c in fake.commands if c.startswith("RETR"))
        new = big if change == "nothing" else b"n" * len(big)
        fake.files["/data/big.nds"] = new
        if change == "same size, written later":
            fake.mtimes["/data/big.nds"] = "20261229130000"
        if change == "another card":
            fake.files[TAG] = b"bbbb"
        got = await copy()
        assert '"state": "done"' in got, got
        # a download only makes new files, so a file that is not the same one any more gets its own name beside the first copy
        assert sorted(p.read_bytes()[:1] for p in (tmp_path / "got").glob("big*")) == ([b"o"] if change == "nothing" else [b"n", b"o"]), got
        assert sum("big.nds" in c for c in fake.commands if c.startswith("RETR")) - first == (change != "nothing")


@pytest.mark.parametrize("change", ["same size, written later", "another card"])
async def test_a_resume_inside_a_job_does_not_join_two_files(rigs, tmp_path, change):
    big, new = b"o" * (5 * 1024 * 1024), b"n" * (5 * 1024 * 1024)
    seen: list[str] = []

    def on_command(verb: str, arg: str) -> None:
        if verb == "RETR" and "big.nds" in arg:
            seen.append(arg)
        elif seen and verb == "USER" or seen and verb == "FEAT":  # the job is connecting again after the cut
            fake.files["/data/big.nds"] = new
            if change == "another card":
                fake.files[TAG] = b"bbbb"
            else:
                fake.mtimes["/data/big.nds"] = "20261229130000"

    with ModelFtpd({"/data/big.nds": big, TAG: b"aaaa"}, cut_at=("RETR", "drop", "big.nds"),
                   on_command=on_command) as fake:
        got = await copier(rigs, fake, tmp_path / "got")()
    if change == "another card":
        assert '"code": "other_card"' in got and not (tmp_path / "got" / "big.nds").exists(), got
    else:
        assert '"state": "done"' in got and (tmp_path / "got" / "big.nds").read_bytes() == new, got
