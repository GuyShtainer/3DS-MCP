"""Lane E (Phase 2): read_chunk, stat_size, the save copy (logic over an in-memory card, I/O over the vFile stub), rehash,
and the n3ds_save_copy tool through the real gate."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeVFileStub, build_sdfiles, open_run
from tests.fakes.manifests import FakeManifests
from tests.server_helpers import CALIBRATED, Harness
from threeds_mcp.config import state_dir
from threeds_mcp.files.savecopy import FOLDER_NAME, REHASH_LIMIT_BYTES, deadline_s, manifest_paths, rehash, save_copy
from threeds_mcp.files.service import FilesFailed
from threeds_mcp.files.tools import build_save_copy_tool
from threeds_mcp.server.app import assemble
from threeds_mcp.server.deadlines import TRANSFER_DEADLINE_S
from threeds_mcp.server.facade import Manifest, ProcessInfo
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Reason, Refused

pytestmark = pytest.mark.anyio

CAP = 245760  # the calibrated default: 30 s x 8192 B/s
SAVE = "sdmc:/3ds-mcp/saveapp/a.sav"
OPT = "sdmc:/3ds-mcp/saveapp/b.sav"
BAK = "sdmc:/3ds-mcp/saveapp/settings.ini"
MIB = 1024 * 1024


def sha(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()  # noqa: S324


def blob(size: int, seed: int = 7) -> bytes:
    out = bytearray(size)
    state = seed
    for i in range(size):
        state = (state * 1103515245 + 12345) & 0x7FFFFFFF
        out[i] = state >> 16 & 0xFF
    return bytes(out)


@dataclass(frozen=True)
class Spec:
    """A manifest as the copy sees it (the facade's fields plus the lane E ones, which the wiring adds there)."""

    saves: tuple[str, ...] = (SAVE,)
    optional_saves: tuple[str, ...] = ()
    backup: tuple[str, ...] = ()
    save_copy_kib: int = 2048


class Mem:
    """An in-memory card with the three calls the copy uses; every call is logged."""

    def __init__(self, files: dict[str, bytes], *, stat_lie: dict[str, int] | None = None, short_after: int | None = None):
        self.files, self.stat_lie, self.short_after = dict(files), stat_lie or {}, short_after
        self.log: list[tuple] = []

    async def exists_many(self, paths):
        self.log.append(("exists_many", tuple(paths)))
        return [p in self.files for p in paths]

    async def stat_size(self, path):
        self.log.append(("stat", path))
        if path not in self.files:
            return None
        return self.stat_lie.get(path, len(self.files[path]))

    async def read_chunk(self, path, offset, count):
        self.log.append(("read", path, offset, count))
        data = self.files[path][offset : offset + count]
        if self.short_after is not None and offset >= self.short_after:
            return b""
        return data

    def reads(self):
        return [e for e in self.log if e[0] == "read"]


# ---------------------------------------------------------------- the copy over an in-memory card
async def test_a_one_mib_save_is_copied_in_five_transfers(tmp_path):
    data = blob(MIB)
    card = Mem({SAVE: data})
    result = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert len(card.reads()) == 5 == math.ceil(MIB / CAP)
    assert all(count <= CAP for _, _, _, count in card.reads())
    (entry,) = result.files
    assert entry.status == "copied" and entry.length == MIB == entry.stat_size and entry.sha1 == sha(data)
    assert result.total_bytes == MIB
    assert (result.folder / "00-a.sav").read_bytes() == data and result.folder.parent == tmp_path / FOLDER_NAME and result.folder.name.startswith("001-")


async def test_the_sha1_is_stable_across_two_copies(tmp_path):
    card = Mem({SAVE: blob(MIB)})
    first = await save_copy(card, Spec(), tmp_path / "one", cap_bytes=CAP)
    second = await save_copy(card, Spec(), tmp_path / "two", cap_bytes=CAP)
    assert first.files == second.files


async def test_a_small_save_is_one_transfer(tmp_path):
    card = Mem({SAVE: b"x" * 100})
    result = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert len(card.reads()) == 1 and result.files[0].length == 100


async def test_an_empty_save_copies_as_zero_bytes(tmp_path):
    card = Mem({SAVE: b""})
    result = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert result.files[0].length == 0 and result.files[0].sha1 == sha(b"")


async def test_a_save_that_is_an_exact_multiple_of_the_cap_still_ends(tmp_path):
    data = blob(2 * 4096)
    card = Mem({SAVE: data})
    result = await save_copy(card, Spec(), tmp_path, cap_bytes=4096)
    assert result.files[0].length == 2 * 4096 and result.files[0].sha1 == sha(data)
    assert [r[2] for r in card.reads()] == [0, 4096, 8192]  # the last read proves the end


async def test_saves_optional_saves_and_backup_are_all_copied_in_order(tmp_path):
    card = Mem({SAVE: b"s", OPT: b"oo", BAK: b"bbb"})
    result = await save_copy(card, Spec(optional_saves=(OPT,), backup=(BAK,)), tmp_path, cap_bytes=CAP)
    assert [f.path for f in result.files] == [SAVE, BAK, OPT]
    assert [f.length for f in result.files] == [1, 3, 2] and result.total_bytes == 6
    assert sorted(p.name for p in result.folder.iterdir()) == ["00-a.sav", "01-settings.ini", "02-b.sav", "copy.json"]


async def test_nothing_else_is_touched(tmp_path):
    card = Mem({SAVE: b"s", "sdmc:/3ds-mcp/saveapp/other.dat": b"zz"})
    await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert {e[1] for e in card.reads()} == {SAVE}
    assert all("other.dat" not in str(e) for e in card.log)


async def test_a_missing_required_save_is_refused_before_any_read(tmp_path):
    card = Mem({})
    with pytest.raises(Refused, match="SAVE_MISSING.*a.sav"):
        await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert card.reads() == [] and not any(e[0] == "stat" for e in card.log)
    assert not (tmp_path / FOLDER_NAME).exists()


async def test_a_missing_backup_file_is_refused_like_a_save(tmp_path):
    card = Mem({SAVE: b"s"})
    with pytest.raises(Refused, match="SAVE_MISSING.*settings.ini"):
        await save_copy(card, Spec(backup=(BAK,)), tmp_path, cap_bytes=CAP)
    assert card.reads() == []


async def test_a_missing_required_save_wins_even_when_the_others_exist(tmp_path):
    card = Mem({SAVE: b"s", OPT: b"o"})
    with pytest.raises(Refused, match="SAVE_MISSING"):
        await save_copy(card, Spec(optional_saves=(OPT,), backup=(BAK,)), tmp_path, cap_bytes=CAP)
    assert card.reads() == []


async def test_a_missing_optional_save_is_recorded_not_refused(tmp_path):
    card = Mem({SAVE: b"s"})
    result = await save_copy(card, Spec(optional_saves=(OPT,)), tmp_path, cap_bytes=CAP)
    missing = [f for f in result.files if f.status == "missing_optional"]
    assert missing == [type(missing[0])(OPT, "missing_optional", None, 0, None)]
    assert not (result.folder / "01-b.sav").exists() and result.total_bytes == 1


async def test_all_optional_and_all_missing_is_an_empty_but_recorded_copy(tmp_path):
    card = Mem({})
    result = await save_copy(card, Spec(saves=(), optional_saves=(OPT,)), tmp_path, cap_bytes=CAP)
    assert [f.status for f in result.files] == ["missing_optional"] and result.total_bytes == 0


async def test_a_manifest_with_no_paths_copies_nothing(tmp_path):
    card = Mem({})
    result = await save_copy(card, Spec(saves=(), save_copy_kib=0), tmp_path, cap_bytes=CAP)
    assert result.files == () and result.total_bytes == 0 and card.log == []


async def test_a_short_read_is_save_copy_short_and_leaves_no_file(tmp_path):
    card = Mem({SAVE: blob(MIB)}, short_after=CAP)  # the console stops answering after the first chunk
    with pytest.raises(FilesFailed, match="SAVE_COPY_SHORT") as caught:
        await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert caught.value.reason is getattr(Reason, "SAVE_COPY_SHORT", Reason.BAD_ARGUMENT)
    assert list((tmp_path / FOLDER_NAME).iterdir()) == []  # the new folder was removed


async def test_a_stat_size_larger_than_the_file_is_save_copy_short(tmp_path):
    card = Mem({SAVE: b"x" * 100}, stat_lie={SAVE: 101})
    with pytest.raises(FilesFailed, match="SAVE_COPY_SHORT.*100 bytes.*stat size is 101"):
        await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)


async def test_a_file_longer_than_its_stat_size_is_also_a_stop(tmp_path):
    card = Mem({SAVE: b"x" * 100}, stat_lie={SAVE: 99})
    with pytest.raises(FilesFailed, match="SAVE_COPY_SHORT"):
        await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)


async def test_the_second_file_failing_stops_the_copy(tmp_path):
    card = Mem({SAVE: b"s", BAK: b"b" * 10}, stat_lie={BAK: 11})
    with pytest.raises(FilesFailed, match="SAVE_COPY_SHORT.*settings.ini"):
        await save_copy(card, Spec(backup=(BAK,)), tmp_path, cap_bytes=CAP)


async def test_over_the_bound_by_stat_is_refused_before_any_read(tmp_path):
    card = Mem({SAVE: blob(MIB)})
    with pytest.raises(FilesFailed, match="SAVE_TOO_LARGE"):
        await save_copy(card, Spec(save_copy_kib=1023), tmp_path, cap_bytes=CAP)
    assert card.reads() == []


async def test_exactly_the_bound_is_allowed(tmp_path):
    card = Mem({SAVE: blob(MIB)})
    result = await save_copy(card, Spec(save_copy_kib=1024), tmp_path, cap_bytes=CAP)
    assert result.total_bytes == MIB and len(card.reads()) == 5


async def test_the_bound_counts_every_file_in_total(tmp_path):
    card = Mem({SAVE: b"a" * 600, BAK: b"b" * 600})
    spec = Spec(backup=(BAK,), save_copy_kib=1)
    with pytest.raises(FilesFailed, match="SAVE_TOO_LARGE"):
        await save_copy(card, spec, tmp_path, cap_bytes=CAP)


async def test_a_file_that_grows_past_the_bound_while_copying_stops(tmp_path):
    big = blob(3000)
    card = Mem({SAVE: big}, stat_lie={SAVE: 500})  # stat said 500, the file is 3000, the bound is 1 KiB
    with pytest.raises(FilesFailed, match="SAVE_TOO_LARGE"):
        await save_copy(card, Spec(save_copy_kib=1), tmp_path, cap_bytes=700)
    assert max(count for *_, count in card.reads()) <= 700


async def test_no_save_copy_kib_is_refused_not_unbounded(tmp_path):
    card = Mem({SAVE: b"s"})
    with pytest.raises(Refused, match="save_copy_kib"):
        await save_copy(card, Spec(save_copy_kib=0), tmp_path, cap_bytes=CAP)
    assert card.log == []


async def test_a_path_that_vanishes_between_exists_and_stat_fails(tmp_path):
    class Vanishing(Mem):
        async def stat_size(self, path):
            return None

    with pytest.raises(FilesFailed, match="vanished"):
        await save_copy(Vanishing({SAVE: b"s"}), Spec(), tmp_path, cap_bytes=CAP)


async def test_more_than_sixteen_paths_are_checked_in_batches(tmp_path):
    paths = tuple(f"sdmc:/3ds-mcp/saveapp/f{i:02d}.sav" for i in range(20))
    card = Mem({p: b"z" for p in paths})
    result = await save_copy(card, Spec(saves=paths), tmp_path, cap_bytes=CAP)
    batches = [e for e in card.log if e[0] == "exists_many"]
    assert [len(b[1]) for b in batches] == [16, 4] and len(result.files) == 20


async def test_a_facade_manifest_without_the_new_fields_copies_its_saves_but_needs_a_bound(tmp_path):
    plain = Manifest("x", "000400000F3DE799", "X", saves=(SAVE,))
    assert manifest_paths(plain) == ([SAVE], [])
    with pytest.raises(Refused, match="save_copy_kib"):
        await save_copy(Mem({SAVE: b"s"}), plain, tmp_path, cap_bytes=CAP)


def test_the_deadline_is_transfers_times_30_plus_10_per_file():
    assert deadline_s(MIB, CAP, 1) == 5 * TRANSFER_DEADLINE_S + 10
    assert deadline_s(1, CAP, 3) == 30 + 30
    assert deadline_s(0, CAP, 0) == 30  # at least one transfer: a 0 s deadline killed the tool (found by the stdio test)


# ---------------------------------------------------------------- rehash
async def test_rehash_returns_sha1_and_length_and_none_for_missing(tmp_path):
    data = blob(MIB // 2)
    card = Mem({SAVE: data})
    result = await rehash(card, [SAVE, BAK], cap_bytes=CAP)
    assert result == {SAVE: (sha(data), len(data)), BAK: None}


async def test_rehash_matches_the_copy(tmp_path):
    card = Mem({SAVE: blob(MIB)})
    copied = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    again = await rehash(card, [SAVE], cap_bytes=CAP)
    assert again[SAVE] == (copied.files[0].sha1, copied.files[0].length)


async def test_rehash_sees_a_changed_file(tmp_path):
    card = Mem({SAVE: b"before"})
    first = await rehash(card, [SAVE], cap_bytes=CAP)
    card.files[SAVE] = b"after!"
    assert (await rehash(card, [SAVE], cap_bytes=CAP))[SAVE] != first[SAVE]


async def test_rehash_of_a_short_read_fails_like_the_copy():
    card = Mem({SAVE: b"x" * 100}, stat_lie={SAVE: 120})
    with pytest.raises(FilesFailed, match="SAVE_COPY_SHORT"):
        await rehash(card, [SAVE], cap_bytes=CAP)


async def test_rehash_of_nothing_is_empty():
    assert await rehash(Mem({}), [], cap_bytes=CAP) == {}


def test_the_rehash_limit_is_the_schemas_largest_copy():
    assert REHASH_LIMIT_BYTES == 64 * 1024 * 1024


# ---------------------------------------------------------------- the real service over the vFile stub
class Env:
    def __init__(self, tmp_path: Path, files: dict[str, bytes]) -> None:
        self.stub = FakeVFileStub(files)
        self.stub.dirs.add("sdmc:/3ds-mcp/saveapp")
        self.rig = make_rig(loaded(tmp_path / "cal", ""))
        self.folder = open_run(self.rig, tmp_path / "run")
        self.sd = build_sdfiles(self.rig, self.stub)

    def opens(self) -> int:
        return len(self.stub.opens())


@pytest.fixture
def env(tmp_path):
    made = []

    def make(files):
        e = Env(tmp_path, files)
        made.append(e)
        return e

    yield make
    for e in made:
        e.stub.close()


async def test_read_chunk_returns_the_requested_range(env):
    data = blob(5000)
    e = env({SAVE: data})
    assert await e.sd.read_chunk(SAVE, 0, 1000) == data[:1000]
    assert await e.sd.read_chunk(SAVE, 1234, 2000) == data[1234:3234]
    assert e.stub.violations == []


async def test_read_chunk_past_the_end_is_short_then_empty(env):
    e = env({SAVE: b"0123456789"})
    assert await e.sd.read_chunk(SAVE, 6, 100) == b"6789"
    assert await e.sd.read_chunk(SAVE, 10, 100) == b""
    assert await e.sd.read_chunk(SAVE, 99, 100) == b""


async def test_read_chunk_is_one_open_per_call(env):
    e = env({SAVE: blob(3000)})
    await e.sd.read_chunk(SAVE, 0, 3000)
    assert e.opens() == 1


async def test_read_chunk_over_the_cap_is_refused_with_nothing_sent(env):
    e = env({SAVE: b"x"})
    with pytest.raises(Refused, match="transfer cap"):
        await e.sd.read_chunk(SAVE, 0, e.sd.cap_bytes + 1)
    assert e.stub.log == []


@pytest.mark.parametrize("offset,count", [(-1, 10), (0, -1)])
async def test_read_chunk_refuses_negative_arguments(env, offset, count):
    e = env({SAVE: b"x"})
    with pytest.raises(Refused, match="non-negative"):
        await e.sd.read_chunk(SAVE, offset, count)
    assert e.stub.log == []


async def test_read_chunk_outside_the_read_policy_is_refused(env):
    e = env({"sdmc:/luma/config.ini": b"secret"})
    with pytest.raises(Refused):
        await e.sd.read_chunk("sdmc:/luma/config.ini", 0, 10)
    assert e.stub.log == []


async def test_read_chunk_of_a_missing_file_raises_file_not_found(env):
    e = env({})
    e.stub.files["sdmc:/3ds-mcp/saveapp/gone"] = b""
    del e.stub.files["sdmc:/3ds-mcp/saveapp/gone"]
    with pytest.raises(FileNotFoundError):
        await e.sd.read_chunk("sdmc:/3ds-mcp/saveapp/gone", 0, 10)


async def test_stat_size_reports_the_size_or_none(env):
    e = env({SAVE: blob(777)})
    assert await e.sd.stat_size(SAVE) == 777
    assert await e.sd.stat_size("sdmc:/3ds-mcp/saveapp/none.sav") is None


async def test_stat_size_of_a_directory_fails(env):
    e = env({})
    with pytest.raises(FilesFailed, match="directory"):
        await e.sd.stat_size("sdmc:/3ds-mcp/saveapp")


async def test_stat_size_outside_the_policy_is_refused(env):
    e = env({"sdmc:/luma/config.ini": b"x"})
    with pytest.raises(Refused):
        await e.sd.stat_size("sdmc:/luma/config.ini")


async def test_a_one_mib_save_over_the_real_service_is_five_transfers_with_a_stable_sha1(env, tmp_path):
    data = blob(MIB)
    e = env({SAVE: data})
    spec = Spec()
    one = await save_copy(e.sd, spec, tmp_path / "c1", cap_bytes=e.sd.cap_bytes)
    assert e.opens() == 5
    two = await save_copy(e.sd, spec, tmp_path / "c2", cap_bytes=e.sd.cap_bytes)
    assert e.opens() == 10
    (entry,) = one.files
    assert entry.length == entry.stat_size == MIB and entry.sha1 == sha(data) == two.files[0].sha1
    assert (one.folder / "00-a.sav").read_bytes() == data
    assert e.stub.violations == []


async def test_the_real_service_missing_required_save_reads_nothing(env, tmp_path):
    e = env({})
    with pytest.raises(Refused, match="SAVE_MISSING"):
        await save_copy(e.sd, Spec(), tmp_path / "c", cap_bytes=e.sd.cap_bytes)
    assert e.opens() == 0 and e.stub.violations == []


async def test_the_real_service_short_read_when_stat_lies(env, tmp_path):
    e = env({SAVE: blob(3000)})
    e.stub.stat_size_lie = 4000
    with pytest.raises(FilesFailed, match="SAVE_COPY_SHORT"):
        await save_copy(e.sd, Spec(), tmp_path / "c", cap_bytes=e.sd.cap_bytes)


async def test_the_real_service_optional_missing_is_recorded(env, tmp_path):
    e = env({SAVE: b"abc"})
    result = await save_copy(e.sd, Spec(optional_saves=(OPT,)), tmp_path / "c", cap_bytes=e.sd.cap_bytes)
    assert [f.status for f in result.files] == ["copied", "missing_optional"] and e.stub.violations == []


async def test_the_real_service_rehash(env):
    data = blob(40000)
    e = env({SAVE: data})
    assert await rehash(e.sd, [SAVE, OPT], cap_bytes=e.sd.cap_bytes) == {SAVE: (sha(data), 40000), OPT: None}


# ---------------------------------------------------------------- the tool through the real gate
@dataclass(frozen=True)
class SaveManifest(Manifest):
    """The facade Manifest plus the lane E fields (the main loop's wiring adds them to the facade)."""

    save_copy_kib: int = 2048
    optional_saves: tuple[str, ...] = ()
    backup: tuple[str, ...] = ()


class Setup:
    def __init__(self, files: dict[str, bytes], *, running: bool = False, optional=(), bound_kib=2048) -> None:
        where = state_dir()
        self.stub = FakeVFileStub(files)
        self.stub.dirs.add("sdmc:/3ds-mcp/saveapp")
        self.rig = make_rig(loaded(where, CALIBRATED))
        manifest = SaveManifest("saveapp", "000400000F3DE7AA", "SAVEAPP", saves=(SAVE,),
                                writable=("sdmc:/3ds-mcp/saveapp/",), save_copy_kib=bound_kib,
                                optional_saves=tuple(optional))  # fmt: skip
        self.rig.manifests = self.rig.console.manifests = FakeManifests(manifest)
        self.folder = open_run(self.rig, where / "runs" / "r1")
        if running:
            self.rig.gdb.process_list.append(ProcessInfo(77, "SAVEAPP"))
        self.sd = build_sdfiles(self.rig, self.stub)
        self.spec = build_save_copy_tool(self.rig.console, self.sd)
        registry, gate = assemble(self.rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                                  extra_specs=[self.spec], directory=where)  # fmt: skip
        self.h = Harness(self.rig, registry, gate, registry.build_mcp())


@pytest.fixture
def tool():
    made = []

    def make(files, **kw):
        s = Setup(files, **kw)
        made.append(s)
        return s

    yield make
    for s in made:
        s.stub.close()


async def test_the_tool_copies_and_records_the_hashes(tool):
    data = blob(MIB // 4)
    s = tool({SAVE: data})
    text = await s.h.text("n3ds_save_copy", app="saveapp")
    assert text.startswith("OK") and sha(data) in text and '"total_bytes": 262144' in text
    (made,) = list((s.folder / FOLDER_NAME).iterdir())
    assert (made / "00-a.sav").read_bytes() == data
    recorded = [e for e in s.rig.run.entries if e.get("event") == "save_copy"]
    assert recorded and recorded[0]["files"][0]["sha1"] == sha(data)


async def test_the_tool_refuses_while_the_app_runs_and_reads_nothing(tool):
    s = tool({SAVE: b"x"}, running=True)
    result = await s.h.call("n3ds_save_copy", app="saveapp")
    assert result.is_error and result.content[0].text.startswith("REFUSED") and "APP_RUNNING" in result.content[0].text
    assert s.stub.opens() == []


async def test_the_tool_refuses_a_missing_required_save(tool):
    s = tool({})
    result = await s.h.call("n3ds_save_copy", app="saveapp")
    assert result.is_error and result.content[0].text.startswith("REFUSED") and "SAVE_MISSING" in result.content[0].text
    assert s.stub.opens() == []


async def test_the_tool_reports_over_the_bound_as_failed(tool):
    s = tool({SAVE: blob(5000)}, bound_kib=1)
    result = await s.h.call("n3ds_save_copy", app="saveapp")
    assert result.is_error and result.content[0].text.startswith("FAILED") and "SAVE_TOO_LARGE" in result.content[0].text
    assert s.stub.opens() == []


async def test_the_tool_refuses_an_unknown_app(tool):
    s = tool({SAVE: b"x"})
    result = await s.h.call("n3ds_save_copy", app="nope")
    assert result.is_error and result.content[0].text.startswith("REFUSED")


def test_the_tool_budget_is_transfers_times_30_plus_10_per_file(tool):
    s = tool({SAVE: b"x"}, bound_kib=1024)
    budget = s.spec.budget_for({"app": "saveapp"})
    assert budget.deadline_s == 5 * TRANSFER_DEADLINE_S + 10 and budget.lease_required_s == budget.deadline_s + 2
    assert s.spec.budget_for({"app": "nope"}).deadline_s == TRANSFER_DEADLINE_S
    assert s.spec.kind.value == "console" and s.spec.needs_gdb and s.spec.requires_flag is None


# ---------------------------------------------------------------- review fixes
async def test_two_copies_in_one_run_never_overwrite_each_other(tmp_path):  # E-1
    card = Mem({SAVE: b"before the install"})
    first = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    card.files[SAVE] = b"after the install changed it"
    second = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert first.folder != second.folder and first.folder.parent == second.folder.parent
    assert (first.folder / "00-a.sav").read_bytes() == b"before the install"
    assert (second.folder / "00-a.sav").read_bytes() == b"after the install changed it"
    assert first.folder.name.startswith("001-") and second.folder.name.startswith("002-")


async def test_a_copy_never_reuses_an_existing_folder_even_if_the_sequence_collides(tmp_path):  # E-1
    card = Mem({SAVE: b"x"})
    first = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    (first.folder.parent / "009-stale").mkdir()  # an unrelated folder never makes a copy land in an old one
    names = {(await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)).folder.name for _ in range(3)}
    assert len(names) == 3 and first.folder.name not in names


async def test_a_failed_second_copy_leaves_the_first_intact_and_no_partial(tmp_path):  # E-1, E-3
    card = Mem({SAVE: b"keep me"})
    first = await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    card.stat_lie[SAVE] = 99
    with pytest.raises(FilesFailed):
        await save_copy(card, Spec(), tmp_path, cap_bytes=CAP)
    assert [p.name for p in first.folder.parent.iterdir()] == [first.folder.name]
    assert (first.folder / "00-a.sav").read_bytes() == b"keep me"


async def test_a_later_file_failing_removes_the_earlier_files_of_that_copy(tmp_path):  # E-3
    card = Mem({SAVE: b"s", BAK: b"b" * 10}, stat_lie={BAK: 11})
    with pytest.raises(FilesFailed):
        await save_copy(card, Spec(backup=(BAK,)), tmp_path, cap_bytes=CAP)
    assert list((tmp_path / FOLDER_NAME).iterdir()) == []


async def test_writes_are_atomic_a_failed_rename_leaves_no_part_file_and_no_folder(tmp_path, monkeypatch):  # E-3
    import os

    def boom(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        await save_copy(Mem({SAVE: b"s"}), Spec(), tmp_path, cap_bytes=CAP)
    assert list((tmp_path / FOLDER_NAME).iterdir()) == []


async def test_a_finished_copy_has_a_marker_with_the_rows_and_no_part_files(tmp_path):  # E-3
    import json

    result = await save_copy(Mem({SAVE: b"abc"}), Spec(), tmp_path, cap_bytes=CAP)
    marker = json.loads((result.folder / "copy.json").read_text())
    assert marker["total_bytes"] == 3 and marker["files"][0]["sha1"] == sha(b"abc")
    assert not [p for p in result.folder.iterdir() if p.name.endswith(".part")]


async def test_same_basename_in_different_directories_do_not_collide(tmp_path):  # E-9
    one, two = "sdmc:/3ds-mcp/saveapp/x/save.dat", "sdmc:/3ds-mcp/saveapp/y/save.dat"
    result = await save_copy(Mem({one: b"1", two: b"22"}), Spec(saves=(one, two)), tmp_path, cap_bytes=CAP)
    assert (result.folder / "00-save.dat").read_bytes() == b"1" and (result.folder / "01-save.dat").read_bytes() == b"22"


async def test_the_real_policy_reads_backup_and_optional_paths_of_a_manifest_only(env, tmp_path):  # E-4, wired
    """files/policy.py lists optional_saves and backup as readable, for the manifest that names them and no other."""
    outside = "sdmc:/3ds/other/settings.ini"
    optional = "sdmc:/3ds/other/extra.dat"
    e = env({outside: b"x", optional: b"yy", SAVE: b"s"})
    named = Manifest("saveapp", "000400000F3DE7AA", "SAVEAPP", saves=(SAVE,), optional_saves=(optional,),
                     backup=(outside,), save_copy_kib=4)  # fmt: skip
    e.rig.manifests._by_name["saveapp"] = named
    result = await save_copy(e.sd, named, tmp_path / "c", cap_bytes=e.sd.cap_bytes)
    assert {f.path: f.status for f in result.files} == {SAVE: "copied", outside: "copied", optional: "copied"}
    e.rig.manifests._by_name["saveapp"] = Manifest("saveapp", "000400000F3DE7AA", "SAVEAPP", saves=(SAVE,))
    with pytest.raises(Refused):  # the registered manifest no longer names them
        await save_copy(e.sd, named, tmp_path / "d", cap_bytes=e.sd.cap_bytes)


async def test_the_real_policy_stats_transient_paths_but_does_not_read_them(env):
    transient = "sdmc:/3ds/other/cache.tmp"
    e = env({transient: b"zz", SAVE: b"s"})
    e.rig.manifests._by_name["saveapp"] = Manifest("saveapp", "000400000F3DE7AA", "SAVEAPP", saves=(SAVE,),
                                                   transient=(transient,))  # fmt: skip
    assert await e.sd.exists(transient) is True
    with pytest.raises(Refused):
        await e.sd.read_chunk(transient, 0, 10)


async def test_the_tool_fails_and_discards_when_the_app_starts_during_the_copy(tool):  # E-5
    s = tool({SAVE: b"x" * 50})
    real = s.rig.gdb.processes
    calls = []

    async def processes():
        calls.append(1)
        base = await real()
        return [*base, ProcessInfo(77, "SAVEAPP")] if len(calls) > 1 else base

    s.rig.gdb.processes = processes
    result = await s.h.call("n3ds_save_copy", app="saveapp")
    text = result.content[0].text
    assert result.is_error and text.startswith("FAILED") and "FILES_CHANGED" in text and len(calls) == 2
    assert list((s.folder / FOLDER_NAME).iterdir()) == []


# ---------------------------------------------------------------- wiring slice 1 fix round: W3, W4, W5
def _register(e, **fields):
    e.rig.manifests._by_name["saveapp"] = Manifest("saveapp", "000400000F3DE7AA", "SAVEAPP", saves=(SAVE,), **fields)


async def test_w3_a_game_image_under_a_backup_directory_is_never_read_stat_or_listed(env):
    """A manifest naming a DIRECTORY as backup does not open the images below it (read-time check, any extension)."""
    folder = "sdmc:/3ds/other/"
    files = {f"{folder}game{ext}": b"ROM" for ext in (".nds", ".GBA", ".3ds", ".cci", ".cia", ".3dsx", ".app", ".cxi", ".gb", ".gbc")}
    files[f"{folder}settings.ini"] = b"ok"
    e = env({SAVE: b"s", **files})
    _register(e, backup=(folder,), save_copy_kib=64)
    assert await e.sd.get(f"{folder}settings.ini") == b"ok"  # the directory itself is readable: not over-blocked
    for path in files:
        if path.endswith("settings.ini"):
            continue
        with pytest.raises(Refused):
            await e.sd.get(path)
        with pytest.raises(Refused):
            await e.sd.read_chunk(path, 0, 10)
        with pytest.raises(Refused):
            await e.sd.exists(path)
        with pytest.raises(Refused):
            await e.sd.stat_size(path)
    with pytest.raises(Refused):
        await e.sd.ls("sdmc:/3ds/other/x.nds/")
    assert e.stub.opens() == [] or all("game" not in str(o) for o in e.stub.opens())


async def test_w3_the_policy_refuses_an_image_name_whatever_prefix_covers_it(env):
    e = env({SAVE: b"s"})
    _register(e, backup=("sdmc:/3ds/other/",), optional_saves=("sdmc:/3ds/opt/",), transient=("sdmc:/3ds/tmp/",))
    policy = e.sd.policy
    for root in ("sdmc:/3ds/other/", "sdmc:/3ds/opt/", "sdmc:/3ds/tmp/", "sdmc:/3ds-mcp/saveapp/"):
        assert not policy.can_read(root + "a.NDS") and not policy.can_stat(root + "a.gba") and not policy.can_list(root + "x.cia/")
    assert policy.can_read("sdmc:/3ds/other/a.ini") and policy.can_read("sdmc:/3ds/opt/b.sav")


async def test_w4_a_transient_path_can_be_stat_for_existence_only(env):
    transient = "sdmc:/3ds/other/cache.tmp"
    e = env({transient: b"zz", "sdmc:/3ds/other/cache.tmp2": b"y", "sdmc:/3ds/other/cache/inner.bin": b"i", SAVE: b"s"})
    _register(e, transient=(transient, "sdmc:/3ds/other/cache/"))
    assert await e.sd.exists(transient) is True
    assert await e.sd.exists("sdmc:/3ds/other/cache/inner.bin") is True  # a directory prefix covers its children
    with pytest.raises(Refused):
        await e.sd.stat_size(transient)  # the size is not for the asking
    with pytest.raises(Refused):
        await e.sd.stat_size("sdmc:/3ds/other/cache/inner.bin")
    with pytest.raises(Refused):
        await e.sd.read_chunk(transient, 0, 10)
    with pytest.raises(Refused):
        await e.sd.get(transient)
    with pytest.raises(Refused):
        await e.sd.exists("sdmc:/3ds/other/cache.tmp2")  # a sibling that only shares the prefix text


def test_w5_the_deadline_counts_the_transfer_that_proves_the_end():
    cap = 4096
    for size, transfers in ((0, 1), (1, 1), (cap - 1, 1), (cap, 2), (2 * cap, 3), (2 * cap + 1, 3)):
        assert deadline_s(size, cap, 1) == transfers * TRANSFER_DEADLINE_S + 10, size


async def test_w5_a_file_of_exactly_the_bound_with_bound_a_multiple_of_the_cap_fits_its_deadline(tmp_path):
    cap = 4096
    data = blob(4 * cap)
    card = Mem({SAVE: data})
    manifest = Manifest("m", "000400000F3DE7AA", "M", saves=(SAVE,), save_copy_kib=16)  # bound = 16384 = 4 * cap
    result = await save_copy(card, manifest, tmp_path, cap_bytes=cap)
    assert result.files[0].length == len(data) == 16 * 1024
    transfers = len(card.reads())
    assert transfers == 5 and deadline_s(16 * 1024, cap, 1) >= transfers * TRANSFER_DEADLINE_S + 10


async def test_w5_a_copy_that_could_not_fit_a_lease_is_refused_up_front_with_a_clear_reason(tool):
    s = tool({SAVE: b"x"}, bound_kib=65536)  # 64 MiB at ~240 KiB per transfer: ~273 transfers, hours
    result = await s.h.call("n3ds_save_copy", app="saveapp")
    text = result.content[0].text
    assert result.is_error and text.startswith("REFUSED save_too_large") and "save_copy_kib" in text, text
    assert s.stub.opens() == [] and s.rig.gdb.process_list == s.rig.gdb.process_list


async def test_w5_the_budget_edges_around_the_cap(tool):
    from threeds_mcp.server.deadlines import SAVE_COPY_MAX_DEADLINE_S

    s = tool({SAVE: b"x"})
    cap = s.sd.cap_bytes
    inside_kib = (int(SAVE_COPY_MAX_DEADLINE_S // TRANSFER_DEADLINE_S) - 2) * cap // 1024  # a few transfers under the cap
    s2 = tool({SAVE: b"x"}, bound_kib=inside_kib)
    assert s2.spec.budget_for({"app": "saveapp"}).deadline_s == deadline_s(inside_kib * 1024, cap, 1) <= SAVE_COPY_MAX_DEADLINE_S
    assert (await s2.h.text("n3ds_save_copy", app="saveapp")).startswith("OK")


async def test_w5_just_over_the_cap_is_refused_by_the_body(tool):
    from threeds_mcp.server.deadlines import SAVE_COPY_MAX_DEADLINE_S

    cap = tool({SAVE: b"x"}).sd.cap_bytes
    over_kib = (int(SAVE_COPY_MAX_DEADLINE_S // TRANSFER_DEADLINE_S) + 1) * cap // 1024
    s3 = tool({SAVE: b"x"}, bound_kib=over_kib)
    assert deadline_s(over_kib * 1024, cap, 1) > SAVE_COPY_MAX_DEADLINE_S
    assert s3.spec.budget_for({"app": "saveapp"}).deadline_s == TRANSFER_DEADLINE_S  # the gate passes it; the body refuses
    assert (await s3.h.text("n3ds_save_copy", app="saveapp")).startswith("REFUSED save_too_large")
