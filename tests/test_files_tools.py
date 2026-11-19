"""Lane F: the file tools through the real gate and registry (result classes, the latch, the budgets)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeLister, FakeVFileStub, build_sdfiles, open_run
from tests.server_helpers import CALIBRATED, Harness
from threeds_mcp.config import state_dir
from threeds_mcp.files import build_file_tools
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import TRANSFER_DEADLINE_S
from threeds_mcp.server.facade import ProcessInfo
from threeds_mcp.server.gate import ServerIdentity

pytestmark = pytest.mark.anyio

LOG = "sdmc:/3ds-mcp/testapp/boot.txt"


class Setup:
    def __init__(self) -> None:
        where = state_dir()
        self.stub = FakeVFileStub({LOG: b"build-id: X\n"})
        self.rig = make_rig(loaded(where, CALIBRATED))
        self.folder = open_run(self.rig, where / "runs" / "r1")
        self.lister = FakeLister({"/3ds-mcp": ["testapp"]})
        self.sd = build_sdfiles(self.rig, self.stub, lister=self.lister)
        self.specs = build_file_tools(self.rig.console, self.sd)
        registry, gate = assemble(self.rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                                  extra_specs=self.specs, directory=where)  # fmt: skip
        self.h = Harness(self.rig, registry, gate, registry.build_mcp())


@pytest.fixture
def s():
    setup = Setup()
    yield setup
    setup.stub.close()


def test_the_specs_are_console_tools_with_the_plan_budgets(s):
    by_name = {spec.name: spec for spec in s.specs}
    assert set(by_name) == {"n3ds_exists", "n3ds_get", "n3ds_put", "n3ds_rm", "n3ds_ls"}
    for spec in s.specs:
        assert spec.kind.value == "console" and not spec.is_read_only and not spec.needs_gdb  # M6b S3: the stock branch calls session.require_gdb()
    for name in ("n3ds_get", "n3ds_put"):
        budget = by_name[name].budget_for({})
        assert budget.deadline_s == TRANSFER_DEADLINE_S and budget.lease_required_s == TRANSFER_DEADLINE_S + 2


async def test_get_replies_ok_with_size_sha1_cap_and_keeps_the_file_in_the_run_folder(s):
    text = await s.h.text("n3ds_get", path=LOG)
    assert text.startswith("OK") and '"size": 12' in text and '"cap_bytes": 245760' in text
    saved = list((s.folder / "files").iterdir())
    assert len(saved) == 1 and saved[0].read_bytes() == b"build-id: X\n"
    assert s.rig.run.entries[-1]["tool"] == "n3ds_get"


async def test_get_outside_policy_is_refused_and_is_an_error(s):
    result = await s.h.call("n3ds_get", path="sdmc:/luma/config.ini")
    assert result.is_error and result.content[0].text.startswith("REFUSED path_policy")
    assert s.stub.log == []


async def test_get_of_a_missing_file_is_failed_not_unknown(s):
    text = await s.h.text("n3ds_get", path="sdmc:/3ds-mcp/none.txt")
    assert text.startswith("FAILED") and "does not exist" in text


async def test_exists_replies_a_flag(s):
    assert '"exists": true' in await s.h.text("n3ds_exists", path=LOG)
    assert '"exists": false' in await s.h.text("n3ds_exists", path="sdmc:/3ds-mcp/none")


async def test_put_copies_a_host_file_and_reports_backup_and_caps(s):
    source = s.folder / "payload.bin"  # put sources are an allowlist: the run folder or put_sources
    source.write_bytes(b"payload")
    s.stub.files["sdmc:/3ds-mcp/payload.bin"] = b"previous"
    text = await s.h.text("n3ds_put", local=str(source), path="sdmc:/3ds-mcp/payload.bin")
    assert text.startswith("OK") and '"created": false' in text and '"cap_bytes": 245760' in text
    assert s.stub.files["sdmc:/3ds-mcp/payload.bin"] == b"payload"
    assert [p.read_bytes() for p in (s.folder / "backups").iterdir()] == [b"previous"]


async def test_put_refuses_host_files_that_are_too_big_special_or_secret(s, tmp_path):
    big = s.folder / "big.bin"
    big.write_bytes(b"x" * 122881)
    text = await s.h.text("n3ds_put", local=str(big), path="sdmc:/3ds-mcp/big.bin")
    assert text.startswith("REFUSED") and "122880" in text
    assert (await s.h.text("n3ds_put", local=str(s.folder), path="sdmc:/3ds-mcp/d")).startswith("REFUSED")
    secret = Path.home() / ".ssh" / "id_x"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"k")
    assert (await s.h.text("n3ds_put", local=str(secret), path="sdmc:/3ds-mcp/k")).startswith("REFUSED")
    assert (await s.h.text("n3ds_put", local=str(s.folder / "missing"), path="sdmc:/3ds-mcp/m")).startswith("REFUSED")
    assert s.stub.log == []


async def test_an_interrupted_write_is_unknown_and_latches(s):
    source = s.folder / "p.bin"
    source.write_bytes(b"w" * 3000)
    s.stub.drop_after_pwrites = 2
    result = await s.h.call("n3ds_put", local=str(source), path="sdmc:/3ds-mcp/p.bin")
    text = result.content[0].text
    assert result.is_error and "UNKNOWN" in text and "interrupted" in text
    assert len(s.rig.guard.latch_calls) == 1  # the gate latched
    refused = await s.h.text("n3ds_get", path=LOG)
    assert refused.startswith("LATCH SET") and "REFUSED latch_set" in refused


async def test_emfile_is_recovered_and_the_reply_is_ok(s):
    await s.h.text("n3ds_get", path=LOG)
    s.stub.emfile_next_opens = 1
    assert (await s.h.text("n3ds_get", path=LOG)).startswith("OK")
    assert "EMFILE" in (s.folder / "bugs.txt").read_text()


async def test_rm_only_removes_what_put_created(s):
    source = s.folder / "p.bin"
    source.write_bytes(b"w")
    await s.h.text("n3ds_put", local=str(source), path="sdmc:/3ds-mcp/mine.bin")
    assert (await s.h.text("n3ds_rm", path=LOG)).startswith("REFUSED")
    assert (await s.h.text("n3ds_rm", path="sdmc:/3ds-mcp/mine.bin")).startswith("OK")
    assert "sdmc:/3ds-mcp/mine.bin" not in s.stub.files and LOG in s.stub.files


async def test_ls_needs_ftpd_to_be_the_running_app(s):
    assert (await s.h.text("n3ds_ls", path="sdmc:/3ds-mcp")).startswith("REFUSED")
    s.rig.gdb.process_list = [ProcessInfo(9, "ftpd")]
    text = await s.h.text("n3ds_ls", path="sdmc:/3ds-mcp")
    assert text.startswith("OK") and "testapp" in text
