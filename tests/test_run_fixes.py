"""Lane W2 fix round: one test (at least) per decision of the pre-review (docs/phase1/reviews/W2-PREREVIEW.md)."""

from __future__ import annotations

import io
import json
import os
import signal
import stat
import subprocess
import sys
import textwrap
import threading
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.fakes.clock import FakeClock
from tests.fakes.run import crash
from threeds_mcp import cli
from threeds_mcp.run import RecordError, RunRefused, RunStore, TranscriptBroken, UnknownLedger, run_unknowns
from threeds_mcp.run import redact as rd
from threeds_mcp.run import transcript as tr
from threeds_mcp.run.tools import build_run_tools
from threeds_mcp.server.facade import GuardStatus
from threeds_mcp.server.results import Reason, ResultClass

ROOT = Path(__file__).resolve().parents[1]


def make(tmp_path: Path, clock: FakeClock | None = None, **kw) -> RunStore:
    kw.setdefault("inflight", lambda: 0)
    return RunStore(tmp_path, clock or FakeClock(), calibration_digest=lambda: "d", luma_version=lambda: "v", **kw)


def ok_call(store: RunStore, tool: str = "n3ds_status") -> None:
    store.record({"tool": tool, "class": "OK", "reason": "", "latch": ""})


def tpath(store: RunStore) -> Path:
    return Path(store.current().folder) / "transcript.jsonl"


def rows(store: RunStore) -> list[dict]:
    return [json.loads(r) for r in tpath(store).read_text().splitlines() if r.strip()]


class Guard:
    def __init__(self, status: GuardStatus | Exception | None = None) -> None:
        self.s = status or GuardStatus(True, 2, True, 50.0, None)

    async def status(self) -> GuardStatus:
        if isinstance(self.s, Exception):
            raise self.s
        return self.s


def rig(tmp_path: Path, guard: Guard | None = None, local=lambda: None, **kw):
    run = make(tmp_path, **kw)
    specs = {s.name: s for s in build_run_tools(SimpleNamespace(run=run, guard=guard or Guard()), local)}
    return run, specs


def call(spec, **kw):
    return anyio.run(lambda: spec.fn(None, **kw))


# ---- W2-1: guard unreachable -------------------------------------------------------------------
def test_w2_1_a_guard_that_raises_or_a_local_latch_that_raises_refuses_pass_but_not_fail(tmp_path):
    run, specs = rig(tmp_path, Guard(OSError("socket gone")))
    call(specs["n3ds_run_start"], label="a")
    ok_call(run)
    refused = call(specs["n3ds_run_end"], verdict="PASS")
    assert (refused.cls, refused.reason) == (ResultClass.REFUSED, Reason.GUARD_UNREACHABLE)
    assert "guard unreachable at run_end" in refused.text and run.current() is not None
    assert call(specs["n3ds_run_end"], verdict="UNPROVEN").cls is ResultClass.OK


def test_w2_1_an_unreadable_local_latch_refuses_pass(tmp_path):
    def boom():
        raise OSError("latch dir unreadable")

    run, specs = rig(tmp_path, local=boom)
    call(specs["n3ds_run_start"], label="a")
    ok_call(run)
    assert call(specs["n3ds_run_end"], verdict="PASS").reason is Reason.GUARD_UNREACHABLE


# ---- W2-2 / W2-3: the persisted pending-UNKNOWN count -------------------------------------------
def test_w2_2_unknown_count_is_persisted_0600_and_survives_a_restart(tmp_path):
    first = make(tmp_path)
    first.start("a")
    first.record({"tool": "n3ds_press", "class": "UNKNOWN", "reason": "deadline", "latch": ""})
    path = tmp_path / "unknown-pending.json"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600 and json.loads(path.read_text())["count"] == 1
    first.end("UNPROVEN")
    second = make(tmp_path)  # a restarted server
    second.start("b")
    ok_call(second)
    with pytest.raises(RunRefused) as err:
        second.end("PASS")
    assert err.value.code == "unknown_pending"
    assert "1 unresolved UNKNOWN" in err.value.text and "unknowns --clear" in err.value.text
    assert second.end("FAIL").verdict == "FAIL"


def test_w2_3_unknown_after_run_end_and_with_no_run_both_count(tmp_path):
    store = make(tmp_path)
    store.start("a")
    ok_call(store)
    store.end("FAIL")
    store.record({"tool": "n3ds_press", "class": "UNKNOWN"})  # the in-flight call that finished after run_end
    store.record({"tool": "n3ds_press", "class": "UNKNOWN"})
    assert json.loads((tmp_path / "unknown-pending.json").read_text())["count"] == 2
    assert (tmp_path / "runs" / "_norun.jsonl").exists()
    store.start("b")
    ok_call(store)
    with pytest.raises(RunRefused, match="2 unresolved"):
        store.end("PASS")


def test_w2_2_clearing_by_a_human_allows_pass_again(tmp_path):
    store = make(tmp_path)
    store.record({"tool": "n3ds_press", "class": "UNKNOWN"})
    out = io.StringIO()
    code = run_unknowns(tmp_path, clear=True, out=out, stdin_tty=True, stdout_tty=True, ask=lambda _p: "y")
    assert code == 0 and "cleared 1" in out.getvalue() and not (tmp_path / "unknown-pending.json").exists()
    store.start("c")
    ok_call(store)
    assert store.end("PASS").verdict == "PASS"


@pytest.mark.parametrize(("stdin_tty", "stdout_tty"), [(False, True), (True, False), (False, False)])
def test_w2_2_clear_refuses_without_a_terminal_on_both_ends(tmp_path, stdin_tty, stdout_tty):
    make(tmp_path).record({"tool": "t", "class": "UNKNOWN"})
    out = io.StringIO()

    def never(_prompt):
        raise AssertionError("must not even ask")

    code = run_unknowns(tmp_path, clear=True, out=out, stdin_tty=stdin_tty, stdout_tty=stdout_tty, ask=never)
    assert code == 2 and "needs a person at a terminal" in out.getvalue()
    assert json.loads((tmp_path / "unknown-pending.json").read_text())["count"] == 1


def test_w2_2_clear_answer_other_than_y_keeps_the_count_and_listing_works(tmp_path):
    make(tmp_path).record({"tool": "n3ds_press", "class": "UNKNOWN"})
    out = io.StringIO()
    assert run_unknowns(tmp_path, clear=True, out=out, stdin_tty=True, stdout_tty=True, ask=lambda _p: "") == 2
    assert (tmp_path / "unknown-pending.json").exists()
    listing = io.StringIO()
    assert run_unknowns(tmp_path, clear=False, out=listing, stdin_tty=False, stdout_tty=False, ask=input) == 0
    assert "unresolved UNKNOWN calls: 1" in listing.getvalue() and "n3ds_press" in listing.getvalue()


def test_w2_2_the_cli_subcommand_is_wired_and_refuses_clear_without_a_tty(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("THREEDS_MCP_STATE_DIR", str(tmp_path))
    make(tmp_path).record({"tool": "n3ds_press", "class": "UNKNOWN"})
    assert cli.main(["unknowns"]) == 0
    assert "unresolved UNKNOWN calls: 1" in capsys.readouterr().out
    assert cli.main(["unknowns", "--clear"]) == 2  # pytest's stdin/stdout are not a TTY
    assert (tmp_path / "unknown-pending.json").exists()


@pytest.mark.parametrize("damage", ["garbage", "symlink", "mode", "negative", "bool", "dir"])
def test_w2_2_an_unreadable_or_corrupt_ledger_counts_as_non_zero(tmp_path, damage):
    store = make(tmp_path)
    store.record({"tool": "t", "class": "UNKNOWN"})
    path = tmp_path / "unknown-pending.json"
    if damage == "garbage":
        path.write_text("{{{")
    elif damage == "symlink":
        real = tmp_path / "real.json"
        real.write_text(path.read_text())
        real.chmod(0o600)
        path.unlink()
        path.symlink_to(real)
    elif damage == "mode":
        path.chmod(0o644)
    elif damage == "negative":
        path.write_text(json.dumps({"schema": 1, "count": -5}))
    elif damage == "bool":
        path.write_text(json.dumps({"schema": 1, "count": True}))
    else:
        path.unlink()
        path.mkdir()
    state = UnknownLedger(tmp_path).state()
    assert state.corrupt and state.blocks
    store.start("x")
    ok_call(store)
    with pytest.raises(RunRefused) as err:
        store.end("PASS")
    assert err.value.code == "unknown_pending"


def test_w2_2_an_unreadable_ledger_file_is_replaced_by_a_fresh_count_with_a_note(tmp_path):
    (tmp_path / "unknown-pending.json").write_text("x")
    (tmp_path / "unknown-pending.json").chmod(0o000)
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "t", "class": "UNKNOWN"})
    doc = json.loads((tmp_path / "unknown-pending.json").read_text())
    assert doc["count"] == 1 and "replaced_corrupt_file" in doc["entries"][-1]


def test_w2_2_ledger_failure_surfaces_as_record_error(tmp_path, monkeypatch):
    store = make(tmp_path)
    store.start("a")
    monkeypatch.setattr(UnknownLedger, "_write", lambda self, doc: (_ for _ in ()).throw(OSError(28, "full")))
    with pytest.raises(RecordError, match="pending list"):
        store.record({"tool": "t", "class": "UNKNOWN"})


# ---- decision 3: in-flight ----------------------------------------------------------------------
@pytest.mark.parametrize("provider", [lambda: 1, lambda: True, lambda: "0", lambda: (_ for _ in ()).throw(RuntimeError("x"))])
def test_in_flight_call_or_unreadable_count_refuses_pass(tmp_path, provider):
    store = make(tmp_path, inflight=provider)
    store.start("a")
    ok_call(store)
    with pytest.raises(RunRefused) as err:
        store.end("PASS")
    assert err.value.code == "in_flight"
    assert store.end("UNPROVEN").verdict == "UNPROVEN"


def test_in_flight_reaches_the_tool_as_busy(tmp_path):
    run, specs = rig(tmp_path, inflight=lambda: 2)
    call(specs["n3ds_run_start"], label="a")
    ok_call(run)
    assert call(specs["n3ds_run_end"], verdict="PASS").reason is Reason.BUSY


# ---- decision 4: latch seen during the run -------------------------------------------------------
def test_note_latch_blocks_pass_even_after_the_latch_is_cleared(tmp_path):
    store = make(tmp_path)
    store.start("a")
    ok_call(store)
    store.note_latch("combo lost")
    ok_call(store)
    with pytest.raises(RunRefused) as err:
        store.end("PASS")  # latched=None: the live latch is clear
    assert err.value.code == "latched_earlier" and "combo lost" in err.value.text


def test_the_first_latch_is_the_one_named(tmp_path):
    store = make(tmp_path)
    store.start("a")
    ok_call(store)
    store.note_latch("first")
    store.note_latch("second")
    store.record({"tool": "t", "class": "FAILED", "latch": "third"})
    with pytest.raises(RunRefused, match="first"):
        store.end("PASS")


def test_note_latch_with_no_run_open_does_not_poison_the_next_run(tmp_path):
    store = make(tmp_path)
    store.note_latch("between runs")
    store.start("a")
    ok_call(store)
    assert store.end("PASS").verdict == "PASS"


# ---- W2-5: no fail-open defaults ----------------------------------------------------------------
def test_run_store_requires_inflight():
    with pytest.raises(TypeError):
        RunStore(Path("/nonexistent"), FakeClock())  # type: ignore[call-arg]
    with pytest.raises(ValueError):
        RunStore(Path("/nonexistent"), FakeClock(), inflight=None)  # type: ignore[arg-type]


@pytest.mark.parametrize("pid", [0, -1, True, 2**40, "7"])
def test_bad_pid_raises_at_construction(tmp_path, pid):
    with pytest.raises(ValueError):
        make(tmp_path, pid=pid)


# ---- W2-6 / W2-7: the flock ---------------------------------------------------------------------
def test_second_store_in_this_process_is_refused_and_the_first_run_is_untouched(tmp_path):
    first = make(tmp_path)
    first.start("a")
    ok_call(first)
    with pytest.raises(RunRefused) as err:
        make(tmp_path).start("b")
    assert err.value.code == "run_owned"
    assert not any(r.get("event") == "end" for r in rows(first))
    first.end("FAIL")
    assert make(tmp_path).start("c").label == "c"  # the lock is free again


def test_two_stores_starting_at_once_exactly_one_wins(tmp_path):
    stores = [make(tmp_path) for _ in range(6)]
    results: list[str] = []
    barrier = threading.Barrier(len(stores))

    def go(store: RunStore) -> None:
        barrier.wait()
        try:
            store.start("race")
            results.append("won")
        except RunRefused as exc:
            results.append(exc.code)

    threads = [threading.Thread(target=go, args=(s,)) for s in stores]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == ["run_owned"] * 5 + ["won"]


CHILD = textwrap.dedent(
    """
    import sys, time
    from pathlib import Path
    from threeds_mcp.run import RunStore
    class C:
        def wall(self): return time.time()
    store = RunStore(Path(sys.argv[1]), C(), inflight=lambda: 0)
    store.start("child")
    store.record({"tool": "t", "class": "OK"})
    print("ready", flush=True)
    sys.stdin.read()
    """
)


def _child(tmp_path: Path) -> subprocess.Popen:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", CHILD, str(tmp_path)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.PIPE, cwd=ROOT, env=env,
    )
    assert proc.stdout.readline().strip() == b"ready", proc.stderr.read()
    return proc


def test_a_second_process_owns_the_run_until_it_dies_then_recovery_closes_it(tmp_path):
    child = _child(tmp_path)
    try:
        with pytest.raises(RunRefused) as err:
            make(tmp_path).start("mine")
        assert err.value.code == "run_owned" and f"pid {child.pid}" in err.value.text
        folder = next(p for p in (tmp_path / "runs").iterdir() if p.is_dir())
        child.send_signal(signal.SIGKILL)  # a crash: no clean end
        child.wait(timeout=10)
        mine = make(tmp_path)
        mine.start("after")
        last = json.loads((folder / "transcript.jsonl").read_text().splitlines()[-1])
        assert last["event"] == "end" and last["recovered"] is True and f"pid {child.pid}" in last["reason"]
    finally:
        child.kill()
        child.wait(timeout=10)
        for stream in (child.stdin, child.stdout, child.stderr):
            if stream:
                stream.close()


@pytest.mark.parametrize("junk", ['{"folder": "x", "pid": 10', "[]", '{"folder": 5, "pid": "7"}', "\x00\x01", '{"pid": 1e400}'])
def test_a_corrupt_marker_never_raises_and_is_replaced(tmp_path, junk):
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / ".open.json").write_text(junk)
    assert make(tmp_path).start("fine").label == "fine"


def test_run_owned_text_names_the_marker_and_the_way_out(tmp_path):
    make(tmp_path, pid=111).start("live")
    with pytest.raises(RunRefused) as err:
        make(tmp_path).start("mine")
    text = err.value.text
    assert str(tmp_path / "runs" / ".open.json") in text and "End that server" in text and "pid 111" in text


# ---- W2-9: recovery -----------------------------------------------------------------------------
def test_recovery_after_a_torn_tail_writes_a_fresh_row_marked_torn(tmp_path):
    clock = FakeClock()
    crashed = make(tmp_path, clock)
    crashed.start("crash")
    ok_call(crashed)
    with tpath(crashed).open("a") as handle:
        handle.write('{"event":"own_file","act')
    path = tpath(crashed)
    crash(crashed)
    make(tmp_path, clock).start("after")
    last = json.loads(path.read_text().splitlines()[-1])
    assert last["event"] == "end" and last["torn_tail"] is True and last["verdict"] == "UNPROVEN"


def test_recovery_leaves_a_properly_ended_run_alone(tmp_path):
    clock = FakeClock()
    first = make(tmp_path, clock)
    first.start("done")
    ok_call(first)
    path = tpath(first)
    before = path.read_text()
    marker = tmp_path / "runs" / ".open.json"
    # forge the leftover: the run did end, but the marker survived (crash between the end line and the unlink)
    first.end("FAIL")
    after_end = path.read_text()
    marker.write_text(json.dumps({"folder": path.parent.name, "pid": 1}))
    make(tmp_path, clock).start("next")
    assert path.read_text() == after_end and before != after_end


def test_recovery_decides_by_the_last_parsed_event_not_by_substring(tmp_path):
    clock = FakeClock()
    crashed = make(tmp_path, clock)
    crashed.start("crash")
    crashed.record({"tool": "t", "args": {"x": '"event":"end"'}, "event_note": '"event":"end"', "class": "OK"})
    crash(crashed)
    path = tpath(crashed)
    make(tmp_path, clock).start("after")
    assert json.loads(path.read_text().splitlines()[-1])["event"] == "end"


# ---- W2-10 .. W2-13: file identity, truncation, failed writes, directory fsync --------------------
def test_a_replaced_transcript_file_is_refused_not_written_to_the_old_inode(tmp_path):
    store = make(tmp_path)
    store.start("a")
    path = tpath(store)
    path.rename(path.with_name("moved.jsonl"))
    path.write_text("")  # a new file under the same name
    with pytest.raises(RecordError, match="deleted or replaced"):
        store.record({"tool": "t", "class": "OK"})
    assert path.read_text() == ""


def test_a_hard_linked_then_unlinked_transcript_is_refused(tmp_path):
    store = make(tmp_path)
    store.start("a")
    path = tpath(store)
    path.unlink()
    with pytest.raises(RecordError):
        store.record({"tool": "t"})


def test_truncating_the_tail_is_reported_and_records_refuses(tmp_path):
    store = make(tmp_path)
    store.start("a")
    for n in range(3):
        store.record({"event": "own_file", "action": "created", "path": f"sdmc:/3ds-mcp/{n}"})
    path = tpath(store)
    path.write_text("\n".join(path.read_text().splitlines()[:-1]) + "\n")  # drop only the last line
    report = store.integrity()
    assert report["ok"] is False and report["truncated"] is True and report["gaps"] == [3]
    with pytest.raises(TranscriptBroken):
        store.records("own_file")
    with pytest.raises(RunRefused) as err:
        store.end("PASS")  # and PASS is refused on a broken transcript
    assert err.value.code in {"broken", "no_calls"}


def test_reordered_signed_lines_are_a_chain_break(tmp_path):
    store = make(tmp_path)
    store.start("a")
    for n in range(3):
        store.record({"event": "own_file", "action": "created", "path": f"sdmc:/3ds-mcp/{n}"})
    path = tpath(store)
    lines = path.read_text().splitlines()
    lines[2], lines[3] = lines[3], lines[2]  # every signed line and seq is still present, only the order changed
    path.write_text("\n".join(lines) + "\n")
    report = store.integrity()
    assert report["gaps"] == [] and report["chain_ok"] is False and report["ok"] is False
    with pytest.raises(TranscriptBroken):
        store.records("own_file")


def test_a_validly_signed_line_with_a_wrong_prev_is_a_chain_break(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/a"})
    path = tpath(store)
    lines = path.read_text().splitlines()
    body = json.loads(lines[1])
    body.pop("_hmac")
    body["_prev"] = "00" * 32  # signed with the right key, but not following line 0
    forged, _mac = store._sink.sign(body)
    path.write_text(lines[0] + "\n" + forged + "\n")
    assert store.integrity()["chain_ok"] is False
    with pytest.raises(TranscriptBroken):
        store.records("own_file")


def test_a_failed_write_breaks_the_store_cuts_the_partial_line_and_never_reuses_a_seq(tmp_path, monkeypatch):
    store = make(tmp_path)
    store.start("a")
    ok_call(store)
    size = tpath(store).stat().st_size
    real = os.write
    monkeypatch.setattr(tr.os, "write", lambda fd, data: real(fd, bytes(data[:5])) and (_ for _ in ()).throw(OSError(5, "EIO")))
    with pytest.raises(RecordError):
        ok_call(store)
    monkeypatch.setattr(tr.os, "write", real)
    assert tpath(store).stat().st_size == size  # ftruncate removed the 5 stray bytes
    for _ in range(3):
        with pytest.raises(RecordError, match="closed until a new run"):
            ok_call(store)
    assert [r["_seq"] for r in rows(store)] == [0, 1]
    with pytest.raises(RunRefused) as err:
        store.end("PASS")
    assert err.value.code == "broken"


def test_ending_a_broken_run_raises_but_the_next_start_closes_it_unproven(tmp_path, monkeypatch):
    clock = FakeClock()
    store = make(tmp_path, clock)
    store.start("a")
    ok_call(store)
    path = tpath(store)
    real = os.fsync
    monkeypatch.setattr(tr.os, "fsync", lambda fd: (_ for _ in ()).throw(OSError(5, "EIO")))
    with pytest.raises(RecordError):
        ok_call(store)
    with pytest.raises(RecordError):
        store.end("FAIL")
    monkeypatch.setattr(tr.os, "fsync", real)
    assert store.current() is None  # the run is closed and the lock is released
    make(tmp_path, clock).start("b")
    assert json.loads(path.read_text().splitlines()[-1])["recovered"] is True


def test_the_run_folder_marker_and_transcript_parents_are_fsynced(tmp_path, monkeypatch):
    synced: list[int] = []
    real = os.fsync

    def spy(fd):
        if stat.S_ISDIR(os.fstat(fd).st_mode):
            synced.append(fd)
        return real(fd)

    monkeypatch.setattr(os, "fsync", spy)
    make(tmp_path).start("a")
    assert len(synced) >= 3  # runs/ after mkdir of the folder, the folder after the transcript, runs/ after the marker


# ---- W2-14: symlinks ----------------------------------------------------------------------------
def test_a_symlinked_run_folder_named_by_the_marker_is_not_followed(tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "transcript.jsonl").write_text("x\n")
    runs = tmp_path / "state" / "runs"
    runs.mkdir(parents=True)
    (runs / "20270101T000000Z-evil").symlink_to(victim)
    (runs / ".open.json").write_text(json.dumps({"folder": "20270101T000000Z-evil", "pid": 5}))
    make(tmp_path / "state").start("ok")
    assert (victim / "transcript.jsonl").read_text() == "x\n"


@pytest.mark.parametrize("name", ["..", "a/b", ".hidden", "20270101T000000Z-", "x" * 5, "20270101T000000Z-ok\n"])
def test_recovery_only_considers_names_matching_the_run_folder_pattern(tmp_path, name):
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / ".open.json").write_text(json.dumps({"folder": name, "pid": 5}))
    make(tmp_path).start("ok")  # must not raise and must not touch anything named by `name`


def test_a_transcript_symlink_inside_the_folder_is_not_followed(tmp_path):
    target = tmp_path / "t.txt"
    target.write_text("keep\n")
    runs = tmp_path / "state" / "runs"
    folder = runs / "20270101T000000Z-x"
    folder.mkdir(parents=True)
    (folder / "transcript.jsonl").symlink_to(target)
    (runs / ".open.json").write_text(json.dumps({"folder": folder.name, "pid": 5}))
    make(tmp_path / "state").start("ok")
    assert target.read_text() == "keep\n"


# ---- W2-15 / W2-16: redaction -------------------------------------------------------------------
HIDDEN = ["passphrase", "api-key", "apiKey", "api_key", "API_KEY", "pwd", "cookie", "bearer", "pin", "password", "passwd", "secret",
          "token", "access_token", "private_key", "accessKey", "session_id", "credential", "credentials", "authorization",
          "auth", "AUTH", "auth_token", "client.secret", "my pin", "code", "bind_code", "apikey", "host_digest", "hostDigest", "peer", "host", "addr"]
VISIBLE = ["exit_code", "status_code", "opcode", "barcode", "author", "auth_ok", "tokens", "pinned", "keyboard", "session",
           "private", "access", "api", "key", "coder", "authority", "passes", "sdmc_path", "lease_left_s", "path", "digest", "plan_digest"]  # S4: a plan's digest is evidence


@pytest.mark.parametrize("key", HIDDEN)
def test_secret_keys_are_hidden(key):
    assert rd.is_secret_key(key), key


@pytest.mark.parametrize("key", VISIBLE)
def test_innocent_keys_stay_visible(key):
    assert not rd.is_secret_key(key), key


def test_redaction_applies_at_any_depth_and_in_lists(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "t", "args": {"a": [{"Pin": "1234"}, {"exit_code": 3}], "b": {"c": {"apiKey": "k"}}}})
    args = rows(store)[1]["args"]
    assert args["a"][0]["Pin"] == "[redacted]" and args["a"][1]["exit_code"] == 3 and args["b"]["c"]["apiKey"] == "[redacted]"


@pytest.mark.parametrize(
    ("raw", "must_not_contain"),
    [
        ("ftp://user:hunter2@host/x", "hunter2"),
        ("https://u:p%40ss@h.example/a?b=c", "p%40ss"),
        ("Authorization: Bearer abc.DEF-123_x", "abc.DEF-123_x"),
        ("login password=swordfish now", "swordfish"),
        ("Token: s3cr3t!", "s3cr3t"),
        ("pwd = hunter3", "hunter3"),
        ("secret:xyz987", "xyz987"),
        ("passphrase=open sesame", "open"),
    ],
)
def test_secret_looking_values_are_masked_in_any_string(tmp_path, raw, must_not_contain):
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "t", "note": raw, "args": {"free": raw}})
    store.end("FAIL", note=raw)
    folder = next(p for p in (tmp_path / "runs").iterdir() if p.is_dir())
    text = (folder / "transcript.jsonl").read_text()
    assert must_not_contain not in text


def test_url_userinfo_keeps_scheme_user_and_host(tmp_path):
    out = rd.Scrubber().text("see ftp://bob:hunter2@host/x and https://example.org/y")
    assert out == "see ftp://bob:***@host/x and https://example.org/y"


# ---- W2-17: home and login name -----------------------------------------------------------------
def test_home_prefix_and_login_name_are_masked(tmp_path, monkeypatch):
    home = tmp_path / "Users" / "zzlongname"
    home.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(rd.getpass, "getuser", lambda: "zzlongname")
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "n3ds_install", "args": {"path": str(home / "b" / "app.cia")}, "note": "owner zzlongname ran it",
                  "other": f"{home.resolve()}/x"})
    row = rows(store)[1]
    assert row["args"]["path"] == "~/b/app.cia" and row["note"] == "owner <user> ran it" and row["other"] == "~/x"
    assert "zzlongname" not in tpath(store).read_text()


def test_a_short_login_name_is_left_alone_and_whole_words_only(monkeypatch):
    monkeypatch.setattr(rd.getpass, "getuser", lambda: "al")
    assert rd.Scrubber().text("al went home") == "al went home"
    monkeypatch.setattr(rd.getpass, "getuser", lambda: "bob")
    scrub = rd.Scrubber()
    assert scrub.text("bob and bobby and bob_x and xbob") == "<user> and bobby and bob_x and xbob"


# ---- W2-18: the 16 KiB cap ----------------------------------------------------------------------
def test_over_the_cap_the_longest_strings_are_shortened_first_and_keys_and_path_survive(tmp_path):
    store = make(tmp_path)
    store.start("a")
    big = {"path": "sdmc:/3ds-mcp/f.bin", "a": "x" * 9000, "b": "y" * 7000, "small": "keep me", "n": 7}
    store.record({"tool": "n3ds_put", "class": "OK", "reason": "", "latch": "", "call_id": "c1", "args": big, "note": "z" * 600})
    raw = tpath(store).read_text().splitlines()[1]
    row = json.loads(raw)
    assert len(raw) + 1 <= rd.MAX_LINE_BYTES and row["_truncated"] is True
    assert row["args"]["path"] == "sdmc:/3ds-mcp/f.bin" and row["args"]["small"] == "keep me" and row["args"]["n"] == 7
    assert set(row["args"]) == set(big)  # every key kept
    assert "truncated" in row["args"]["a"] and "9000 chars" in row["args"]["a"]
    assert row["tool"] == "n3ds_put" and row["call_id"] == "c1"


def test_a_line_just_over_the_cap_loses_only_what_it_must(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "t", "class": "OK", "args": {"a": "x" * 9000, "b": "y" * 7300}})
    row = rows(store)[1]
    cut = [k for k in ("a", "b") if "truncated" in row["args"][k]]
    assert cut == ["a"]  # only the longest string had to go


def test_protected_values_are_shortened_only_after_everything_else(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "t", "class": "OK", "args": {"path": "p" * 20000, "other": "o" * 600}})
    row = rows(store)[1]
    assert row["args"]["other"].startswith("o" * 32) and "truncated" in row["args"]["path"]


def test_args_are_replaced_wholesale_only_if_still_over_the_cap(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "t", "class": "OK", "args": {f"k{i}": "v" * 100 for i in range(400)}})
    raw = tpath(store).read_text().splitlines()[1]
    row = json.loads(raw)
    assert len(raw) + 1 <= rd.MAX_LINE_BYTES and row["tool"] == "t" and row["class"] == "OK"
    assert row["_truncated"] is True and isinstance(row["args"], str) and row["args"].startswith("[truncated dict")


def test_truncated_lines_still_verify_and_chain(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/a", "x": "q" * 40000})
    store.record({"event": "own_file", "action": "created", "path": "sdmc:/3ds-mcp/b"})
    assert store.integrity()["ok"] is True and len(store.records("own_file")) == 2


# ---- W2-19: reserved keys -----------------------------------------------------------------------
@pytest.mark.parametrize("key", rd.RESERVED)
def test_every_reserved_top_level_key_is_refused_with_its_name(tmp_path, key):
    store = make(tmp_path)
    store.start("a")
    with pytest.raises(RecordError, match=key):
        store.record({"tool": "t", key: "x"})
    assert len(rows(store)) == 1


# ---- W2-25: norun cap, zero-call PASS, other numerics ---------------------------------------------
def test_norun_log_is_capped_keeps_the_newest_lines_and_still_counts_unknowns(tmp_path, monkeypatch):
    monkeypatch.setattr(tr, "NORUN_MAX_BYTES", 20_000)
    store = make(tmp_path)
    for index in range(120):
        store.record({"tool": "t", "i": index, "class": "UNKNOWN" if index % 10 == 0 else "OK", "pad": "p" * 100})
    path = tmp_path / "runs" / "_norun.jsonl"
    assert path.stat().st_size <= 20_000
    kept = [json.loads(r)["i"] for r in path.read_text().splitlines()]
    assert kept[-1] == 119 and kept[0] > 0 and kept == sorted(kept)
    assert json.loads((tmp_path / "unknown-pending.json").read_text())["count"] == 12  # none lost to the trim


def test_pass_with_no_console_call_is_refused(tmp_path):
    store = make(tmp_path)
    store.start("a")
    with pytest.raises(RunRefused) as err:
        store.end("PASS")
    assert err.value.code == "no_calls" and "no console call in this run" in err.value.text


def test_run_tool_calls_and_non_console_calls_do_not_count_as_console_calls(tmp_path):
    store = make(tmp_path)
    store.start("a")
    store.record({"tool": "n3ds_run_start", "class": "OK"})
    store.record({"tool": "n3ds_status", "class": "OK", "console": False})
    with pytest.raises(RunRefused, match="no console call"):
        store.end("PASS")
    store.record({"tool": "n3ds_press", "class": "OK", "console": True})
    assert store.end("PASS").verdict == "PASS"


def test_end_summary_carries_the_new_fields(tmp_path):
    store = make(tmp_path)
    info = store.start("a")
    ok_call(store)
    store.note_latch("x")
    store.end("FAIL")
    end = json.loads((Path(info.folder) / "transcript.jsonl").read_text().splitlines()[-1])
    assert end["summary"]["console_calls"] == 1 and end["summary"]["first_latch"] == "x"


def test_records_is_a_clean_empty_list_with_no_run(tmp_path):
    assert make(tmp_path).records("own_file") == []
