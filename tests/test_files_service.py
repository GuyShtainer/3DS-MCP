"""Lane F: the files service end to end against the socket-level fake vFile (policy, put, caps, failures)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import SHOT_DIR, FakeLister, FakeVFileStub, build_sdfiles, open_run
from threeds_mcp.config import ConsoleConfig, read_console_config, write_console_config
from threeds_mcp.files.records import TRANSCRIPT
from threeds_mcp.server.facade import Manifest, ProcessInfo
from threeds_mcp.server.results import Refused, Unknown
from threeds_mcp.files.service import FilesFailed, SdFiles
from tests.fakes.manifests import FakeManifests

pytestmark = pytest.mark.anyio

LOG = "sdmc:/3ds-mcp/testapp/boot.txt"
OWN = "sdmc:/3ds-mcp/notes.txt"


class Env:
    def __init__(self, tmp_path: Path, files: dict[str, bytes] | None = None, *, calibration: str = "") -> None:
        self.stub = FakeVFileStub({LOG: b"build-id: X\n", **(files or {})})
        self.rig = make_rig(loaded(tmp_path / "cal", calibration))
        self.folder = open_run(self.rig, tmp_path / "run")
        self.lister = FakeLister()
        self.sd = build_sdfiles(self.rig, self.stub, lister=self.lister)

    def close(self) -> None:
        self.stub.close()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


def sha(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()  # noqa: S324


# ---------------------------------------------------------------- reads
async def test_get_reads_a_manifest_log(env):
    assert await env.sd.get(LOG) == b"build-id: X\n"
    assert env.stub.violations == []


@pytest.mark.parametrize("path", [
    "sdmc:/luma/config.ini", "sdmc:/boot.firm", "sdmc:/Nintendo 3DS/id0/id1/title/x", "sdmc:/3ds/other.cfg",
    "sdmc:/3ds-mcpx/a", "sdmc:/luma/screenshots/shot-c_top.bmp",
])  # fmt: skip
async def test_get_outside_the_read_policy_is_refused_with_nothing_sent(env, path):
    env.stub.files[path] = b"secret"
    with pytest.raises(Refused):
        await env.sd.get(path)
    assert env.stub.log == []


async def test_get_a_bad_path_is_refused_and_says_why(env):
    with pytest.raises(Refused, match="empty segment"):
        await env.sd.get("sdmc:/3ds-mcp//x")
    with pytest.raises(Refused, match="'..'"):
        await env.sd.get("sdmc:/3ds-mcp/../luma/config.ini")
    assert env.stub.log == []


async def test_the_own_directory_is_readable_under_any_case(env):
    env.stub.files["sdmc:/3ds-mcp/a.txt"] = b"a"
    assert await env.sd.get("sdmc:/3DS-MCP/a.txt") == b"a"


async def test_a_missing_file_raises_file_not_found_without_an_open(env):
    with pytest.raises(FileNotFoundError):
        await env.sd.get("sdmc:/3ds-mcp/nothing.txt")
    assert env.stub.opens() == []


async def test_own_shots_are_readable_only_by_stem_this_run_created(env):
    stem = "shot-a"
    env.stub.files[f"{SHOT_DIR}/{stem}_top.bmp"] = b"BM"
    env.stub.files[f"{SHOT_DIR}/shot-b_top.bmp"] = b"BM-other"
    with pytest.raises(Refused):
        await env.sd.get(f"{SHOT_DIR}/{stem}_top.bmp")
    env.sd.note_own_shot(stem)
    assert await env.sd.get(f"{SHOT_DIR}/{stem}_top.bmp") == b"BM"
    with pytest.raises(Refused):
        await env.sd.get(f"{SHOT_DIR}/shot-b_top.bmp")


async def test_the_user_read_list_extends_reads_and_a_bad_entry_widens_nothing(tmp_path):
    stub = FakeVFileStub({"sdmc:/3ds/ftpd/ftpd.cfg": b"cfg", "sdmc:/luma/config.ini": b"x"})
    rig = make_rig(loaded(tmp_path / "cal", ""))
    try:
        sd = build_sdfiles(rig, stub, read_paths=("sdmc:/3ds/ftpd/", "sdmc:/", "../etc", "sdmc:/a/../luma"))
        assert await sd.get("sdmc:/3ds/ftpd/ftpd.cfg") == b"cfg"
        with pytest.raises(Refused):
            await sd.get("sdmc:/luma/config.ini")
        assert len(set(sd.policy.ignored)) == 3
    finally:
        stub.close()


def test_read_paths_round_trips_through_console_toml(tmp_path):
    path = tmp_path / "console.toml"
    write_console_config(ConsoleConfig("127.0.0.1", read_paths=("sdmc:/3ds/ftpd/",)), path)
    assert read_console_config(path).read_paths == ("sdmc:/3ds/ftpd/",)
    write_console_config(ConsoleConfig("127.0.0.1"), path)
    assert read_console_config(path).read_paths == ()


async def test_exists_allows_readable_paths_and_screenshot_names_only(env):
    assert await env.sd.exists(LOG)
    assert not await env.sd.exists("sdmc:/3ds-mcp/nope")
    assert not await env.sd.exists(f"{SHOT_DIR}/shot-a_top.bmp")  # the macro's candidate names
    with pytest.raises(Refused):
        await env.sd.exists("sdmc:/luma/config.ini")


# ---------------------------------------------------------------- caps
async def test_get_over_the_cap_is_refused_and_reports_the_cap(env):
    env.stub.files[OWN] = b"z" * (240 * 1024 + 1)
    with pytest.raises(Refused, match="245760"):
        await env.sd.get(OWN)


async def test_get_at_the_cap_succeeds(env):
    env.stub.files[OWN] = b"z" * 245760
    assert len(await env.sd.get(OWN)) == 245760


async def test_the_cap_follows_the_calibrated_throughput(tmp_path):
    e = Env(tmp_path, calibration="[params]\nvfile_throughput_bps = 1000\n")
    try:
        assert e.sd.cap_bytes == 30000
        with pytest.raises(Refused, match="15000"):
            await e.sd.put(OWN, b"x" * 15001)
        assert e.stub.log == []  # checked before the first byte
    finally:
        e.close()


async def test_put_over_half_the_cap_is_refused_before_any_packet(env):
    with pytest.raises(Refused, match="122880"):
        await env.sd.put(OWN, b"x" * (122880 + 1))
    assert env.stub.log == []


# ---------------------------------------------------------------- put
async def test_put_a_new_file_reads_back_and_records_it_as_own(env):
    info = await env.sd.put(OWN, b"hello world")
    assert (info.path, info.size, info.sha1) == (OWN, 11, sha(b"hello world"))
    assert env.stub.files[OWN] == b"hello world"
    assert env.sd.last_put.created and env.sd.last_put.backup == ""
    assert env.stub.violations == []
    assert env.sd.records.is_own_file(OWN)


@pytest.mark.parametrize("path", [
    "sdmc:/luma/config.ini", "sdmc:/boot.firm", "sdmc:/3ds-mcp2/x", "sdmc:/Nintendo 3DS/x", "sdmc:/3ds/x.3dsx",
    f"{SHOT_DIR}/x_top.bmp",
])  # fmt: skip
async def test_put_outside_writable_paths_is_refused_with_nothing_sent(env, path):
    with pytest.raises(Refused):
        await env.sd.put(path, b"x")
    assert env.stub.log == []


async def test_put_to_a_manifest_writable_path(tmp_path):
    stub = FakeVFileStub()
    stub.dirs.add("sdmc:/apps")
    rig = make_rig(loaded(tmp_path / "cal", ""))
    rig.manifests = FakeManifests(Manifest("m", "0004000000000001", "MYAPP", writable=("sdmc:/apps/",)))
    try:
        sd = build_sdfiles(rig, stub)
        await sd.put("sdmc:/apps/data.bin", b"1")
        assert stub.files["sdmc:/apps/data.bin"] == b"1"
    finally:
        stub.close()


async def test_a_manifest_cannot_widen_writes_into_luma(tmp_path):
    stub = FakeVFileStub()
    rig = make_rig(loaded(tmp_path / "cal", ""))
    rig.manifests = FakeManifests(Manifest("m", "0004000000000001", "MYAPP", writable=("sdmc:/luma/", "sdmc:/", "sdmc:/Nintendo 3DS/")))
    try:
        sd = build_sdfiles(rig, stub)
        for path in ("sdmc:/luma/config.ini", "sdmc:/boot.firm", "sdmc:/Nintendo 3DS/a"):
            with pytest.raises(Refused):
                await sd.put(path, b"x")
        assert stub.log == []
    finally:
        stub.close()


async def test_put_over_an_existing_file_backs_it_up_first_with_its_sha1(env):
    env.stub.files[OWN] = b"old content"
    info = await env.sd.put(OWN, b"new content")
    detail = env.sd.last_put
    assert env.stub.files[OWN] == b"new content" and not detail.created
    assert detail.backup_sha1 == sha(b"old content")
    assert Path(detail.backup).read_bytes() == b"old content" and Path(detail.backup).parent == env.folder / "backups"
    assert info.sha1 == sha(b"new content") and env.stub.violations == []


async def test_put_over_an_existing_file_needs_a_run_folder(tmp_path):
    e = Env(tmp_path)
    e.rig.run._current = None
    try:
        e.stub.files[OWN] = b"old"
        with pytest.raises(Refused, match="run"):
            await e.sd.put(OWN, b"new")
        assert e.stub.files[OWN] == b"old"
        await e.sd.put("sdmc:/3ds-mcp/fresh.txt", b"fine")  # a new file needs no back-up
    finally:
        e.close()


async def test_a_backup_that_does_not_fit_the_cap_stops_before_the_write(tmp_path):
    e = Env(tmp_path, calibration="[params]\nvfile_throughput_bps = 1000\n")  # cap 30000
    try:
        e.stub.files[OWN] = b"o" * 20000
        with pytest.raises(Refused, match="no longer fits"):
            await e.sd.put(OWN, b"n" * 6000)
        assert e.stub.files[OWN] == b"o" * 20000
    finally:
        e.close()


async def test_readback_mismatch_restores_the_old_content_and_is_unknown(env):
    # R2-B3: a restore cannot be proven whole (the back-up was read through Luma's pread, which loses a final #$*}), so UNKNOWN
    env.stub.files[OWN] = b"old content"
    env.stub.corrupt_readbacks = 1
    with pytest.raises(Unknown, match="written back") as caught:
        await env.sd.put(OWN, b"new content")
    assert "backups" in caught.value.text
    assert env.stub.files[OWN] == b"old content"
    assert env.stub.violations == []


async def test_readback_mismatch_on_a_new_file_removes_it(env):
    env.stub.corrupt_readbacks = 1
    with pytest.raises(Exception, match="removed"):
        await env.sd.put(OWN, b"new content")
    assert OWN not in env.stub.files and env.stub.unlinked == [OWN]


async def test_a_restore_that_does_not_verify_is_unknown(env):
    env.stub.files[OWN] = b"old content"
    env.stub.corrupt_reads_of.add(OWN)  # every read of the file is wrong, the restore included
    with pytest.raises(Unknown) as caught:
        await env.sd.put(OWN, b"new content")
    assert "backups" in caught.value.text


async def test_a_write_interrupted_mid_transfer_is_unknown_and_drops_the_connection(env):
    env.stub.drop_after_pwrites = 2
    with pytest.raises(Unknown, match="interrupted"):
        await env.sd.put(OWN, b"q" * 3000)  # six pwrites of 512
    assert env.sd._client_cache._sock is None  # the next call reconnects
    env.stub.drop_after_pwrites = None
    assert await env.sd.exists(LOG)


async def test_put_into_a_missing_directory_fails_known_with_no_open(env):
    env.stub.dirs.discard("sdmc:/3ds-mcp/testapp")
    with pytest.raises(Exception, match="does not exist"):
        await env.sd.put("sdmc:/3ds-mcp/testapp/new.txt", b"x")
    assert env.stub.opens() == [] and env.stub.violations == []


async def test_a_vfile_error_before_the_open_is_a_known_failure(env):
    env.stub.emfile_next_opens = 2  # the retry fails as well, but nothing was truncated
    with pytest.raises(Exception) as caught:
        await env.sd.put(OWN, b"x")
    assert type(caught.value).__name__ == "FilesFailed"


# ---------------------------------------------------------------- .sav
SAV = "sdmc:/saves/game.sav"


def sav_env(tmp_path: Path, running: bool) -> Env:
    e = Env(tmp_path, {SAV: b"SAVEDATA"})
    e.stub.dirs.add("sdmc:/saves")
    e.rig.manifests = FakeManifests(Manifest("game", "0004000000000002", "GAME", writable=("sdmc:/saves/",), saves=(SAV,)))
    e.sd = build_sdfiles(e.rig, e.stub)
    e.rig.gdb.process_list = [ProcessInfo(5, "GAME")] if running else [ProcessInfo(11, "menu")]
    return e


async def test_sav_put_is_refused_while_its_app_runs(tmp_path):
    e = sav_env(tmp_path, running=True)
    try:
        with pytest.raises(Refused, match="running"):
            await e.sd.put(SAV, b"NEWSAVE!")
        assert e.stub.files[SAV] == b"SAVEDATA" and e.stub.log == []
    finally:
        e.close()


async def test_sav_put_when_the_app_is_not_running_follows_a_backup(tmp_path):
    e = sav_env(tmp_path, running=False)
    try:
        await e.sd.put(SAV, b"NEWSAVE!")
        assert e.stub.files[SAV] == b"NEWSAVE!" and Path(e.sd.last_put.backup).read_bytes() == b"SAVEDATA"
    finally:
        e.close()


async def test_sav_put_is_refused_when_the_process_list_cannot_be_read(tmp_path):
    e = sav_env(tmp_path, running=False)
    try:
        async def broken():
            raise OSError("gdb down")

        e.rig.gdb.processes = broken
        with pytest.raises(Refused, match="cannot tell"):
            await e.sd.put(SAV, b"NEWSAVE!")
    finally:
        e.close()


async def test_a_sav_under_the_own_directory_is_refused_while_any_manifest_app_runs(env):
    env.rig.gdb.process_list = [ProcessInfo(42, "0MCPTEST")]
    with pytest.raises(Refused, match="running"):
        await env.sd.put("sdmc:/3ds-mcp/x.sav", b"s")


# ---------------------------------------------------------------- rm and shots
async def test_rm_deletes_only_files_this_run_created(env):
    env.stub.files["sdmc:/3ds-mcp/old.txt"] = b"not ours"
    with pytest.raises(Refused, match="not created"):
        await env.sd.rm("sdmc:/3ds-mcp/old.txt")
    await env.sd.put(OWN, b"ours")
    assert await env.sd.rm(OWN) is True
    assert OWN not in env.stub.files and env.stub.violations == []
    with pytest.raises(Refused):
        await env.sd.rm(OWN)  # gone and no longer ours
    with pytest.raises(Refused):
        await env.sd.rm(LOG)  # a manifest log is never ours


async def test_a_file_overwritten_by_put_is_not_made_ours(env):
    env.stub.files[OWN] = b"pre-existing"
    await env.sd.put(OWN, b"replaced")
    with pytest.raises(Refused):
        await env.sd.rm(OWN)


async def test_rm_case_variants_of_an_own_file(env):
    await env.sd.put(OWN, b"ours")
    assert await env.sd.rm("sdmc:/3DS-MCP/NOTES.TXT") is True


def read_transcript_lines(folder: Path) -> list[dict]:
    path = folder / TRANSCRIPT
    return [json.loads(line) for line in path.read_text().splitlines()]


class JsonlRun:
    """A run double that writes transcript.jsonl like lane W2 will, so a restart can read it back."""

    def __init__(self, base, folder: Path) -> None:
        self.base, self.folder = base, folder

    def __getattr__(self, name):
        return getattr(self.base, name)

    def record(self, entry) -> None:
        with (self.folder / TRANSCRIPT).open("a") as handle:
            handle.write(json.dumps(dict(entry)) + "\n")

    def records(self, event: str) -> list[dict]:
        """Like ``RunStore.records`` for this double: the file's lines of that event (nothing is forged here)."""
        path = self.folder / TRANSCRIPT
        rows = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [row for row in rows if row.get("event") == event]


async def test_own_files_and_shots_survive_a_server_restart_within_the_run(tmp_path):
    e = Env(tmp_path)
    try:
        e.rig.run = JsonlRun(e.rig.run, e.folder)
        first = build_sdfiles(e.rig, e.stub)
        await first.put(OWN, b"mine")
        first.note_own_shot("shot-a")
        # a new server process in the same run: new object, same run folder
        second = build_sdfiles(e.rig, e.stub)
        assert second.records.is_own_file(OWN)
        assert second.records.stems() == {"shot-a"}
        assert await second.rm(OWN) is True
        third = build_sdfiles(e.rig, e.stub)
        assert not third.records.is_own_file(OWN)
        with pytest.raises(Refused):
            await third.rm(OWN)
    finally:
        e.close()


async def test_a_new_run_does_not_inherit_the_old_runs_files(tmp_path):
    e = Env(tmp_path)
    try:
        base = e.rig.run
        e.rig.run = JsonlRun(base, e.folder)
        sd = build_sdfiles(e.rig, e.stub)
        await sd.put(OWN, b"mine")
        open_run(SimpleNamespace(run=base), tmp_path / "run2")
        e.rig.run = JsonlRun(base, tmp_path / "run2")
        sd2 = build_sdfiles(e.rig, e.stub)
        with pytest.raises(Refused):
            await sd2.rm(OWN)
    finally:
        e.close()


async def test_delete_own_shot_only_deletes_names_this_run_created(env):
    stem = "shot-a"
    other = "shot-b"
    for s in (stem, other):
        for suffix in ("_top.bmp", "_bot.bmp"):
            env.stub.files[f"{SHOT_DIR}/{s}{suffix}"] = b"BM"
    assert await env.sd.delete_own_shot(stem) is False  # not ours yet
    env.sd.note_own_shot(stem)
    assert await env.sd.delete_own_shot(stem) is True
    assert sorted(env.stub.unlinked) == [f"{SHOT_DIR}/{stem}_bot.bmp", f"{SHOT_DIR}/{stem}_top.bmp"]
    assert f"{SHOT_DIR}/{other}_top.bmp" in env.stub.files and env.stub.violations == []
    assert await env.sd.delete_own_shot(stem) is False  # already deleted


@pytest.mark.parametrize("stem", ["../luma/config", "a/b", "", "x" * 65, "a..b", "a b", "../../x"])
async def test_delete_own_shot_rejects_stems_that_are_not_stems(env, stem):
    assert await env.sd.delete_own_shot(stem) is False
    assert env.stub.log == []
    with pytest.raises(Refused):
        env.sd.note_own_shot(stem)


# ---------------------------------------------------------------- ls
async def test_ls_works_only_while_ftpd_runs(env):
    env.lister.listing["/3ds-mcp/testapp"] = ["boot.txt", "edges.csv"]
    with pytest.raises(Refused, match="ftpd"):
        await env.sd.ls("sdmc:/3ds-mcp/testapp")
    env.rig.gdb.process_list = [ProcessInfo(9, "ftpd"), ProcessInfo(11, "menu")]
    assert await env.sd.ls("sdmc:/3ds-mcp/testapp/") == ["boot.txt", "edges.csv"]
    assert env.lister.asked == ["/3ds-mcp/testapp"]
    assert env.stub.log == []  # ls never touches vFile


async def test_ls_is_bound_by_the_read_policy(env):
    env.rig.gdb.process_list = [ProcessInfo(9, "ftpd")]
    with pytest.raises(Refused):
        await env.sd.ls("sdmc:/luma")
    with pytest.raises(Refused):
        await env.sd.ls("sdmc:/")
    assert env.lister.asked == []
    await env.sd.ls(SHOT_DIR)


# ---------------------------------------------------------------- bug line
async def test_emfile_leaves_a_bug_line_in_the_run_folder(env):
    await env.sd.get(LOG)
    env.stub.emfile_next_opens = 1
    assert await env.sd.get(LOG) == b"build-id: X\n"
    assert "EMFILE" in (env.folder / "bugs.txt").read_text()
    assert any(e.get("event") == "bug" for e in env.rig.run.entries)
    assert env.stub.connections == 2


async def test_95_gets_never_exceed_30_opens_per_connection(env):
    for _ in range(95):
        await env.sd.get(LOG)
    assert env.stub.max_opens_seen <= 30 and env.stub.violations == []


# ---------------------------------------------------------------- the 30 s transfer
class SteppingClock:
    """A monotonic clock that moves ``step`` seconds per reading (a transfer that crawls)."""

    def __init__(self, step: float) -> None:
        self.now, self.step = 0.0, step

    def __call__(self) -> float:
        self.now += self.step
        return self.now


async def test_a_get_that_passes_30_seconds_fails_known(tmp_path):
    e = Env(tmp_path)
    try:
        e.stub.files[OWN] = b"s" * 5000
        sd = build_sdfiles(e.rig, e.stub, mono=SteppingClock(4.0))
        with pytest.raises(Exception, match="30 s") as caught:
            await sd.get(OWN)
        assert type(caught.value).__name__ == "FilesFailed"
    finally:
        e.close()


class ClockThatJumpsOnceWritten:
    """Time stands still until the first pwrite reached the stub, then every reading is 40 s later."""

    def __init__(self, stub) -> None:
        self.stub, self.now = stub, 0.0

    def __call__(self) -> float:
        if self.stub._pwrites > 0:
            self.now += 40.0
        return self.now


async def test_a_put_that_passes_30_seconds_after_the_write_began_is_unknown(tmp_path):
    """Time is now counted on every request (F13), so a clock that crawls from the start fails in the stat; this one
    runs out only after the write began."""
    e = Env(tmp_path)
    try:
        sd = build_sdfiles(e.rig, e.stub, mono=ClockThatJumpsOnceWritten(e.stub))
        with pytest.raises(Unknown):
            await sd.put(OWN, b"s" * 3000)
    finally:
        e.close()


async def test_two_transfers_never_interleave_on_the_connection(env):
    env.stub.files[OWN] = b"c" * 2000
    results: list[bytes] = []

    async def one(path: str) -> None:
        results.append(await env.sd.get(path))

    async with anyio.create_task_group() as group:
        group.start_soon(one, OWN)
        group.start_soon(one, LOG)
    assert sorted(len(r) for r in results) == [12, 2000]
    ops = [line.split(":")[1] for line in env.stub.log]
    first_close = ops.index("close")
    assert ops.count("open") == 2 and ops[first_close + 1] == "fstat"  # the second transfer began after the first closed
    assert env.stub.violations == []


# ---------------------------------------------------------------- exists_many (pipelined stats)
async def test_exists_many_keeps_the_order_and_sends_every_stat_before_reading(env):
    env.stub.files["sdmc:/3ds-mcp/a.txt"] = b"a"
    paths = [LOG, "sdmc:/3ds-mcp/nope", "sdmc:/3ds-mcp/a.txt", f"{SHOT_DIR}/shot-a_top.bmp", "sdmc:/3ds-mcp/a.txt"]
    assert await env.sd.exists_many(paths) == [True, False, True, False, True]
    assert await env.sd.exists_many(paths[::-1]) == [True, False, True, False, True][::-1]
    assert await env.sd.exists_many([]) == []
    assert sum(1 for line in env.stub.log if line.startswith("vFile:fstat")) == 10
    assert env.stub.violations == []


async def test_exists_many_uses_one_batch_on_one_connection(env):
    names = [f"sdmc:/3ds-mcp/n{i}" for i in range(8)]
    assert await env.sd.exists_many(names) == [False] * 8
    assert env.sd._client().connections == 1


async def test_exists_many_error_mid_batch_fails_the_whole_batch(env):
    real = env.stub._vfile
    bad = "/3ds-mcp/bad".encode().hex()  # the wire path has no scheme

    def flaky(payload, state):
        return b"F-1,d" if payload.endswith(bad.encode()) else real(payload, state)  # EACCES, not ENOENT

    env.stub._vfile = flaky
    with pytest.raises(FilesFailed):
        await env.sd.exists_many([LOG, "sdmc:/3ds-mcp/bad", "sdmc:/3ds-mcp/x"])


async def test_exists_many_a_dropped_connection_mid_batch_fails_and_is_not_a_false(env):
    real = env.stub._vfile
    bad = "/3ds-mcp/bad".encode().hex()  # the wire path has no scheme
    env.stub._vfile = lambda payload, state: None if payload.endswith(bad.encode()) else real(payload, state)
    with pytest.raises(FilesFailed):
        await env.sd.exists_many([LOG, "sdmc:/3ds-mcp/bad", LOG])
    env.stub._vfile = real
    assert await env.sd.exists_many([LOG, LOG]) == [True, True]  # the next call reconnects


async def test_exists_many_one_refused_path_refuses_the_batch_with_nothing_sent(env):
    with pytest.raises(Refused):
        await env.sd.exists_many([LOG, "sdmc:/luma/config.ini"])
    with pytest.raises(Refused, match="empty segment"):
        await env.sd.exists_many([LOG, "sdmc:/3ds-mcp//x"])
    with pytest.raises(Refused, match="at most"):
        await env.sd.exists_many([LOG] * 17)
    assert env.stub.log == []


async def test_the_screenshot_card_makes_one_batch_call_not_n_stats(env):
    from threeds_mcp.screens.sdcard import ShotCard

    calls = {"many": 0, "one": 0}
    many, one = env.sd.exists_many, env.sd.exists

    async def count_many(paths):
        calls["many"] += 1
        return await many(paths)

    async def count_one(path):
        calls["one"] += 1
        return await one(path)

    env.sd.exists_many, env.sd.exists = count_many, count_one  # type: ignore[method-assign]
    card = ShotCard(env.sd)
    there = await card.exists_many([card.path(f"shot-{i}", "_top.bmp") for i in range(5)])
    assert there == [False] * 5 and calls == {"many": 1, "one": 0}


# ---------------------------------------------------------------- the record reader is supplied, never defaulted
def test_sdfiles_without_a_record_reader_is_a_construction_error(tmp_path):
    rig = make_rig(loaded(tmp_path / "cal", ""))
    kwargs = {"manifests": rig.manifests, "run": rig.run, "gdb": rig.gdb, "calibration": rig.console.calibration}
    with pytest.raises(TypeError):
        SdFiles("127.0.0.1", **kwargs)  # type: ignore[arg-type]
    with pytest.raises(TypeError, match="no default"):
        SdFiles("127.0.0.1", record_reader=None, **kwargs)  # type: ignore[arg-type]


async def test_a_broken_transcript_means_nothing_is_mine_through_the_fake(env):
    await env.sd.put(OWN, b"mine")
    env.sd.note_own_shot("shot-a")
    await env.sd.records.refresh()
    assert env.sd.records.is_own_file(OWN) and env.sd.records.stems() == {"shot-a"}
    env.rig.run.broken = "line 4 is missing"
    await env.sd.records.refresh()
    assert not env.sd.records.is_own_file(OWN) and env.sd.records.stems() == set()
    assert "line 4 is missing" in env.sd.records.problem
    with pytest.raises(Refused):
        await env.sd.rm(OWN)
    assert await env.sd.delete_own_shot("shot-a") is False
    from threeds_mcp.run import TranscriptBroken

    with pytest.raises(TranscriptBroken):
        env.rig.run.records("own_file")


# ---- SDL-A2 S1/S2: the own_probe fence stays apart from the own-file fence --------------------------------------
PROBE_SCR = "sdmc:/3ds-mcp/probe/0MCPTEST/scr-a1b2c3d4-00000001.bin"


async def test_an_own_probe_put_is_not_an_own_file_and_rm_still_refuses_it(env):
    env.stub.files[PROBE_SCR] = b"x"
    env.sd.records.probe_put(PROBE_SCR, "stock")
    await env.sd.records.refresh()  # the real run_record_reader
    assert env.sd.records.probe_entry(PROBE_SCR) == {"path": PROBE_SCR, "route": "stock"}
    assert env.sd.records.spelling(PROBE_SCR) is None and not env.sd.records.is_own_file(PROBE_SCR)
    with pytest.raises(Refused):
        await env.sd.rm(PROBE_SCR)
    assert env.stub.unlinked == []


async def test_a_removed_line_ends_the_own_probe_entry_and_a_later_put_starts_it_again(env):
    env.sd.records.probe_put(PROBE_SCR, "stock")
    env.sd.records.probe_removed(PROBE_SCR)
    await env.sd.records.refresh()
    assert env.sd.records.probe_entry(PROBE_SCR) is None
    env.sd.records.probe_put(PROBE_SCR, "link")
    await env.sd.records.refresh()
    assert env.sd.records.probe_entry(PROBE_SCR) == {"path": PROBE_SCR, "route": "link"}


async def test_an_own_probe_line_with_a_path_that_is_not_canonical_is_rejected_and_counted(env):
    env.rig.run.record({"event": "own_probe", "action": "put", "path": "sdmc:/3ds-mcp/probe/0MCPTEST//scr-a1b2c3d4-00000001.bin", "route": "stock"})
    await env.sd.records.refresh()
    assert env.sd.records.probe_entry(PROBE_SCR) is None and env.sd.records.rejected == 1


async def test_a_transcript_that_cannot_be_trusted_leaves_no_own_probe_entry(env):
    env.sd.records.probe_put(PROBE_SCR, "stock")
    env.rig.run.broken = "gap"
    await env.sd.records.refresh()
    assert env.sd.records.probe_entry(PROBE_SCR) is None and env.sd.records.problem
