"""Lane H2: ``put_new`` / ``get_probe_answer`` and the probe-tree policy against the socket-level fake vFile, and
review 2 M6 (a lost open reply is UNKNOWN for Phase 1's ``put`` too)."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.fakes.calibration import loaded
from tests.fakes.console import make_rig
from tests.fakes.files import FakeVFileStub, build_sdfiles, open_run
from threeds_mcp.files.service import FilesFailed, ProbeNameTaken, SdFiles
from threeds_mcp.files.vfile import O_CREAT, O_EXCL, O_WRONLY
from threeds_mcp.server.results import Reason, Refused, Unknown

pytestmark = pytest.mark.anyio

FOLDER = "sdmc:/3ds-mcp/probe/0MCPTEST"
REQ = f"{FOLDER}/req-a1b2c3d4-00000001.bin"
GO = f"{FOLDER}/go-a1b2c3d4-00000001-00000000-be542512"
RSP = f"{FOLDER}/rsp-a1b2c3d4-00000001.bin"
BOOT = f"{FOLDER}/boot.txt"
REQUEST = bytes(range(64))
OWN = {"session": 0xA1B2C3D4, "seq": 1, "proc8": "0MCPTEST"}  # the caller's own session, seq and folder (review m9)


class ExclStub(FakeVFileStub):
    """The fake vFile with ``O_EXCL`` (an existing name answers ``F-1,17``) and Luma's create-before-reply: ``drop_open_of``
    paths are created / truncated and then the connection is dropped without a reply."""

    def __init__(self, files=None) -> None:
        super().__init__(files)
        self.dirs |= {"sdmc:/3ds-mcp/probe", FOLDER}
        self.drop_open_of: set[str] = set()
        self.refuse_excl_of: set[str] = set()
        self.exclusive_opens: list[str] = []

    def _open(self, args: bytes, state: dict):  # type: ignore[no-untyped-def]
        hex_path, flags_text, _mode = args.decode().split(",")
        path, flags = self._norm("sdmc:" + bytes.fromhex(hex_path).decode()), int(flags_text, 16)  # the wire path has no scheme
        if flags & O_EXCL:
            self.exclusive_opens.append(path)
            if self._entry(path) is not None or path in self.refuse_excl_of:
                return b"F-1,11"
        reply = super()._open(args, state)
        return None if path in self.drop_open_of else reply


@pytest.fixture
def env(tmp_path):
    stub = ExclStub({BOOT: b"build_id=X\n\n"})
    rig = make_rig(loaded(tmp_path / "cal", ""))
    open_run(rig, tmp_path / "run")
    sd = build_sdfiles(rig, stub)
    yield sd, stub, rig
    stub.close()


async def test_put_new_creates_exclusively_reads_back_and_reports_the_packet_before_it_goes_out(env):
    sd, stub, rig = env
    seen: list[int] = []
    result = await sd.put_new(REQ, REQUEST, time_cap_s=5.0, on_sent=lambda: seen.append(len(stub.opens())), **OWN)
    assert result.size == 64 and stub.files[REQ] == REQUEST and stub.exclusive_opens == [REQ]
    assert seen == [0]  # the callback ran BEFORE the open packet reached the stub
    assert len(stub.opens()) == 2  # the create-write open and the read-back open, nothing else
    assert stub.violations == [] and stub.unlinked == []  # no back-up, no restore, no unlink
    assert rig.run.entries[-1]["event"] == "put_new" and rig.run.entries[-1]["outcome"] == "ok"


async def test_a_name_that_exists_is_refused_before_any_open_packet(env):
    sd, stub, _rig = env
    stub.files[GO] = b"\0\0\0\0"
    with pytest.raises(ProbeNameTaken):
        await sd.put_new(GO, b"\0\0\0\0", time_cap_s=5.0, **OWN)
    assert stub.opens() == [] and stub.files[GO] == b"\0\0\0\0"


@pytest.mark.parametrize(
    "path",
    [
        "sdmc:/3ds-mcp/other/req-a1b2c3d4-00000001.bin", f"{FOLDER}/req-a1b2c3d4-1.bin", f"{FOLDER}/req-A1B2C3D4-00000001.bin",
        f"{FOLDER}/rsp-a1b2c3d4-00000001.bin", f"{FOLDER}/boot.txt", f"{FOLDER}/go-a1b2c3d4-00000001-00000000", "sdmc:/3ds-mcp/probe/req-a1b2c3d4-00000001.bin",
        "sdmc:/3ds-mcp/probe/TOOLONGNAME/req-a1b2c3d4-00000001.bin", f"{FOLDER}/sub/req-a1b2c3d4-00000001.bin", f"{FOLDER}/../x/req-a1b2c3d4-00000001.bin",
        f"{FOLDER}/req-a1b2c3d4-00000001.tmp",
    ],
)
async def test_put_new_accepts_only_the_exact_probe_names(env, path):
    sd, stub, _rig = env
    with pytest.raises(Refused):
        await sd.put_new(path, REQUEST, time_cap_s=5.0, **OWN)
    assert stub.opens() == [] and not stub.log


async def test_put_new_refuses_another_session_or_seq_and_odd_sizes(env):
    sd, stub, _rig = env
    for kwargs in ({"session": 1}, {"seq": 2}):
        with pytest.raises(Refused):
            await sd.put_new(REQ, REQUEST, time_cap_s=5.0, **{**OWN, **kwargs})
    for data in (b"", b"x" * 257):
        with pytest.raises(Refused):
            await sd.put_new(REQ, data, time_cap_s=5.0, **OWN)
    assert not stub.log


async def test_a_lost_open_reply_is_unknown_and_says_how_far_the_open_got(env):
    sd, stub, _rig = env
    stub.drop_open_of.add(GO)
    with pytest.raises(Unknown) as exc:
        await sd.put_new(GO, b"\0\0\0\0", time_cap_s=5.0, **OWN)
    assert exc.value.open_sent is True and exc.value.open_confirmed is False  # type: ignore[attr-defined]
    assert GO in stub.files  # Luma created it before it replied
    with pytest.raises(Unknown) as again:  # the same for the request half: UNKNOWN, never FAILED
        stub.drop_open_of.add(REQ)
        await sd.put_new(REQ, REQUEST, time_cap_s=5.0, **OWN)
    assert again.value.open_confirmed is False  # type: ignore[attr-defined]


async def test_an_f_minus_1_on_the_exclusive_create_is_failed_not_unknown(env):
    sd, stub, _rig = env
    stub.refuse_excl_of.add(REQ)
    with pytest.raises(FilesFailed) as exc:
        await sd.put_new(REQ, REQUEST, time_cap_s=5.0, **OWN)
    assert exc.value.open_sent is True and exc.value.open_confirmed is False  # type: ignore[attr-defined]
    assert REQ not in stub.files


async def test_a_failure_before_the_open_packet_is_failed_and_says_nothing_was_sent(env):
    sd, stub, _rig = env
    missing = "sdmc:/3ds-mcp/probe/GONE/req-a1b2c3d4-00000001.bin"  # the parent does not exist (rule 7's parent stat)
    sent: list[bool] = []
    with pytest.raises(FilesFailed) as exc:
        await sd.put_new(missing, REQUEST, time_cap_s=5.0, on_sent=lambda: sent.append(True), **{**OWN, 'proc8': 'GONE'})
    assert sent == [] and exc.value.open_sent is False and stub.opens() == []  # type: ignore[attr-defined]


async def test_a_readback_mismatch_is_failed_and_the_file_is_left_alone(env):
    sd, stub, _rig = env
    stub.corrupt_readbacks = 1
    with pytest.raises(FilesFailed) as exc:
        await sd.put_new(REQ, REQUEST, time_cap_s=5.0, **OWN)
    assert "never reused" in exc.value.text and REQ in stub.files and stub.unlinked == []


async def test_put_new_is_capped_by_its_own_time(env):
    sd, stub, _rig = env
    stub.delays["fstat"] = 0.3
    with pytest.raises(FilesFailed) as exc:
        await sd.put_new(REQ, REQUEST, time_cap_s=0.1, **OWN)
    assert "timed out" in exc.value.text and stub.opens() == []  # the time cap ended it at the first stat, nothing was written


# ---------------------------------------------------------------------------------- the probe tree is closed to the generic tools
async def test_generic_tools_may_only_stat_under_the_probe_prefix(env):
    sd, stub, _rig = env
    stub.files[RSP] = b"answer"
    assert await sd.exists(FOLDER) and await sd.exists(RSP) and not await sd.exists(f"{FOLDER}/nothing")
    for path in (RSP, BOOT, REQ):
        with pytest.raises(Refused):
            await sd.get(path)
        with pytest.raises(Refused):
            await sd.put(path, b"x")
        with pytest.raises(Refused):
            await sd.rm(path)
        with pytest.raises(Refused):
            await sd.file_size(path)
        with pytest.raises(Refused):
            await sd.read_chunk(path, 0, 4)
    assert stub.opens() == []
    assert not sd.policy.can_list(FOLDER)                                        # the listing itself is the FTP client's; its policy stays closed here


async def test_get_probe_answer_reads_only_answers_and_the_boot_file(env):
    sd, stub, _rig = env
    stub.files[RSP] = bytes(range(200)) * 3
    folder = {"proc8": "0MCPTEST"}
    assert await sd.get_probe_answer(RSP, **OWN) == stub.files[RSP]
    assert await sd.get_probe_answer(RSP, offset=100, count=50, **OWN) == stub.files[RSP][100:150]
    assert await sd.probe_size(RSP, **OWN) == 600
    assert await sd.probe_size(f"{FOLDER}/rsp-a1b2c3d4-00000002.bin", **{**OWN, "seq": 2}) is None
    assert await sd.get_probe_answer(BOOT, **folder) == b"build_id=X\n\n"
    with pytest.raises(FileNotFoundError):
        await sd.get_probe_answer(f"{FOLDER}/rsp-a1b2c3d4-00000002.bin", **{**OWN, "seq": 2})
    for bad in (REQ, GO, f"{FOLDER}/other.txt", "sdmc:/3ds-mcp/other/boot.txt"):
        with pytest.raises(Refused):
            await sd.get_probe_answer(bad, **OWN)
    assert stub.violations == []


async def test_get_probe_answer_and_put_new_need_the_callers_own_folder_session_and_seq(env):
    """Review m9: no other folder, no other (session, seq), and the boot file takes neither."""
    sd, stub, _rig = env
    stub.files[RSP] = b"answer"
    other = "sdmc:/3ds-mcp/probe/OTHERAPP"
    stub.dirs.add(other)
    stub.files[f"{other}/rsp-a1b2c3d4-00000001.bin"] = b"someone else's answer"
    with pytest.raises(TypeError):  # session, seq and proc8 are required keywords
        await sd.put_new(REQ, REQUEST, time_cap_s=5.0)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        await sd.get_probe_answer(RSP)  # type: ignore[call-arg]
    for call in (
        lambda: sd.get_probe_answer(f"{other}/rsp-a1b2c3d4-00000001.bin", **OWN),  # another folder
        lambda: sd.get_probe_answer(RSP, **{**OWN, "seq": 2}),  # an old or foreign (session, seq)
        lambda: sd.get_probe_answer(RSP, **{**OWN, "session": 7}),
        lambda: sd.get_probe_answer(RSP, proc8="0MCPTEST"),  # an answer without a session and seq
        lambda: sd.get_probe_answer(BOOT, **OWN),  # the boot file belongs to no session
        lambda: sd.probe_size(RSP, proc8="0MCPTEST"),
        lambda: sd.put_new(f"{other}/req-a1b2c3d4-00000001.bin", REQUEST, time_cap_s=5.0, **OWN),
    ):
        with pytest.raises(Refused):
            await call()
    assert stub.opens() == [] and stub.violations == []


# ---------------------------------------------------------------------------------- review 2 M6 (Phase 1's put)
OWN_FILE = "sdmc:/3ds-mcp/notes.txt"


async def test_phase1_put_with_a_lost_open_reply_is_unknown_with_the_backup_path(env):
    sd, stub, _rig = env
    stub.files[OWN_FILE] = b"old content"
    opens = {"n": 0}

    def second_open_dropped(args, state):  # noqa: ANN001
        # the first open is the back-up read; the second is the write (O_CREAT | O_TRUNC): created, truncated, reply lost
        opens["n"] += 1
        reply = ExclStub._open(stub, args, state)
        return None if opens["n"] == 2 else reply

    stub._open = second_open_dropped  # type: ignore[method-assign]
    with pytest.raises(Unknown) as exc:
        await sd.put(OWN_FILE, b"new content")
    assert "not confirmed" in exc.value.text and "previous content is saved in" in exc.value.text


async def test_phase1_put_with_a_lost_open_reply_on_a_new_file_says_there_is_no_backup(env):
    sd, stub, _rig = env
    target = "sdmc:/3ds-mcp/fresh.txt"
    stub.drop_open_of.add(target)
    with pytest.raises(Unknown) as exc:
        await sd.put(target, b"new content")
    assert "no back-up" in exc.value.text and target in stub.files


async def test_phase1_put_into_a_missing_directory_is_still_failed(env):
    sd, stub, _rig = env
    with pytest.raises(FilesFailed):
        await sd.put("sdmc:/3ds-mcp/nodir/file.txt", b"x")
    assert stub.opens() == []


def test_vfile_flags_agree_with_the_gdb_file_io_values():
    assert (O_WRONLY, O_CREAT, O_EXCL) == (0x1, 0x200, 0x800)


def test_sdfiles_is_the_facade_the_tests_use():
    assert SdFiles.put_new and SdFiles.get_probe_answer and SdFiles.probe_size and Path


async def test_a_real_anyio_cancel_delivered_through_to_thread_during_the_marker_put_leaves_the_marking_set(env):
    """Review m14: not a KeyboardInterrupt but the real thing. ``mark`` runs in the worker thread (from ``on_sent``, right
    before the open packet) and cancels the caller's scope; the thread finishes the put (a cancel waits for it), the
    caller gets ``Cancelled``, and nothing on the way clears the marking or turns the cancel into a result."""
    import anyio
    from tests.appprobe_support import PCal
    from threeds_mcp.appprobe.clock import ClockFit
    from threeds_mcp.appprobe.request import CMD_STATE
    from threeds_mcp.appprobe.transport_files import AppLink, Effect, FilesTransport, RealTime

    sd, stub, _rig = env
    link = AppLink("testapp", FOLDER, 42, ClockFit(200.0, 500.0), nonce=0x5EED1234)
    link.fit.observe(50_000, 10_000.0, 10_000.0)
    transport = FilesTransport(sd, PCal(), RealTime())
    marks: list[str] = []
    cleared: list[bool] = []
    with anyio.CancelScope() as scope:

        def mark(text: str) -> None:
            marks.append(text)
            anyio.from_thread.run_sync(scope.cancel)  # the gate's deadline / the client's cancel strikes here

        effect = Effect(mark, lambda: cleared.append(True), lambda: 1e9)
        await transport.exchange(link, CMD_STATE, effect=effect, answer_bytes=100)
        pytest.fail("the exchange ran to its end")
    assert scope.cancelled_caught and len(marks) == 1 and cleared == []
    assert any(name.rsplit("/", 1)[-1].startswith("go-") for name in stub.files), "the marker's put ran to its end in the thread"
    assert stub.violations == []


# ------------------------------------------------------------------------------------------ review B1 / m3 on the files layer
async def test_open_errors_are_counted_per_process_for_an_f_minus_1_and_for_a_create_sent_with_no_reply(env):
    """The sitting script's first stop rule reads this counter: an F-1 on an open, or an open packet sent that got no reply."""
    sd, stub, _rig = env
    assert sd.open_error_count() == 0
    await sd.put_new(REQ, REQUEST, time_cap_s=5.0, **OWN)
    assert sd.open_error_count() == 0                                       # a good create, and its stats, count nothing
    assert await sd.exists(f"{FOLDER}/req-a1b2c3d4-00000009.bin") is False
    assert sd.open_error_count() == 0                                       # a stat of a missing name is not an open error
    stub.refuse_excl_of.add(GO)
    with pytest.raises(FilesFailed):
        await sd.put_new(GO, b"\0\0\0\0", time_cap_s=5.0, **OWN)
    assert sd.open_error_count() == 1                                       # the server answered F-1 to the exclusive open
    stub.refuse_excl_of.clear()
    stub.drop_open_of.add(GO)
    with pytest.raises(Unknown):
        await sd.put_new(GO, b"\0\0\0\0", time_cap_s=5.0, **OWN)
    assert sd.open_error_count() == 2                                       # the packet was sent and no reply came


async def test_stat_info_reports_existence_only_through_the_generic_stat_in_the_probe_tree(env):
    sd, stub, _rig = env
    stub.files[BOOT] = b"build_id=X\n\n"
    assert (await sd.stat_info(BOOT)).exists is True
    assert (await sd.stat_info(FOLDER)).exists is True
    assert (await sd.stat_info(f"{FOLDER}/none.bin")).exists is False
    with pytest.raises(Refused):
        await sd.stat_info("sdmc:/luma/config.ini")                        # the policy still applies outside the probe tree


@pytest.mark.real_time
async def test_exists_with_a_time_cap_gives_up_on_a_stalled_stat_instead_of_running_to_the_vfile_timeout(env):
    """Review m3: the verdict's polls and final stat are budgeted at F = probe_put_s; a capped stat cannot run past it."""
    import time

    sd, stub, _rig = env
    stub.files[RSP] = b"x"
    stub.delays["fstat"] = 3.0
    start = time.monotonic()
    with pytest.raises(FilesFailed) as exc:
        await sd.exists(RSP, time_cap_s=0.5)
    assert time.monotonic() - start < 2.5, "the stat was cut at its cap, not after the stub's 3 s stall"
    assert exc.value.reason.name in {"DEADLINE", "INTERNAL"}
    stub.delays.clear()
    assert await sd.exists(RSP, time_cap_s=5.0) is True                    # the next call reconnects and works


# ---- SDL-A2 S1: the own_probe fence record, written by put_new on the stock route (plan A.3 S1, B1) ----------
SCR = f"{FOLDER}/scr-a1b2c3d4-00000001.bin"
SCR_BYTES = b"S" * 200


def probe_lines(rig):
    return [e for e in rig.run.entries if e.get("event") == "own_probe"]


async def test_a_created_name_gets_a_put_line_with_its_route_before_the_open_packet(env):
    sd, stub, rig = env
    seen: list[list[str]] = []
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, on_sent=lambda: seen.append([e["action"] for e in probe_lines(rig)]), **OWN)
    assert seen == [["put"]]  # the line is on the transcript before the open packet goes out
    assert probe_lines(rig) == [{"event": "own_probe", "action": "put", "path": SCR, "route": "stock"}]


async def test_a_name_that_is_taken_writes_no_own_probe_line(env):
    sd, stub, rig = env
    stub.files[REQ] = b"someone else"
    with pytest.raises(ProbeNameTaken):
        await sd.put_new(REQ, REQUEST, time_cap_s=5.0, **OWN)
    assert probe_lines(rig) == []


async def test_a_lost_exclusive_create_writes_put_then_removed(env):
    sd, stub, rig = env
    stub.refuse_excl_of.add(REQ)  # the name appeared between our stat and our open: O_EXCL answers F-1
    with pytest.raises(FilesFailed):
        await sd.put_new(REQ, REQUEST, time_cap_s=5.0, **OWN)
    assert [e["action"] for e in probe_lines(rig)] == ["put", "removed"]
    await sd.records.refresh()
    assert sd.records.probe_entry(REQ) is None  # the name was never ours


async def test_an_unconfirmed_open_keeps_the_put_line(env):
    sd, stub, rig = env
    stub.drop_open_of.add(GO)
    with pytest.raises(Unknown):
        await sd.put_new(GO, b"\0\0\0\0", time_cap_s=5.0, **OWN)
    assert [e["action"] for e in probe_lines(rig)] == ["put"]
    await sd.records.refresh()
    assert sd.records.probe_entry(GO) == {"path": GO, "route": "stock"}


async def test_the_verified_reader_keeps_own_probe_lines_apart_from_own_files(env):
    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    await sd.records.refresh()  # the real run_record_reader: it must hand own_probe lines to the records
    assert sd.records.probe_entry(SCR) == {"path": SCR, "route": "stock"}
    assert sd.records.spelling(SCR) is None and not sd.records.is_own_file(SCR)  # never widens rm or put
    with pytest.raises(Refused):
        await sd.rm(SCR)


# ---- SDL-A2 S2: delete_probe_own on the stock route -----------------------------------------------------------
DEL = {"proc8": "0MCPTEST", "session": 0xA1B2C3D4}


async def test_a_script_we_put_is_deleted_with_a_line_before_the_packet_and_a_removed_line_after(env):
    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    before = len(rig.run.entries)
    assert await sd.delete_probe_own(SCR, cap_s=5.0, **DEL) is True
    assert stub.unlinked == [SCR] and SCR not in stub.files
    tail = rig.run.entries[before:]
    assert [(e["event"], e.get("phase") or e.get("action")) for e in tail] == [("probe_tidy", "deleting"), ("own_probe", "removed")]
    await sd.records.refresh()
    assert sd.records.probe_entry(SCR) is None
    with pytest.raises(Refused):  # no put line without a removed line any more: a second delete has no fence
        await sd.delete_probe_own(SCR, cap_s=5.0, **DEL)


async def test_a_mic_file_over_a_requests_size_is_put_and_deleted_like_a_script(env):
    sd, stub, _rig = env
    mic = SCR.replace("/scr-", "/mic-")
    await sd.put_new(mic, b"M" * 32760, time_cap_s=30.0, **OWN)  # over the 256 bytes of a request: the kind has its own limit
    assert stub.files[mic] == b"M" * 32760
    assert await sd.delete_probe_own(mic, cap_s=5.0, **DEL) is True
    assert stub.unlinked == [mic] and mic not in stub.files


async def test_the_deleting_line_is_on_the_transcript_before_the_unlink_packet(env):
    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    unlinked_at_line: list[int] = []
    real = rig.run.record

    def watch(entry):
        if entry.get("phase") == "deleting":
            unlinked_at_line.append(len(stub.unlinked))
        real(entry)

    rig.run.record = watch
    await sd.delete_probe_own(SCR, cap_s=5.0, **DEL)
    assert unlinked_at_line == [0] and stub.unlinked == [SCR]


@pytest.mark.parametrize("name", ["req-a1b2c3d4-00000001.bin", "go-a1b2c3d4-00000001-00000000-be542512", "rsp-a1b2c3d4-00000001.bin", "boot.txt"])
async def test_only_a_scr_name_is_ever_deleted_and_nothing_is_sent_for_another_kind(env, name):
    sd, stub, rig = env
    path = f"{FOLDER}/{name}"
    stub.files[path] = b"x"
    sd.records.probe_put(path, "stock")  # even with a fence line for it
    sent = len(stub.log)
    with pytest.raises(Refused):
        await sd.delete_probe_own(path, cap_s=5.0, **DEL)
    assert len(stub.log) == sent and stub.unlinked == [] and path in stub.files


@pytest.mark.parametrize("kwargs", [{"proc8": "OTHER"}, {"session": 0x01020304}])
async def test_another_process_or_another_session_is_refused_before_any_packet(env, kwargs):
    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    sent = len(stub.log)
    with pytest.raises(Refused):
        await sd.delete_probe_own(SCR, cap_s=5.0, **{**DEL, **kwargs})
    assert len(stub.log) == sent and stub.unlinked == []


async def test_a_name_with_no_own_probe_line_is_refused_before_any_packet(env):
    sd, stub, rig = env
    stub.files[SCR] = SCR_BYTES  # on the card, but this run never put it
    sent = len(stub.log)
    with pytest.raises(Refused):
        await sd.delete_probe_own(SCR, cap_s=5.0, **DEL)
    assert len(stub.log) == sent and stub.unlinked == [] and SCR in stub.files


async def test_a_name_that_is_already_gone_settles_the_record(env):
    sd, stub, rig = env
    sd.records.probe_put(SCR, "stock")  # a put whose file never appeared
    assert await sd.delete_probe_own(SCR, cap_s=5.0, **DEL) is True
    assert stub.unlinked == [] and probe_lines(rig)[-1]["action"] == "removed"


async def test_a_link_route_entry_is_deleted_here_but_its_record_stays(env):
    sd, stub, rig = env
    stub.files[SCR] = SCR_BYTES
    sd.records.probe_put(SCR, "link")  # this road cannot reach a .tmp, so it cannot prove the name settled
    assert await sd.delete_probe_own(SCR, cap_s=5.0, **DEL) is True
    assert stub.unlinked == [SCR]
    assert [e["action"] for e in probe_lines(rig)] == ["put"]
    await sd.records.refresh()
    assert sd.records.probe_entry(SCR) == {"path": SCR, "route": "link"}


async def test_a_deleting_line_that_cannot_be_written_sends_no_packet(env):
    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    real = rig.run.record

    def refuse(entry):
        if entry.get("event") == "probe_tidy":
            raise OSError("disk full")
        real(entry)

    rig.run.record = refuse
    sent = len(stub.log)
    with pytest.raises(FilesFailed):
        await sd.delete_probe_own(SCR, cap_s=5.0, **DEL)
    assert len(stub.log) == sent and stub.unlinked == [] and SCR in stub.files


async def test_a_removed_line_that_cannot_be_written_is_swallowed_and_the_next_delete_settles_it(env):
    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    real = rig.run.record

    def refuse(entry):
        if entry.get("action") == "removed":
            raise OSError("disk full")
        real(entry)

    rig.run.record = refuse
    assert await sd.delete_probe_own(SCR, cap_s=5.0, **DEL) is True  # the deleting line is the evidence
    rig.run.record = real
    assert await sd.delete_probe_own(SCR, cap_s=5.0, **DEL) is True  # ENOENT: gone, now the record settles
    assert probe_lines(rig)[-1]["action"] == "removed"


def test_the_cap_of_one_delete_is_the_smaller_of_the_ask_five_seconds_and_two_timeouts_plus_half():
    from threeds_mcp.files.service import probe_delete_cap  # noqa: PLC0415

    assert probe_delete_cap(9.0, 2.0) == 4.5 and probe_delete_cap(3.0, 2.0) == 3.0 and probe_delete_cap(9.0, 10.0) == 5.0
    assert probe_delete_cap(0.0, 2.0) == 0.0 and probe_delete_cap(-1.0, 2.0) == 0.0


async def test_no_time_for_a_delete_sends_nothing(env):
    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    sent = len(stub.log)
    with pytest.raises(FilesFailed):
        await sd.delete_probe_own(SCR, cap_s=0.0, **DEL)
    assert len(stub.log) == sent and stub.unlinked == []


# ---- SDL-A4: the stock delete's time and its failure text ----------------------------------------------------------
async def test_the_transcript_refresh_is_part_of_the_delete_cap(env):  # A4-2
    import anyio  # noqa: PLC0415

    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    real = sd.records.refresh

    async def slow_refresh():
        await anyio.sleep(0.4)
        await real()

    sd.records.refresh = slow_refresh
    sent = len(stub.log)
    with pytest.raises(FilesFailed, match="no time is left"):
        await sd.delete_probe_own(SCR, cap_s=0.3, **DEL)  # the refresh alone used the whole ask
    assert len(stub.log) == sent and stub.unlinked == [] and SCR in stub.files


@pytest.mark.real_time
async def test_a_slow_real_delete_ends_at_its_cap_with_a_files_failed(env):  # A4-9 (real FilesService, a stalling console)
    import time  # noqa: PLC0415

    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)
    stub.delays["unlink"] = 6.0  # the console takes far longer than the ask
    began = time.monotonic()
    with pytest.raises(FilesFailed) as caught:
        await sd.delete_probe_own(SCR, cap_s=0.5, **DEL)
    assert time.monotonic() - began < 3.0  # the cap, not the console's six seconds
    assert caught.value.reason.name == "DEADLINE"
    assert [e["action"] for e in probe_lines(rig)] == ["put"]  # the record stays
    assert [e["phase"] for e in rig.run.entries if e.get("event") == "probe_tidy"] == ["deleting"]  # the line went out before the packet


async def test_an_unlink_that_may_have_landed_says_so_and_keeps_the_record(env, monkeypatch):  # A4-6
    from threeds_mcp.files.vfile import VFileClient  # noqa: PLC0415

    sd, stub, rig = env
    await sd.put_new(SCR, SCR_BYTES, time_cap_s=5.0, **OWN)

    def cut(self, path):  # noqa: ANN001, ANN202
        raise ConnectionResetError("reset after the packet")

    monkeypatch.setattr(VFileClient, "unlink", cut)
    with pytest.raises(FilesFailed, match="may have landed"):
        await sd.delete_probe_own(SCR, cap_s=5.0, **DEL)
    assert [e["action"] for e in probe_lines(rig)] == ["put"]


# ---- SDL-A5: a ``rec-`` the app wrote is deleted only with an ``asked`` line ---------------------------------------
REC = f"{FOLDER}/rec-a1b2c3d4-00000001.bin"


async def test_an_asked_rec_is_deleted_with_a_line_before_the_packet_and_a_removed_line_after(env):  # [F]
    sd, stub, rig = env
    stub.files[REC] = b"R" * 100
    sd.records.probe_asked(REC)
    before = len(rig.run.entries)
    assert await sd.delete_probe_own(REC, cap_s=5.0, **DEL) is True
    assert stub.unlinked == [REC] and REC not in stub.files
    tail = rig.run.entries[before:]
    assert [(e["event"], e.get("phase") or e.get("action")) for e in tail] == [("probe_tidy", "deleting"), ("own_probe", "removed")]
    await sd.records.refresh()
    assert sd.records.probe_entry(REC) is None and not sd.records.is_own_file(REC)


async def test_the_real_reader_replays_the_asked_line_as_the_route_app(env):  # [F]
    sd, _stub, rig = env
    sd.records.probe_asked(REC)
    assert probe_lines(rig)[-1] == {"event": "own_probe", "action": "asked", "path": REC}
    await sd.records.refresh()  # the real run_record_reader
    assert sd.records.probe_entry(REC) == {"path": REC, "route": "app"} and sd.records.spelling(REC) is None
    with pytest.raises(Refused):
        await sd.rm(REC)


async def test_a_rec_without_an_asked_line_is_refused_before_any_packet(env):  # [F]
    sd, stub, rig = env
    stub.files[REC] = b"R" * 100
    sent = len(stub.log)
    with pytest.raises(Refused):
        await sd.delete_probe_own(REC, cap_s=5.0, **DEL)
    sd.records.probe_put(REC, "stock")  # a put line is a script's fence
    with pytest.raises(Refused):
        await sd.delete_probe_own(REC, cap_s=5.0, **DEL)
    assert len(stub.log) == sent and stub.unlinked == [] and REC in stub.files


async def test_a_scr_with_only_an_asked_line_is_refused_before_any_packet(env):  # [F]
    sd, stub, rig = env
    stub.files[SCR] = SCR_BYTES
    sd.records.probe_asked(SCR)
    sent = len(stub.log)
    with pytest.raises(Refused):
        await sd.delete_probe_own(SCR, cap_s=5.0, **DEL)
    assert len(stub.log) == sent and stub.unlinked == []


async def test_another_session_or_folder_rec_is_refused_even_with_an_asked_line(env):  # [F]
    sd, stub, rig = env
    stub.files[REC] = b"R"
    sd.records.probe_asked(REC)
    for kwargs in ({"proc8": "OTHER"}, {"session": 0x01020304}):
        with pytest.raises(Refused):
            await sd.delete_probe_own(REC, cap_s=5.0, **{**DEL, **kwargs})
    assert stub.unlinked == []


# ---- SDL-N9: the ask-log entry as the ownership proof of a rec- from an older server session -----------------------------------
async def test_an_open_ask_log_entry_is_the_proof_for_a_rec_this_run_never_asked_for(env):  # [F]
    sd, stub, rig = env
    stub.files[REC] = b"R" * 100
    sd.records.asks.asked(REC, "older-run")  # a line of an older server session: this run's transcript has none
    ask, _why = sd.records.ask_open(REC)
    assert ask is not None and sd.records.probe_entry(REC) is None
    with pytest.raises(Refused):  # without the proof the fence still refuses
        await sd.delete_probe_own(REC, cap_s=5.0, **DEL)
    assert stub.unlinked == []
    assert await sd.delete_probe_own(REC, cap_s=5.0, ask=ask, **DEL) is True
    assert stub.unlinked == [REC]
    assert sd.records.ask_open(REC)[0] is None  # the removed line closed the entry
    with pytest.raises(Refused):  # a closed entry proves nothing, even held in the caller's hand
        await sd.delete_probe_own(REC, cap_s=5.0, ask=ask, **DEL)


async def test_the_proof_is_only_for_its_own_rec_name(env):  # [F]
    sd, stub, _rig = env
    other = f"{FOLDER}/rec-a1b2c3d4-00000002.bin"
    stub.files[other] = b"R" * 100
    sd.records.asks.asked(REC, "older-run")
    ask, _why = sd.records.ask_open(REC)
    sent = len(stub.log)
    with pytest.raises(Refused):
        await sd.delete_probe_own(other, cap_s=5.0, ask=ask, **DEL)
    assert len(stub.log) == sent and stub.unlinked == []


async def test_an_ask_proof_never_opens_a_scr(env):  # [F]
    sd, stub, _rig = env
    stub.files[SCR] = SCR_BYTES
    sd.records.asks.asked(REC, "older-run")
    ask, _why = sd.records.ask_open(REC)
    with pytest.raises(Refused):
        await sd.delete_probe_own(SCR, cap_s=5.0, ask=ask, **DEL)
    assert stub.unlinked == []


async def test_the_room_of_one_upload_is_the_kinds_limit_or_half_the_transfer_cap(env):
    sd = env[0]
    assert sd.cap_bytes == 245760 and await sd.put_new_room("cam") == 122880 == await sd.put_new_room("mic")  # the default throughput
    assert await sd.put_new_room("req") == 256
    cam = SCR.replace("/scr-", "/cam-")
    with pytest.raises(Refused) as caught:
        await sd.put_new(cam, b"C" * (32 + 2 * 400 * 240), time_cap_s=30.0, **OWN)
    assert caught.value.reason is Reason.BAD_ARGUMENT and not env[1].files.get(cam)
