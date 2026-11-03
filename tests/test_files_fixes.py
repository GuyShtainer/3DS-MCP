"""Lane F fixes after the pre-review (docs/phase1/reviews/F-PREREVIEW.md, "Fixes"): put_sources, the inode-checked
read, the single put meter, the never-write zones, the transcript reader, listings and the long-get queue."""

from __future__ import annotations

import ftplib
import os
import threading
import time
from pathlib import Path

import anyio
import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeLister, FakeVFileStub, build_sdfiles, open_run
from tests.fakes.manifests import FakeManifests
from tests.server_helpers import CALIBRATED, Harness, console_specs
from tests.test_files_prereview import ForgedReader, manifest_env
from tests.test_files_service import OWN, Env
from threeds_mcp import cli
from threeds_mcp.config import ConsoleConfig, config_dir, read_console_config, state_dir, write_console_config
from threeds_mcp.files import build_file_tools, ftpls, local
from threeds_mcp.files.meter import Meter, TimedOut
from threeds_mcp.files.policy import NEVER_WRITE, NEVER_WRITE_NAMES, never_write
from threeds_mcp.files.records import TRANSCRIPT, read_transcript
from threeds_mcp.files.vfile import RECONNECT_PAUSE_S, VFileClient
from threeds_mcp.server.app import assemble
from threeds_mcp.server.facade import Manifest, ProcessInfo
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

CAP = 1 << 20


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


def _host_dir(tmp_path: Path, name: str = "payloads") -> Path:
    directory = tmp_path / name
    directory.mkdir()
    return directory


# ---------------------------------------------------------------- F1-F3: the put_sources allowlist
def test_a_file_in_a_put_source_is_read_and_one_outside_every_source_is_refused(tmp_path):
    source = _host_dir(tmp_path)
    (source / "a.bin").write_bytes(b"payload")
    (tmp_path / "other.bin").write_bytes(b"x")
    assert local.read_local(str(source / "a.bin"), CAP, sources=[str(source)]) == b"payload"
    with pytest.raises(Refused, match="put_sources"):
        local.read_local(str(tmp_path / "other.bin"), CAP, sources=[str(source)])
    with pytest.raises(Refused, match="put_sources"):
        local.read_local(str(source / "a.bin"), CAP)  # no source at all: only the run folder works


def test_the_run_folder_is_always_a_source(tmp_path):
    run = _host_dir(tmp_path, "run")
    (run / "x.bin").write_bytes(b"in the run folder")
    assert local.read_local(str(run / "x.bin"), CAP, run_folder=run) == b"in the run folder"


def test_a_sibling_directory_with_the_same_prefix_is_not_inside_a_source(tmp_path):
    source = _host_dir(tmp_path, "src")
    sibling = _host_dir(tmp_path, "src-evil")
    (sibling / "a").write_bytes(b"x")
    with pytest.raises(Refused):
        local.read_local(str(sibling / "a"), CAP, sources=[str(source)])


def test_the_denylist_still_applies_inside_a_source_and_compares_case_insensitively(tmp_path):
    home = Path.home()
    for relative in (".ssh/id_x", ".SSH/id_x", ".Config/3ds-mcp/console.toml", ".Claude/settings.json", ".NETRC"):
        # nothing needs to exist: the name alone is refused, on any filesystem
        with pytest.raises(Refused, match="does not read"):
            local.read_local(str(home / relative), CAP, sources=[str(home)])
    state = state_dir()
    with pytest.raises(Refused, match="state directory"):
        local.read_local(str(state / "calibration.toml"), CAP, sources=[str(state)])
    with pytest.raises(Refused, match="config directory"):
        local.read_local(str(config_dir() / "console.toml"), CAP, sources=[str(config_dir())])


def test_a_symlink_out_of_a_source_to_a_secret_is_refused(tmp_path):
    source = _host_dir(tmp_path)
    secret = Path.home() / ".ssh" / "id_x"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"private key")
    (source / "innocent").symlink_to(secret)
    with pytest.raises(Refused, match="does not read"):
        local.read_local(str(source / "innocent"), CAP, sources=[str(source)])


def test_a_hard_linked_file_inside_a_source_is_refused(tmp_path):
    source = _host_dir(tmp_path)
    (source / "a").write_bytes(b"x")
    os.link(source / "a", source / "b")
    with pytest.raises(Refused, match="hard links"):
        local.read_local(str(source / "b"), CAP, sources=[str(source)])


def test_the_open_uses_o_nofollow_and_a_fstat_inode_check_closes_the_race(tmp_path, monkeypatch):
    source = _host_dir(tmp_path)
    target = source / "a.bin"
    target.write_bytes(b"checked")
    spare = source / "spare.bin"
    spare.write_bytes(b"swapped in after the check")
    seen_flags = []
    real_open = os.open

    def swapping_open(path, flags, *args):
        seen_flags.append(flags)
        os.replace(spare, path)  # another inode takes the name between the lstat and the open
        return real_open(path, flags, *args)

    monkeypatch.setattr(local, "_open", swapping_open)
    with pytest.raises(Refused, match="changed between"):
        local.read_local(str(target), CAP, sources=[str(source)])
    assert seen_flags and seen_flags[0] & os.O_NOFOLLOW


def test_a_symlink_swapped_in_after_the_check_fails_the_open(tmp_path, monkeypatch):
    source = _host_dir(tmp_path)
    target = source / "a.bin"
    target.write_bytes(b"checked")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.write_bytes(b"not in a source")
    real_open = os.open

    def linking_open(path, flags, *args):
        os.unlink(path)
        os.symlink(elsewhere, path)
        return real_open(path, flags, *args)

    monkeypatch.setattr(local, "_open", linking_open)
    with pytest.raises(Refused, match="cannot open"):
        local.read_local(str(target), CAP, sources=[str(source)])


def test_the_name_the_os_gives_the_open_descriptor_is_checked_again(tmp_path):
    source = _host_dir(tmp_path)
    (source / "a.bin").write_bytes(b"x")
    with pytest.raises(Refused, match="outside"):
        local.read_local(str(source / "a.bin"), CAP, sources=[str(source)], fd_path=lambda fd: "/tmp/somewhere/else")
    assert local.read_local(str(source / "a.bin"), CAP, sources=[str(source)], fd_path=lambda fd: None) == b"x"


def test_a_file_over_half_the_cap_is_refused_before_it_is_read(tmp_path):
    source = _host_dir(tmp_path)
    (source / "big").write_bytes(b"x" * 101)
    with pytest.raises(Refused, match="largest put is 100"):
        local.read_local(str(source / "big"), 200, sources=[str(source)])


def test_put_sources_round_trips_through_console_toml_and_setup_keeps_it(tmp_path):
    path = tmp_path / "console.toml"
    write_console_config(ConsoleConfig("127.0.0.1", put_sources=("/srv/payloads", "/tmp/a")), path)
    assert read_console_config(path).put_sources == ("/srv/payloads", "/tmp/a")
    write_console_config(ConsoleConfig("127.0.0.1"), path)
    assert read_console_config(path).put_sources == ()
    path.write_text('host = "127.0.0.1"\nput_sources = "nope"\n')
    with pytest.raises(Exception, match="put_sources"):
        read_console_config(path)
    write_console_config(ConsoleConfig("192.0.2.9", put_sources=("/srv/p",), read_paths=("sdmc:/3ds/x",)))
    assert cli.main(["setup", "--host", "192.0.2.10"]) == 0
    kept = read_console_config()
    assert kept.host == "192.0.2.10" and kept.put_sources == ("/srv/p",) and kept.read_paths == ("sdmc:/3ds/x",)


async def test_n3ds_put_reads_put_sources_from_console_toml(tmp_path):
    from tests.test_files_tools import Setup

    s = Setup()
    try:
        source = _host_dir(tmp_path)
        (source / "p.bin").write_bytes(b"from a source")
        refused = await s.h.text("n3ds_put", local=str(source / "p.bin"), path="sdmc:/3ds-mcp/p.bin")
        assert refused.startswith("REFUSED") and "put_sources" in refused
        write_console_config(ConsoleConfig("127.0.0.1", put_sources=(str(source),)))
        assert (await s.h.text("n3ds_put", local=str(source / "p.bin"), path="sdmc:/3ds-mcp/p.bin")).startswith("OK")
        assert s.stub.files["sdmc:/3ds-mcp/p.bin"] == b"from a source"
    finally:
        s.stub.close()


# ---------------------------------------------------------------- F4: the pause
def test_the_reconnect_pause_is_the_probe_value():
    assert RECONNECT_PAUSE_S == 0.2


def test_a_reconnect_after_the_max_opens_limit_also_waits():
    stub = FakeVFileStub({"sdmc:/3ds-mcp/a": b"x"})
    try:
        stamps: list[float] = []

        def timed_connect(host, port, timeout):
            stamps.append(time.monotonic())
            return stub.connect(host, port, timeout)

        client = VFileClient("127.0.0.1", connect=timed_connect, pause_s=0.15, max_opens=1)
        client.read_file("sdmc:/3ds-mcp/a", lambda n: None)
        client.read_file("sdmc:/3ds-mcp/a", lambda n: None)  # the second open reconnects first
        assert len(stamps) == 2
    finally:
        stub.close()


# ---------------------------------------------------------------- F13: one meter
def test_a_request_stall_is_cut_by_the_budget_not_by_the_socket_timeout():
    stub = FakeVFileStub({"sdmc:/3ds-mcp/a": b"x"})
    try:
        stub.delays["fstat"] = 1.5
        client = VFileClient("127.0.0.1", connect=stub.connect, pause_s=0.0, timeout=5.0)
        client.budget = Meter(1000, 0.3, time.monotonic)
        started = time.monotonic()
        with pytest.raises(OSError):
            client.stat("sdmc:/3ds-mcp/a")
        assert time.monotonic() - started < 1.0  # not 5 s
        client.close()
        time.sleep(0.4)
        with pytest.raises(TimedOut):  # and once the deadline passed no request is sent at all
            client.stat("sdmc:/3ds-mcp/a")
    finally:
        stub.close()


class ClockFrom:
    """Time stands still until ``trigger()`` is true, then every reading is 40 s later."""

    def __init__(self, trigger) -> None:
        self.trigger, self.now = trigger, 0.0

    def __call__(self) -> float:
        if self.trigger():
            self.now += 40.0
        return self.now


async def test_a_restore_that_cannot_finish_in_the_budget_is_unknown_and_names_the_backup(tmp_path):
    e = Env(tmp_path, {OWN: b"old bytes"})
    try:
        e.stub.corrupt_readbacks = 1  # the read-back of the new bytes is wrong, so the put must restore
        sd = build_sdfiles(e.rig, e.stub, mono=ClockFrom(lambda: e.stub._pwrites >= 2))  # one 600-byte pwrite, then time runs out in the restore write
        with pytest.raises(Unknown) as caught:
            await sd.put(OWN, b"n" * 600)
        assert "restore" in caught.value.text and "backups" in caught.value.text
        line = [x for x in e.rig.run.entries if x.get("event") == "put"][-1]
        assert line["outcome"] == "unknown" and line["backup"] and line["backup_sha1"]
    finally:
        e.close()


async def test_the_restore_bytes_are_reserved_before_the_first_write(tmp_path):
    e = Env(tmp_path, calibration="[params]\nvfile_throughput_bps = 1000\n")  # cap 30000
    try:
        e.stub.files[OWN] = b"o" * 8000
        with pytest.raises(Refused, match="restore"):
            await e.sd.put(OWN, b"n" * 5000)  # 8000 + 2 x 5000 + 2 x 8000 = 34000 > 30000
        assert e.stub._pwrites == 0
        await e.sd.put(OWN, b"n" * 1000)  # 8000 + 2000 + 16000 = 26000 fits
        assert e.stub.files[OWN] == b"n" * 1000
    finally:
        e.close()


async def test_the_whole_put_shares_one_byte_count(env):
    env.stub.files[OWN] = b"old"
    await env.sd.put(OWN, b"n" * 700)
    assert env.sd.last_put.moved_bytes == 3 + 700 + 700  # back-up read + write + read-back


# ---------------------------------------------------------------- F11: every put leaves a transcript line
async def _put_lines(env) -> list[dict]:
    return [x for x in env.rig.run.entries if x.get("event") == "put"]


async def test_every_put_outcome_leaves_a_transcript_line(env):
    env.stub.files[OWN] = b"previous"
    env.stub.corrupt_readbacks = 1
    with pytest.raises(Exception, match="did not match"):
        await env.sd.put(OWN, b"second")
    await env.sd.put("sdmc:/3ds-mcp/fresh.txt", b"fine")
    with pytest.raises(Refused):
        await env.sd.put("sdmc:/luma/config.ini", b"x")
    lines = await _put_lines(env)
    assert [x["outcome"] for x in lines] == ["mismatch_restored", "ok", "refused"]
    assert lines[0]["backup"] and lines[0]["backup_sha1"] and lines[0]["created"] is False
    assert lines[1]["sha1"] and lines[1]["readback_sha1"] == lines[1]["sha1"] and lines[1]["created"] is True


async def test_a_new_file_removed_after_a_mismatch_is_no_longer_own(env):
    env.stub.corrupt_readbacks = 1
    with pytest.raises(Exception, match="removed"):
        await env.sd.put(OWN, b"never stays")
    assert OWN not in env.stub.files and not env.sd.records.is_own_file(OWN)


# ---------------------------------------------------------------- F9 / F10: the zones
NEVER_PATHS = [
    "sdmc:/luma/config.ini", "sdmc:/LUMA/payloads/x.firm", "sdmc:/Nintendo 3DS/id0/x", "sdmc:/nintendo 3ds/x",
    "sdmc:/boot.firm", "sdmc:/BOOT.3DSX", "sdmc:/payload.bin", "sdmc:/anything", "sdmc:/apps/boot.firm",
    "sdmc:/3ds-mcp/Boot.3dsx", "sdmc:/3ds-mcp/deep/er/BOOT.FIRM",
]  # fmt: skip


@pytest.mark.parametrize("target", NEVER_PATHS)
async def test_F9_every_never_write_path_is_refused_even_when_a_manifest_lists_it(tmp_path, target):
    e = manifest_env(tmp_path, Manifest("m", "0004000000000001", "MYAPP",
                     writable=("sdmc:/luma/", "sdmc:/Nintendo 3DS/", "sdmc:/boot.firm", "sdmc:/apps/", "sdmc:/3ds-mcp/")))  # fmt: skip
    try:
        assert never_write(target)
        with pytest.raises(Refused):
            await e.sd.put(target, b"x")
        assert e.stub.log == []
    finally:
        e.close()


def test_the_never_write_constants_and_what_they_cover():
    assert NEVER_WRITE_NAMES == ("boot.firm", "boot.3dsx")
    for zone in NEVER_WRITE:
        assert never_write(zone + "/a") and never_write(zone.upper() + "/a/b")
    assert not never_write("sdmc:/apps/game.bin") and not never_write("sdmc:/3ds-mcp/a.txt")


async def test_F10_a_manifest_directory_itself_is_not_a_writable_file_name(tmp_path):
    e = manifest_env(tmp_path, Manifest("m", "0004000000000001", "MYAPP", writable=("sdmc:/apps/",)))
    try:
        with pytest.raises(Refused):
            await e.sd.put("sdmc:/apps", b"x")
        e.stub.dirs.add("sdmc:/apps")
        await e.sd.put("sdmc:/apps/ok.bin", b"ok")
        assert e.stub.files["sdmc:/apps/ok.bin"] == b"ok"
    finally:
        e.close()


# ---------------------------------------------------------------- F7 / F8: the running-app guard
async def test_F7_a_process_with_another_name_does_not_block_a_save_put(tmp_path):
    sav = "sdmc:/saves/game.sav"
    e = manifest_env(tmp_path, Manifest("game", "0004000000000002", "GAMELONGNAME", writable=("sdmc:/saves/",), saves=(sav,)),
                     {sav: b"SAVEDATA"})  # fmt: skip
    try:
        e.stub.dirs.add("sdmc:/saves")
        e.rig.gdb.process_list = [ProcessInfo(5, "OTHERAPP"), ProcessInfo(6, "gamelong")]  # case-folded match is a hit
        with pytest.raises(Refused, match="running"):
            await e.sd.put(sav, b"NEWSAVE!")
        e.rig.gdb.process_list = [ProcessInfo(5, "OTHERAPP")]
        await e.sd.put(sav, b"NEWSAVE!")
    finally:
        e.close()


# ---------------------------------------------------------------- F5 / F6: the transcript
def test_the_reader_counts_what_it_skips_and_reads_only_the_tail(tmp_path):
    good = b'{"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/a"}\n'
    junk = b"\xff\xfe\n" + b"[" * 70000 + b"\n" + b'{"event": "own_file", "path": [[[\n' + b'{"event": "other"}\n'
    (tmp_path / TRANSCRIPT).write_bytes(good + junk + good)
    entries = read_transcript(str(tmp_path))
    assert len(entries) == 2 and entries.skipped == 3 and not entries.truncated
    tail = read_transcript(str(tmp_path), max_bytes=len(good) + 10)
    assert tail.truncated and len(tail) == 1 and tail.skipped >= 1


def test_deep_nesting_inside_the_line_limit_does_not_raise(tmp_path):
    line = b'{"event": "own_file", "x": ' + b"[" * 30000 + b"]" * 30000 + b"}\n"
    (tmp_path / TRANSCRIPT).write_bytes(line)
    entries = read_transcript(str(tmp_path))
    assert len(entries) + entries.skipped == 1


async def test_the_transcript_is_read_in_a_worker_thread_and_the_skip_count_is_exposed(tmp_path):
    e = Env(tmp_path)
    try:
        threads = []

        def reader(folder):
            threads.append(threading.current_thread())
            entries = read_transcript(folder)
            return entries

        (e.folder / TRANSCRIPT).write_bytes(b"\xff\xfe torn\n")
        e.sd = build_sdfiles(e.rig, e.stub, record_reader=reader)
        await e.sd.exists(OWN)
        assert threads and threads[0] is not threading.main_thread()
        assert e.sd.transcript_skipped == 1
    finally:
        e.close()


async def test_a_recorded_non_ascii_or_non_canonical_path_is_ignored_and_counted(tmp_path):
    e = Env(tmp_path, {"sdmc:/3ds-mcp/ss.txt": b"b"})
    try:
        e.sd = build_sdfiles(e.rig, e.stub, record_reader=ForgedReader("sdmc:/3ds-mcp/ß.txt", "sdmc:/3DS-MCP/ss.txt", "sdmc:/3ds-mcp//ss.txt"))
        with pytest.raises(Refused):
            await e.sd.rm("sdmc:/3ds-mcp/ss.txt")
        assert e.sd.records.rejected == 3 and e.stub.unlinked == []
    finally:
        e.close()


async def test_rm_unlinks_the_spelling_the_caller_named(env):
    await env.sd.put(OWN, b"ours")
    assert await env.sd.rm("sdmc:/3DS-MCP/NOTES.TXT") is True
    assert env.stub.unlinked == ["sdmc:/3ds-mcp/notes.txt"]  # the fake card is case-insensitive like FAT


# ---------------------------------------------------------------- F12: stat has no size, the cap is enforced while reading
async def test_a_get_under_the_cap_works_against_luma_s_byte_exact_stat_reply(env):
    env.stub.files[OWN] = b"z" * 1000  # the fake's stat body is "F0;" repeated, like Luma's: nothing in it is a size
    assert await env.sd.get(OWN) == b"z" * 1000


async def test_a_file_over_the_cap_is_refused_while_reading_with_the_same_result_kind(env):
    env.stub.files[OWN] = b"z" * 300_000
    with pytest.raises(Refused, match="larger than the transfer cap") as caught:
        await env.sd.get(OWN)
    assert caught.value.reason is Reason.BAD_ARGUMENT
    assert [line for line in env.stub.log if line.startswith("vFile:pread")]  # it had to read to find out


def test_no_code_path_reads_a_stat_size_or_folder_flag():
    import re
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    hits = []
    for folder in ("threeds_mcp", "probe", "tools"):
        for path in (root / folder).rglob("*.py"):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if re.search(r"\b(found|parent_found|stat\w*)\.(size|is_dir)\b", line) and "Path(" not in line:
                    hits.append(f"{path.relative_to(root)}:{number}: {line.strip()}")
    assert not hits, hits
    from threeds_mcp.files.vfile import StatResult
    assert [f for f in StatResult.__dataclass_fields__] == ["exists"]


# ---------------------------------------------------------------- F14 / F15: listings
def test_sanitise_name_strips_escapes_marks_changes_and_is_idempotent():
    assert ftpls.sanitise_name("/d/ok.txt") == "ok.txt"
    assert ftpls.sanitise_name("/d/..") is None and ftpls.sanitise_name(".") is None
    altered = ftpls.sanitise_name("a\x1b[31mred\x07")
    assert altered == "ared" + ftpls.NAME_ALTERED
    assert ftpls.sanitise_name(altered) == altered
    long_name = ftpls.sanitise_name("n" * 1000)
    assert len(long_name) == 255 and long_name.endswith(ftpls.NAME_ALTERED)
    assert ftpls.sanitise_name("\x1b\x07") == ftpls.NAME_ALTERED.strip()


class _EndlessFTP:
    """An ftpd that never stops listing."""

    sent = 0
    delay = 0.0

    def connect(self, *args):
        pass

    def login(self):
        pass

    def retrlines(self, cmd, callback):
        while True:
            _EndlessFTP.sent += 1
            time.sleep(_EndlessFTP.delay)
            callback(f"/d/f{_EndlessFTP.sent}")

    def close(self):
        pass


def test_the_lister_stops_at_the_cap_and_says_it_was_cut(monkeypatch):
    _EndlessFTP.sent, _EndlessFTP.delay = 0, 0.0
    monkeypatch.setattr(ftplib, "FTP", _EndlessFTP)
    listing = ftpls.FtplibLister("127.0.0.1").list_dir("/d")
    assert len(listing) == ftpls.MAX_ENTRIES and listing.truncated and listing.seen == ftpls.MAX_ENTRIES + 1
    assert _EndlessFTP.sent == ftpls.MAX_ENTRIES + 1


def test_a_dripping_listing_hits_the_total_deadline(monkeypatch):
    _EndlessFTP.sent, _EndlessFTP.delay = 0, 0.02
    monkeypatch.setattr(ftplib, "FTP", _EndlessFTP)
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        ftpls.FtplibLister("127.0.0.1", total_s=0.2).list_dir("/d")
    assert time.monotonic() - started < 2.0


async def test_ls_reports_a_cut_listing_with_the_count_seen(tmp_path):
    from tests.test_files_tools import Setup

    s = Setup()
    try:
        s.rig.gdb.process_list = [ProcessInfo(9, "ftpd")]
        cut = ftpls.Listing([f"f{i}" for i in range(ftpls.MAX_ENTRIES)])
        cut.truncated, cut.seen = True, ftpls.MAX_ENTRIES + 1
        s.lister.listing["/3ds-mcp"] = cut
        text = await s.h.text("n3ds_ls", path="sdmc:/3ds-mcp")
        assert '"truncated": true' in text and f'"seen": {ftpls.MAX_ENTRIES + 1}' in text
        s.lister.listing["/3ds-mcp"] = [".", "..", "a\x1b[1mb", "ok"]
        text = await s.h.text("n3ds_ls", path="sdmc:/3ds-mcp")
        assert '"truncated": false' in text and "\\u001b" not in text and "ok" in text
    finally:
        s.stub.close()


# ---------------------------------------------------------------- calibration bound
def test_vfile_throughput_has_an_upper_bound(tmp_path):
    assert not loaded(tmp_path / "a", "[params]\nvfile_throughput_bps = 262144\n").inert
    too_fast = loaded(tmp_path / "b", "[params]\nvfile_throughput_bps = 1000000000\n")
    assert too_fast.inert and "vfile_throughput_bps" in too_fast.reason


# ---------------------------------------------------------------- R2-M5: an input call waits for a long get
async def test_an_input_call_queued_during_a_long_get_waits_until_the_transfer_ends(tmp_path):
    where = state_dir()
    stub = FakeVFileStub({OWN: b"g" * 3000})
    stub.delays["pread"] = 0.12
    rig = make_rig(loaded(where, CALIBRATED))
    open_run(rig, where / "runs" / "r1")
    sd = build_sdfiles(rig, stub, lister=FakeLister())
    registry, gate = assemble(rig.console, identity=ServerIdentity(4711, "test", "KQZT"),
                              extra_specs=[*build_file_tools(rig.console, sd), *console_specs()], directory=where)  # fmt: skip
    h = Harness(rig, registry, gate, registry.build_mcp())
    order: list[str] = []

    async def on_play(guard, number):
        order.append("play")

    rig.guard.on_play = on_play

    async def get():
        await h.call("n3ds_get", path=OWN)
        order.append("get_done")

    async def press():
        await h.call("n3ds_t_press")

    try:
        async with anyio.create_task_group() as tg:
            tg.start_soon(get)
            while not any(line.startswith("vFile:pread") for line in stub.log):
                await anyio.sleep(0.01)  # the get is mid-transfer, holding the console mutex
            tg.start_soon(press)
            while rig.fence.consumed.count("n3ds_t_press") == 0:
                await anyio.sleep(0.005)
            await anyio.sleep(0.15)
            assert rig.guard.plays == []  # queued, nothing sent
        assert order == ["get_done", "play"]
    finally:
        stub.close()


@pytest.mark.parametrize("target", [
    "sdmc:/3ds-mcp/testapp/boot.txt", "sdmc:/3DS-MCP/TESTAPP/BOOT.TXT", "sdmc:/3ds-mcp/testapp/Edges.csv",
    "sdmc:/3ds-mcp/frames.csv", "sdmc:/apps/m/run.log",
])  # fmt: skip
async def test_logs_are_never_written_or_removed(tmp_path, target):
    e = manifest_env(tmp_path, Manifest("m", "0004000000000001", "MYAPP", writable=("sdmc:/apps/", "sdmc:/3ds-mcp/"),
                                        logs=("sdmc:/apps/m/run.log",)), {target: b"evidence"})  # fmt: skip
    try:
        e.stub.dirs.update({"sdmc:/apps", "sdmc:/apps/m"})
        with pytest.raises(Refused, match="log the app writes"):
            await e.sd.put(target, b"forged")
        e.sd = build_sdfiles(e.rig, e.stub, record_reader=ForgedReader(*{target.replace("3DS-MCP", "3ds-mcp")}))
        with pytest.raises(Refused, match="log the app writes"):
            await e.sd.rm(target)
        assert e.stub.files[target] == b"evidence" and e.stub.unlinked == []
    finally:
        e.close()
