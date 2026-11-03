"""Lane F adversarial pre-review: one failing test per finding (see docs/phase1/reviews/F-PREREVIEW.md).

Every test here is EXPECTED TO FAIL against lane F at 9bf1f42; it passes once the finding is fixed.
"""

from __future__ import annotations

import ftplib
import os
import time
from pathlib import Path

import pytest

from tests.fakes.files import SHOT_DIR, FakeVFileStub, build_sdfiles
from tests.fakes.manifests import FakeManifests
from tests.test_files_service import OWN, Env
from tests.test_files_tools import Setup
from threeds_mcp.config import config_dir
from threeds_mcp.files import ftpls
from threeds_mcp.files.records import TRANSCRIPT, read_transcript
from threeds_mcp.files.tools import _check_local
from threeds_mcp.files.vfile import VFileClient
from threeds_mcp.server.facade import Manifest, ProcessInfo
from threeds_mcp.server.results import Refused, Unknown

pytestmark = pytest.mark.anyio


@pytest.fixture
def s():
    setup = Setup()
    yield setup
    setup.stub.close()


@pytest.fixture
def env(tmp_path):
    e = Env(tmp_path)
    yield e
    e.close()


def manifest_env(tmp_path: Path, manifest: Manifest, files: dict[str, bytes] | None = None) -> Env:
    e = Env(tmp_path, files)
    e.rig.manifests = FakeManifests(manifest)
    e.sd = build_sdfiles(e.rig, e.stub)
    return e


# ---------------------------------------------------------------- decision 8: the host-file denylist
def _case_swapped_exists(path: Path) -> Path | None:
    """The same file under an upper-cased last directory name, or None on a case-sensitive volume."""
    swapped = path.parent.parent / path.parent.name.upper() / path.name
    return swapped if swapped.exists() and swapped != path else None


def test_F1_a_case_variant_of_a_secrets_directory_is_refused(tmp_path):
    """APFS/HFS+ are case-insensitive by default: ~/.SSH/id_x is ~/.ssh/id_x, but is_relative_to is a string test."""
    secret = Path.home() / ".ssh" / "id_x"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"private key")
    variant = _case_swapped_exists(secret)
    if variant is None:
        pytest.skip("case-sensitive volume")
    with pytest.raises(Refused):
        _check_local(str(variant), 1 << 20)


def test_F1b_a_case_variant_of_the_tools_own_config_dir_is_refused():
    cfg = config_dir()
    cfg.mkdir(parents=True, exist_ok=True)
    (cfg / "console.toml").write_text('host = "192.0.2.1"\n')
    variant = _case_swapped_exists(cfg / "console.toml")
    if variant is None:
        pytest.skip("case-sensitive volume")
    with pytest.raises(Refused):
        _check_local(str(variant), 1 << 20)


@pytest.mark.parametrize("relative", [
    ".netrc", ".git-credentials", ".npmrc", ".pypirc", ".gitconfig", ".config/gh/hosts.yml", ".kube/config",
    ".docker/config.json", "Library/Keychains/login.keychain-db", ".zsh_history", ".env",
])  # fmt: skip
def test_F2_other_secret_homes_are_refused(relative):
    """A denylist of four names misses the rest of the usual credential files; an allowlist does not."""
    secret = Path.home() / relative
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_bytes(b"token")
    with pytest.raises(Refused):
        _check_local(str(secret), 1 << 20)


def test_F3_a_hard_link_to_a_secret_is_refused(tmp_path):
    secret = Path.home() / ".ssh" / "id_x"
    secret.parent.mkdir(parents=True)
    secret.write_bytes(b"private key")
    link = tmp_path / "innocent.txt"
    os.link(secret, link)
    with pytest.raises(Refused):
        _check_local(str(link), 1 << 20)


# ---------------------------------------------------------------- rule 7: the reconnect pause
def test_F4_a_reconnect_after_close_still_waits_for_luma_to_free_the_port():
    """close() (every error path in the service calls it) clears the socket, so reconnect() thinks it had no
    connection and skips the 0.2 s pause that probe/rsp.py documents ('connect too soon and it is dropped')."""
    stub = FakeVFileStub({"sdmc:/3ds-mcp/a": b"x"})
    try:
        stamps: list[float] = []

        def timed_connect(host, port, timeout):
            stamps.append(time.monotonic())
            return stub.connect(host, port, timeout)

        client = VFileClient("127.0.0.1", connect=timed_connect, pause_s=0.3)
        client.stat("sdmc:/3ds-mcp/a")
        closed_at = time.monotonic()
        client.close()
        client.stat("sdmc:/3ds-mcp/a")
        assert stamps[1] - closed_at >= 0.28
    finally:
        stub.close()


# ---------------------------------------------------------------- the transcript reader
@pytest.mark.parametrize("junk", [b"\xff\xfe not utf-8\n", b"\xe2\x82\n", b"[" * 200000 + b"\n"], ids=["bad-utf8", "cut-utf8", "deep"])
def test_F5_a_corrupt_transcript_is_skipped_not_fatal(tmp_path, junk):
    good = b'{"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/a"}\n'
    (tmp_path / TRANSCRIPT).write_bytes(good + junk + good)
    entries = read_transcript(str(tmp_path))  # must not raise
    assert len(entries) == 2


async def test_F5b_a_cut_multibyte_character_in_the_transcript_does_not_break_every_file_tool(env):
    (env.folder / TRANSCRIPT).write_bytes(b'{"event": "x"}\n\xe2\x82')  # a torn write at a crash
    assert await env.sd.exists(f"{SHOT_DIR}/a_top.bmp") is False  # any path that reaches the own-shot lookup


# ---------------------------------------------------------------- rm
class ForgedReader:
    def __init__(self, *paths: str) -> None:
        self.paths = paths

    def __call__(self, folder: str):
        return [{"event": "own_file", "action": "created", "path": p} for p in self.paths]


async def test_F6_rm_rechecks_a_recorded_path_against_the_write_policy(tmp_path):
    """The record is trusted blindly: a line naming sdmc:/luma/config.ini makes rm delete it."""
    e = Env(tmp_path, {"sdmc:/luma/config.ini": b"[meta]"})
    try:
        e.sd = build_sdfiles(e.rig, e.stub, record_reader=ForgedReader("sdmc:/luma/config.ini"))
        with pytest.raises(Refused):
            await e.sd.rm("sdmc:/luma/config.ini")
        assert "sdmc:/luma/config.ini" in e.stub.files
    finally:
        e.close()


async def test_F6b_rm_deletes_the_spelling_the_caller_named_not_a_case_folded_cousin(tmp_path):
    """key() is casefold(), which maps U+00DF to 'ss'; a recorded non-canonical name then matches a different file."""
    e = Env(tmp_path, {"sdmc:/3ds-mcp/ß.txt": b"a", "sdmc:/3ds-mcp/ss.txt": b"b"})
    try:
        e.sd = build_sdfiles(e.rig, e.stub, record_reader=ForgedReader("sdmc:/3ds-mcp/ß.txt"))
        with pytest.raises(Refused):
            await e.sd.rm("sdmc:/3ds-mcp/ss.txt")
        assert set(e.stub.unlinked) == set()
    finally:
        e.close()


# ---------------------------------------------------------------- put safety
async def test_F7_sav_guard_matches_the_8_character_osdata_name(tmp_path):
    """osdata gives 8-character names; a manifest process_name longer than that never equals a running name."""
    sav = "sdmc:/saves/game.sav"
    e = manifest_env(tmp_path, Manifest("game", "0004000000000002", "GAMELONGNAME", writable=("sdmc:/saves/",), saves=(sav,)),
                     {sav: b"SAVEDATA"})  # fmt: skip
    try:
        e.stub.dirs.add("sdmc:/saves")
        e.rig.gdb.process_list = [ProcessInfo(5, "GAMELONG")]
        with pytest.raises(Refused, match="running"):
            await e.sd.put(sav, b"NEWSAVE!")
    finally:
        e.close()


async def test_F8_any_file_in_a_saves_path_is_guarded_while_its_app_runs(tmp_path):
    """Only the '.sav' suffix is guarded; a .srm/.dsv/.bin save in the manifest's saves path is not."""
    srm = "sdmc:/saves/game.srm"
    e = manifest_env(tmp_path, Manifest("game", "0004000000000002", "GAME", writable=("sdmc:/saves/",), saves=("sdmc:/saves/",)),
                     {srm: b"SAVEDATA"})  # fmt: skip
    try:
        e.stub.dirs.add("sdmc:/saves")
        e.rig.gdb.process_list = [ProcessInfo(5, "GAME")]
        with pytest.raises(Refused, match="running"):
            await e.sd.put(srm, b"NEWSAVE!")
    finally:
        e.close()


@pytest.mark.parametrize("target", ["sdmc:/boot.firm", "sdmc:/BOOT.FIRM"])
async def test_F9_a_manifest_cannot_make_the_cfw_payload_writable(tmp_path, target):
    """NEVER_WRITE lists only luma and Nintendo 3DS; boot.firm is Luma itself."""
    e = manifest_env(tmp_path, Manifest("m", "0004000000000001", "MYAPP", writable=("sdmc:/boot.firm",)))
    try:
        with pytest.raises(Refused):
            await e.sd.put(target, b"x")
        assert e.stub.log == []
    finally:
        e.close()


async def test_F10_the_prefix_directory_itself_is_not_a_writable_file_name(env):
    """is_under(p, p) is true, so a put to 'sdmc:/3ds-mcp' on a card without that folder creates a FILE with its name."""
    for d in ("sdmc:/3ds-mcp/testapp", "sdmc:/3ds-mcp"):
        env.stub.dirs.discard(d)
    with pytest.raises(Refused):
        await env.sd.put("sdmc:/3ds-mcp", b"x")
    assert "sdmc:/3ds-mcp" not in env.stub.files


async def test_F11_an_interrupted_write_of_a_new_file_still_records_the_file_as_own(env):
    """The file exists on the card (partial) but is never recorded, so rm refuses to clean it up."""
    env.stub.drop_after_pwrites = 2
    with pytest.raises(Unknown):
        await env.sd.put(OWN, b"q" * 3000)
    assert OWN in env.stub.files
    assert env.sd.records.is_own_file(OWN)


async def test_F11b_an_interrupted_overwrite_names_the_backup_and_is_in_the_transcript(env):
    """Unknown carries no backup path and no 'put' line reaches the transcript: the only copy of the old bytes is
    in <run>/backups/ and nothing says so."""
    env.stub.files[OWN] = b"old content"
    env.stub.drop_after_pwrites = 2
    with pytest.raises(Unknown) as caught:
        await env.sd.put(OWN, b"q" * 3000)
    assert "backups" in caught.value.text
    assert any(entry.get("event") == "put" and entry.get("backup") for entry in env.rig.run.entries)


# ---------------------------------------------------------------- caps
async def test_F12_get_over_the_cap_is_refused_while_reading(env):
    """Luma's stat has no size (tio.c), so nothing can be refused before the first byte: the meter stops the read just
    past the cap (a 300 KB file costs about the cap of console time before the refusal)."""
    env.stub.files[OWN] = b"z" * 300_000
    with pytest.raises(Refused):
        await env.sd.get(OWN)
    reads = [line for line in env.stub.log if line.startswith("vFile:pread")]
    assert reads and len(reads) < 600  # judged while reading (Luma's stat has no size): it stops just past the cap


# ---------------------------------------------------------------- ls
class _FakeFTP:
    names: list[str] = []

    def __init__(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def connect(self, *args):
        pass

    def login(self):
        pass

    def retrlines(self, cmd, callback):
        """F15 changed the lister to stream NLST through retrlines (a total deadline and an entry cap)."""
        for name in self.names:
            callback(name)

    def close(self):
        pass


def test_F14_ftp_listing_names_are_sanitised(monkeypatch):
    """Entries come off the card unchecked: '.'/'..', control characters (escape sequences) and over-long names
    reach the model as is."""
    _FakeFTP.names = ["/3ds-mcp/.", "/3ds-mcp/..", "/3ds-mcp/a\x1b[31mred", "/3ds-mcp/x/..", "/3ds-mcp/ok.txt", "/3ds-mcp/" + "n" * 4000]
    monkeypatch.setattr(ftplib, "FTP", _FakeFTP)
    names = ftpls.FtplibLister("127.0.0.1").list_dir("/3ds-mcp")
    assert "." not in names and ".." not in names
    assert all(name.isprintable() and len(name) <= 255 for name in names)


async def test_F15_a_truncated_listing_says_so(s):
    s.rig.gdb.process_list = [ProcessInfo(9, "ftpd")]
    s.lister.listing["/3ds-mcp"] = [f"f{i}" for i in range(ftpls.MAX_ENTRIES)]
    result = await s.h.call("n3ds_ls", path="sdmc:/3ds-mcp")
    text = result.content[0].text
    assert "truncated" in text.lower() or "more" in text.lower()


async def test_F16_ls_turns_a_dead_process_list_into_a_refusal_not_a_raw_error(env):
    async def broken():
        raise OSError("gdb down")

    env.rig.gdb.processes = broken
    with pytest.raises(Refused):
        await env.sd.ls("sdmc:/3ds-mcp")
