"""``n3ds_tree_put`` over FTP through the real gate and the real job (FULL-FTP-PLAN 4.5, 4.8; T16, T18, T19 power), against the loopback
model of ftpd; the link, where a test has one, is a scripted console that only answers STATUS. The link road's new words are in
``test_ftp_tree_put_link.py``."""

from __future__ import annotations

import dataclasses
import time

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_read import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import KEY, anyio_backend, det, make  # noqa: F401 - fixtures
from tests.link.scripted import status_payload
from threeds_mcp.files import ftpconn, treetools
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.files.treetools import build_tree_tools
from threeds_mcp.link import client as link
from threeds_mcp.link import frames
from threeds_mcp.server import lastwrite
from threeds_mcp.unattended import positions as pos

pytestmark = pytest.mark.anyio
NO_BATTERY = "battery not checked, connect the charger"


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(ftpconn, "IDLE_S", 5.0, raising=False)


class Jobs(TreeJobs):
    """The registry, with a hook that runs between the tool's scan and the job's first step."""

    before = staticmethod(lambda: None)

    def start(self, job):
        self.before()
        super().start(job)


@pytest.fixture
def jobs():
    return Jobs()


@pytest.fixture
def src(tmp_path):
    folder = tmp_path / "src"
    folder.mkdir()
    return folder


@pytest.fixture
def tree_rig(rigs, jobs, src):  # noqa: F811
    def build(port: int, **kw) -> Rig:
        def specs(rig: Rig):
            return build_tree_tools(rig.link_files, rig.rig.console, jobs=jobs, ftp=rig.ftp, records=rig.folder,
                                    put_sources=lambda: [str(src.parent)], latched=lambda: None, on_unknown=lambda reason: None)
        return rigs(port, extra=specs, **kw)

    return build


def finished(jobs: Jobs) -> dict:
    job = jobs.get(None)
    assert job is not None
    until = time.monotonic() + 30
    while job.active and time.monotonic() < until:
        time.sleep(0.01)
    return job.snapshot()


def write(src, **files) -> None:
    for name, data in files.items():
        (src / name.replace("_", ".", 1)).write_bytes(data)


async def test_t16_a_folder_with_a_save_and_the_tag_sends_one_file_and_counts_both_in_the_first_line(tree_rig, jobs, src):
    write(src, app_bin=b"a" * 100, game_sav=b"s", **{"card-tag_txt": b"t"})
    with ModelFtpd({}, dirs={"/3ds-mcp"}) as fake:
        text = await tree_rig(fake.port).text("n3ds_tree_put", local=str(src), path="/3ds-mcp")
        assert text.startswith("OK") and '"route": "ftp"' in text and NO_BATTERY in text, text
        end = finished(jobs)
        assert end["state"] == "done" and fake.files == {"/3ds-mcp/app.bin": b"a" * 100}, (end, fake.files)
        first = end["message"].split("\n")[0]
        assert first.startswith(NO_BATTERY) and "1 saves were not sent" in first and "1 files were not sent" in first, first


async def test_one_file_goes_into_the_folder_named_and_a_new_folder_is_made(tree_rig, jobs, src):
    write(src, one_bin=b"1" * 10, other_bin=b"2")
    with ModelFtpd({}) as fake:
        text = await tree_rig(fake.port).text("n3ds_tree_put", local=str(src / "one.bin"), path="/roms/new", route="ftp")
        assert text.startswith("OK"), text
        assert finished(jobs)["state"] == "done" and fake.files == {"/roms/new/one.bin": b"1" * 10}


@pytest.mark.parametrize("replace,path,state,card", [
    (None, "/3ds/x", "failed", b"old!!"),  # the default is "no": nothing at all is sent
    ("yes", "/3ds/x", "done", b"new"),
    ("yes", "/roms", "failed", b"old!!"),  # outside the two folders a put only adds: the file is left out and counted
])
async def test_replace_is_no_by_default_and_acts_only_where_a_replace_is_allowed(tree_rig, jobs, src, replace, path, state, card):
    write(src, a_bin=b"new")
    with ModelFtpd({f"{path}/a.bin": b"old!!"}) as fake:
        kw = {} if replace is None else {"replace": replace}
        await tree_rig(fake.port).text("n3ds_tree_put", local=str(src), path=path, **kw)
        end = finished(jobs)
        assert end["state"] == state and fake.files[f"{path}/a.bin"] == card, end
        assert ("1 files were not sent" in end["message"]) == (path == "/roms"), end


@pytest.mark.parametrize("args,word", [
    ({"path": "/luma/payloads"}, "path_policy"),
    ({"path": "/3ds/x", "route": "stock"}, "no stock route"),
    ({"path": "/3ds/x", "replace": "maybe"}, "bad_argument"),
    ({"path": "/3ds/x", "verify": "length"}, "bad_argument"),
])
async def test_tree_put_refuses_before_the_card_is_looked_at(tree_rig, jobs, src, args, word):
    write(src, a_bin=b"a")
    with ModelFtpd({}) as fake:
        text = await tree_rig(fake.port).text("n3ds_tree_put", local=str(src), **args)
        assert text.startswith("REFUSED") and word in text, text
        assert fake.verbs == [] and jobs.get(None) is None


async def test_a_file_the_card_cannot_hold_is_refused_before_the_start(tree_rig, jobs, src, monkeypatch):
    monkeypatch.setattr(treetools, "FTP_FILE_MAX", 9)
    write(src, a_bin=b"a" * 10)
    with ModelFtpd({}) as fake:
        text = await tree_rig(fake.port).text("n3ds_tree_put", local=str(src), path="/3ds/x")
        assert text.startswith("REFUSED") and "4 GiB" in text and fake.verbs == [], text


async def test_t18_a_change_without_the_guard_sends_nothing(tree_rig, jobs, src):
    write(src, a_bin=b"a")
    with ModelFtpd({}) as fake:
        rig = tree_rig(fake.port)
        rig.h.rig.guard.reachable = False
        for tool, args in (("n3ds_tree_put", {"local": str(src), "path": "/3ds/x"}),
                           ("n3ds_put", {"local": str(src / "a.bin"), "path": "/3ds/x/a.bin"})):
            text = await rig.text(tool, route="ftp", **args)
            assert text.startswith("REFUSED") and "guard" in text, text
        assert fake.commands == [] and jobs.get(None) is None


@pytest.mark.parametrize("battery,charging,refusal", [(30, 0, "battery_low"), (80, 0, None)])
async def test_t19_the_battery_rule_applies_to_an_ftp_copy_when_the_link_answers(tree_rig, jobs, src, make, battery, charging, refusal):  # noqa: F811
    tail = {"battery_pct": battery, "charging": charging, "input_arm": 0, "debugger_arm": 0}

    def scenario(conn):
        conn.serve({frames.T_STATUS: lambda c, f: c.ok(status_payload(tail=tail)),
                    frames.T_GRANT_LIST: lambda c, f: c.ok(bytes([0]))})

    write(src, a_bin=b"a")
    with ModelFtpd({}) as fake:
        console = make(scenario)
        rig = tree_rig(fake.port, detection=det())
        rig.runner._target = lambda: link.LinkTarget("127.0.0.1", KEY, console.port)
        text = await rig.text("n3ds_tree_put", local=str(src), path="/3ds/x", route="ftp")
        if refusal:
            assert text.startswith("REFUSED battery_low") and refusal in text and "link_error" not in text, text
            assert fake.verbs == [] and jobs.get(None) is None, text
        else:
            assert text.startswith("OK") and NO_BATTERY not in text, text
            assert finished(jobs)["state"] == "done" and fake.files == {"/3ds/x/a.bin": b"a"}


async def test_auto_with_no_link_and_no_ftpd_answers_as_the_link_did(tree_rig, jobs, src):
    write(src, a_bin=b"a")
    with ModelFtpd({}) as fake:
        port = fake.port
    text = await tree_rig(port).text("n3ds_tree_put", local=str(src), path="/3ds/x")
    assert text.startswith("REFUSED") and "ftp_unreachable" not in text and jobs.get(None) is None, text


async def test_a_source_that_changes_after_the_scan_ends_the_job_with_nothing_on_the_card(tree_rig, jobs, src):
    write(src, a_bin=b"a")
    jobs.before = lambda: (src / "a.bin").write_bytes(b"longer now")
    with ModelFtpd({}) as fake:
        await tree_rig(fake.port).text("n3ds_tree_put", local=str(src), path="/3ds/x")
        end = finished(jobs)
        assert (end["state"], end["code"]) == ("failed", "source_changed") and "STOR" not in fake.verbs, end


async def test_an_app_push_that_opens_after_the_call_pauses_the_job(tree_rig, jobs, src):
    write(src, a_bin=b"a")
    with ModelFtpd({}) as fake:
        rig = tree_rig(fake.port)
        jobs.before = lambda: setattr(rig.look, "_pushing", lambda: True)
        await rig.text("n3ds_tree_put", local=str(src), path="/3ds/x")
        end = finished(jobs)
        assert (end["state"], end["code"]) == ("paused", "push_open") and "STOR" not in fake.verbs, end


async def test_a_lost_answer_to_mkdir_is_found_out_and_the_copy_goes_on(tree_rig, jobs, src):
    write(src, a_bin=b"a")
    with ModelFtpd({}, cut_at=("MKD", "after")) as fake:
        await tree_rig(fake.port).text("n3ds_tree_put", local=str(src), path="/3ds/x")
        end = finished(jobs)
        assert end["state"] == "done" and fake.files == {"/3ds/x/a.bin": b"a"}, end


async def test_an_upload_and_a_put_over_ftp_ask_the_change_files_switch(tree_rig, jobs, src):
    write(src, a_bin=b"a")
    pos.save(dataclasses.replace(pos.Positions(), levels={**dict.fromkeys(pos.SWITCHES, pos.ON), "change": pos.OFF}))
    with ModelFtpd({}) as fake:
        rig = tree_rig(fake.port)
        for tool, local, path in (("n3ds_tree_put", src, "/3ds/x"), ("n3ds_put", src / "a.bin", "/3ds/x/a.bin")):
            text = await rig.text(tool, local=str(local), path=path, route="ftp")
            assert text.startswith("REFUSED switched_off"), text
        assert fake.verbs == [] and jobs.get(None) is None


async def test_a_folder_copy_notes_that_no_check_can_look_for_it_and_stops_when_the_note_cannot_be_kept(tree_rig, jobs, src, monkeypatch):
    """Red when the job writes no note: an older write's note would then clear this copy's UNKNOWN latch."""
    write(src, a_bin=b"a")
    with ModelFtpd({}) as fake:
        rig = tree_rig(fake.port)
        lastwrite.note_put(lastwrite.here(), "/3ds/x/old.bin", "0" * 64, 1)
        await rig.text("n3ds_tree_put", local=str(src), path="/3ds/x")
        assert finished(jobs)["state"] == "done"
        note = lastwrite.read(lastwrite.here())[lastwrite.FILE_SLOT]
        assert (note["what"], note["why"]) == (lastwrite.UNKNOWN_WRITE, "a folder copy over FTP"), note

        def full(*args: object) -> None:
            raise OSError(28, "full")

        monkeypatch.setattr(lastwrite, "note_unknown", full)
        await rig.text("n3ds_tree_put", local=str(src), path="/3ds/y")
        end = finished(jobs)
        assert end["state"] == "failed" and "note of the last write" in end["message"] and "/3ds/y/a.bin" not in fake.files, end
