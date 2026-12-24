"""KIT-JOIN2: the put seam over the link (``LinkHbFiles``: a small put and a bulk put) and the kit's ``put_file`` on top of it, against
the real console core (``fakeconsole``). Failure answers are driven through a ``FsOps`` stand-in."""

from __future__ import annotations

import hashlib
from types import SimpleNamespace

import pytest

from tests.link.test_h2_fixes import Policy
from tests.link.test_kit_over_link import rig, settled  # noqa: F401 - rig is a fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.files.tools import LinkFiles
from threeds_mcp.files import treejob
from threeds_mcp.files.treejob import TreeJobs
from threeds_mcp.install import hbput
from threeds_mcp.install.hbput import LinkHbFiles
from threeds_mcp.kit import transport_link as tl
from threeds_mcp.kit.transport_link import PUT_PATH, LinkKitFiles
from threeds_mcp.link import client as link
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.server import lastwrite
from threeds_mcp.server.linkrun import LinkRunner
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown

pytestmark = pytest.mark.anyio
DATA = b"hb-bytes" * 8
SHA = hashlib.sha256(DATA).hexdigest()
HB = f"/3ds-mcp/kit/hb/{SHA}.3dsx"
PLUGIN = f"/3ds-mcp/kit/plugins/{SHA}.3gx"
MOD = "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/dir/a.bin"
CODE = "/3ds-mcp/kit/mods/r1-0a1b2c3d/code.ips"
OK = link.ResultKind.OK


class Seat:
    """A gate session stand-in that records the effect marks."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.time_left_s = lambda: 100.0
        self.sent = False
        self.mark_effect_pending = lambda text, reason=None: self.events.append("mark")
        self.clear_effect_pending = lambda: self.events.append("clear")
        self.mark_state_sent = lambda: setattr(self, "sent", True)


def build(rig, tmp_path, *, jobs=None, **kw):  # noqa: ANN001, ANN003, ANN202
    files = LinkFiles(rig.runner, Policy(lambda: [], lambda: [], lambda: []))
    stage = tmp_path / "stage"
    stage.mkdir(exist_ok=True)
    return LinkHbFiles(files, jobs or TreeJobs(), stage_dir=lambda: stage, poll_s=0.01, **kw)


def kit_files(rig, tmp_path, **kw):  # noqa: ANN001, ANN003, ANN202
    put = build(rig, tmp_path, allowed=PUT_PATH, where="the kit's plugins/ and mods/ folders", tool="kit", **kw)
    return LinkKitFiles(rig.runner, put)


@pytest.fixture
def no_arm_bits(monkeypatch):  # noqa: ANN001, ANN201
    """The fake console's STATUS carries no ARM bytes, so the run is on a console without CAP_ARM (nothing is armed to release)."""
    monkeypatch.setattr(LinkRunner, "arm_carried", property(lambda self: False))
    monkeypatch.setattr(treejob, "tree_problems", lambda status: [])  # the fake's STATUS carries no battery or arm bytes (preflight's reading has its own tests)


# ---- step 0: the hb put seam, small ---------------------------------------------------------------------------------------------
async def test_a_small_put_lands_at_the_hash_name_and_marks_the_effect(rig, tmp_path):
    r, seat = rig(), Seat()
    await build(r, tmp_path).put(seat, HB, DATA)
    assert r.peek(HB).value == DATA
    assert seat.events == ["mark", "clear"]


async def test_a_small_put_notes_what_stood_at_the_name(rig, tmp_path, monkeypatch):
    """Brief UN-FC4, F1. Red when the seam writes no word, or a failed stat of the target stops the write."""
    r = rig()

    def word() -> str:
        return lastwrite.read(lastwrite.here())[lastwrite.FILE_SLOT]["before"]

    await build(r, tmp_path).put(Seat(), HB, DATA)
    assert word() == "no"
    await build(r, tmp_path).put(Seat(), HB, DATA)
    assert word() == "yes"
    real = FsOps.stat

    def stat(self, path, budget_s=None):  # noqa: ANN001, ANN202
        return settled(link.ResultKind.FAILED, "link_lost") if path == HB else real(self, path, budget_s)

    monkeypatch.setattr(FsOps, "stat", stat)
    seat = Seat()
    await build(r, tmp_path).put(seat, HB, DATA)
    assert word() == "unknown" and seat.events == ["mark", "clear"]


@pytest.mark.parametrize(("kind", "code", "cls"), [
    (link.ResultKind.FAILED, "io_error", Failed),
    (link.ResultKind.UNKNOWN, "link_lost", Unknown),
])
async def test_a_small_put_that_does_not_settle_ok_ends_in_its_class(rig, tmp_path, monkeypatch, kind, code, cls):
    r = rig()
    monkeypatch.setattr(FsOps, "write", lambda self, path, data, budget=None, *a, **k: settled(kind, code))
    with pytest.raises(cls):
        await build(r, tmp_path).put(Seat(), HB, DATA)


async def test_a_small_put_with_the_route_down_is_refused_with_nothing_sent(rig, tmp_path):
    r = rig(down=True)
    with pytest.raises(Refused):
        await build(r, tmp_path).put(Seat(), HB, DATA)
    assert r.opened == 0


async def test_a_small_put_with_no_link_key_is_refused(rig, tmp_path):
    r = rig(target=False)
    with pytest.raises(Refused) as caught:
        await build(r, tmp_path).put(Seat(), HB, DATA)
    assert caught.value.reason is Reason.LINK_NOT_PAIRED


# ---- step 0: the hb put seam, bulk ---------------------------------------------------------------------------------------------
async def test_a_file_over_the_cap_goes_as_one_bulk_job_after_the_armed_bits_are_released(rig, tmp_path, monkeypatch, no_arm_bits):
    r = rig()
    monkeypatch.setattr(hbput, "LINK_PUT_CAP_BYTES", len(DATA) - 1)
    order: list[str] = []
    real = hbput.release_link_armed_bits

    def release(lk, budget_s, **kw):  # noqa: ANN001, ANN003, ANN202
        order.append("release")
        return real(lk, budget_s, **kw)

    monkeypatch.setattr(hbput, "release_link_armed_bits", release)
    jobs = TreeJobs()
    seen = []
    real_start = jobs.start
    jobs.start = lambda job: (order.append("start"), seen.append(job), real_start(job))[-1]  # type: ignore[method-assign]
    seat = Seat()
    await build(r, tmp_path, jobs=jobs).put(seat, HB, DATA)
    assert order == ["release", "start"] and len(seen) == 1 and seen[0].snapshot()["state"] == "done"
    assert r.peek(HB).value == DATA
    assert list((tmp_path / "stage").iterdir()) == []  # the staged copy is removed


async def test_a_bulk_put_is_refused_while_another_folder_copy_runs(rig, tmp_path, monkeypatch):
    r = rig()
    monkeypatch.setattr(hbput, "LINK_PUT_CAP_BYTES", 1)
    busy = SimpleNamespace(running=lambda: SimpleNamespace(job_id="j1"))
    with pytest.raises(Refused) as caught:
        await build(r, tmp_path, jobs=busy).put(Seat(), HB, DATA)  # type: ignore[arg-type]
    assert caught.value.reason is Reason.BUSY and r.opened == 0


async def test_a_bulk_job_that_ends_unknown_or_failed_maps_to_its_class(rig, tmp_path, monkeypatch, no_arm_bits):
    r = rig()
    monkeypatch.setattr(hbput, "LINK_PUT_CAP_BYTES", 1)
    for state, cls in (("unknown", Unknown), ("failed", Failed)):
        jobs = TreeJobs()
        real_start = jobs.start

        def start(job, state=state, real_start=real_start):  # noqa: ANN001, ANN202
            real_start(job)
            job.snapshot = lambda: {"state": state, "message": "x"}  # type: ignore[method-assign]

        jobs.start = start  # type: ignore[method-assign]
        with pytest.raises(cls):
            await build(r, tmp_path, jobs=jobs).put(Seat(), HB, DATA)


# ---- step 1: the kit's put_file ------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("path", [
    "/3ds-mcp/kit/req-1.txt", "/3ds-mcp/kit/hb/" + SHA + ".3dsx", "/3ds-mcp/kit/plugins/x.3gx", "/3ds-mcp/kit/plugins/../req-1.txt",
    "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/../../req-1.txt", "/3ds-mcp/kit/mods/r1-0a1b2c3d/other.bin", "/luma/titles/x/code.ips",
    "/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/a b", "/3ds-mcp/kit/mods/r1-zz/code.ips", "",
])
async def test_put_file_refuses_any_other_name_before_any_send(rig, tmp_path, path):
    r = rig()
    with pytest.raises(Refused) as caught:
        await kit_files(r, tmp_path).put_file(Seat(), path, DATA)
    assert caught.value.reason is Reason.PATH_POLICY and r.opened == 0 and r.decides == []


@pytest.mark.parametrize("path", [PLUGIN, MOD, CODE])
async def test_put_file_writes_the_plugin_and_mod_names_with_the_effect_marked(rig, tmp_path, path):
    r, seat = rig(), Seat()
    await kit_files(r, tmp_path).put_file(seat, path, DATA)
    assert r.peek(path).value == DATA and seat.events == ["mark", "clear"]
    assert ("kit", True) in r.decides  # link only, under the kit's own route name


async def test_put_file_over_the_cap_takes_the_bulk_path_into_a_nested_mod_folder(rig, tmp_path, monkeypatch, no_arm_bits):
    r = rig()
    monkeypatch.setattr(hbput, "LINK_PUT_CAP_BYTES", len(DATA) - 1)
    jobs = TreeJobs()
    started = []
    real_start = jobs.start
    jobs.start = lambda job: (started.append(job.sd_folder), real_start(job))[-1]  # type: ignore[method-assign]
    await kit_files(r, tmp_path, jobs=jobs).put_file(Seat(), MOD, DATA)
    assert started == ["/3ds-mcp/kit/mods/r1-0a1b2c3d/romfs/dir"] and r.peek(MOD).value == DATA


async def test_put_file_with_the_route_down_is_refused_and_an_unsettled_write_is_unknown(rig, tmp_path, monkeypatch):
    down = rig(down=True)
    with pytest.raises(Refused):
        await kit_files(down, tmp_path).put_file(Seat(), PLUGIN, DATA)
    assert down.opened == 0
    up = rig()
    monkeypatch.setattr(FsOps, "write", lambda self, path, data, budget=None, *a, **k: settled(link.ResultKind.UNKNOWN, "link_lost"))
    with pytest.raises(Unknown):
        await kit_files(up, tmp_path).put_file(Seat(), PLUGIN, DATA)


async def test_put_file_without_a_put_seam_is_refused(rig):
    r = rig()
    with pytest.raises(Refused):
        await LinkKitFiles(r.runner).put_file(Seat(), PLUGIN, DATA)
    assert r.opened == 0


def test_the_name_wall_is_the_two_folders_only():
    assert PUT_PATH.fullmatch(PLUGIN) and PUT_PATH.fullmatch(MOD) and PUT_PATH.fullmatch(CODE)
    assert tl.INBOX == "/3ds-mcp/kit"
