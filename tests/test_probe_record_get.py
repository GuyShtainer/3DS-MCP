"""SDL-A5 (plan A.3 S4, Q1a and Q1b): ``n3ds_probe_record_get`` copies a recording to the run folder after a check, then deletes it from the
card; the ``asked`` line is the fence. Against the fake app on virtual time ([F] fails on the code before SDL-A5)."""

from __future__ import annotations

import struct
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from tests.test_appprobe_service import Rig, classify
from threeds_mcp.appprobe import request as rq
from threeds_mcp.appprobe.request import SCRIPT_MAX_BYTES
from threeds_mcp.appprobe.tools import build_probe_tools
from threeds_mcp.server.facade import RunInfo
from threeds_mcp.server.results import ResultClass, Reason, Refused

pytestmark = pytest.mark.anyio

FOLDER = "sdmc:/3ds-mcp/probe/0MCPTEST"


def notes(rig: Rig, phase: str) -> list[dict]:
    return [e for e in rig.service.run.entries if e.get("event") == "probe_tidy" and e.get("phase") == phase]


async def recorded(rig: Rig, tmp_path, frames: int = 20) -> tuple[str, str]:
    """(path on the card, name) of a recording the fake app wrote; the run folder is ``tmp_path``."""
    rig.service.run._current = RunInfo(str(tmp_path), "t", "2027-01-15T08:00:00Z")  # noqa: SLF001
    rec = await rig.service.record("testapp", rig.effect(), frames)
    return rec["file"], rec["file"].rsplit("/", 1)[-1]


async def test_a_fetch_saves_the_checked_recording_then_deletes_it_from_the_card(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    card = rig.sd.names[name]
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert (tmp_path / "probe" / name).read_bytes() == card and data["file"] == str(tmp_path / "probe" / name)
    assert data["frames"] == 20 and data["bytes"] == len(card) and data["deleted"] is True
    assert name not in rig.sd.names and [p for p, _ in rig.files.tidy_calls] == [path]
    assert rig.files.tidy_calls[0][1] <= 5.0


async def test_a_bare_name_works_too_and_a_second_fetch_finds_nothing(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    _path, name = await recorded(rig, tmp_path)
    assert (await rig.service.record_get("testapp", rig.effect(), name))["deleted"] is True
    kind, reason, _ = await classify(rig, rig.service.record_get("testapp", rig.effect(), name))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER)


@pytest.mark.parametrize("damage", ["magic", "crc", "short"])
async def test_a_recording_that_fails_the_check_is_failed_and_nothing_is_deleted(tmp_path, damage) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    good = rig.sd.names[name]
    rig.sd.names[name] = {"magic": b"MCPS" + good[4:], "crc": good[:-1] + bytes([good[-1] ^ 1]), "short": good[:-5]}[damage]
    kind, reason, _ = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("FAILED", Reason.PROBE_BAD_ANSWER)
    assert name in rig.sd.names and rig.files.tidy_calls == [] and not (tmp_path / "probe" / name).exists()


async def test_a_missing_recording_is_failed_and_nothing_is_deleted(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    rig.app.write_rec = False  # an app that has not written it
    path, _name = await recorded(rig, tmp_path)
    kind, reason, _ = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NO_ANSWER) and rig.files.tidy_calls == []


async def test_no_run_folder_means_no_copy_and_no_delete(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    rig.service.run._current = None  # noqa: SLF001
    kind, _reason, exc = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert kind == "FAILED" and "run folder" in exc.text
    assert name in rig.sd.names and rig.files.tidy_calls == []


async def test_a_copy_that_cannot_be_written_deletes_nothing(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    (tmp_path / "probe").write_bytes(b"in the way")  # probe/ cannot be made
    kind, _reason, _exc = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert kind == "FAILED" and name in rig.sd.names and rig.files.tidy_calls == []


@pytest.mark.parametrize(
    "bad",
    [f"{FOLDER}/scr-00000001-00000002.bin", f"{FOLDER}/rsp-00000001-00000002.bin", f"{FOLDER}/req-00000001-00000002.bin", f"{FOLDER}/boot.txt",
     "sdmc:/3ds-mcp/probe/OTHER/rec-00000001-00000002.bin", f"{FOLDER}/sub/rec-00000001-00000002.bin", f"{FOLDER}/rec-00000001-00000002.bin.tmp",
     "rec-1-2.bin", "", "../rec-00000001-00000002.bin", f"{FOLDER}/REC-00000001-00000002.BIN"],
)  # fmt: skip
async def test_a_name_that_is_not_a_rec_of_this_session_in_this_folder_is_refused_before_any_packet(tmp_path, bad) -> None:  # [F]
    rig = Rig(minor=2)
    await recorded(rig, tmp_path)
    steps, tidies = len(rig.files.log), len(rig.files.tidy_calls)
    kind, reason, _ = await classify(rig, rig.service.record_get("testapp", rig.effect(), bad))
    assert kind == "REFUSED" and reason in (Reason.BAD_ARGUMENT, Reason.PATH_POLICY)
    assert len(rig.files.log) == steps and len(rig.files.tidy_calls) == tidies


async def test_a_rec_of_another_session_is_refused_before_any_packet(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    await recorded(rig, tmp_path)
    steps = len(rig.files.log)
    other = rig.service.transport.session ^ 1
    with pytest.raises(Refused):
        await rig.service.record_get("testapp", rig.effect(), f"{FOLDER}/rec-{other:08x}-00000002.bin")
    assert len(rig.files.log) == steps


async def test_the_asked_line_is_written_before_the_record_request_goes_out(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    _path, name = await recorded(rig, tmp_path)
    seq = name.removesuffix(".bin").split("-")[2]
    steps = [(step, n) for step, n, _t in rig.files.log]
    asked = steps.index(("asked", name))
    request = next(i for i, (step, n) in enumerate(steps) if step == "req_stat" and n.endswith(f"-{seq}.bin"))
    assert asked < request


async def test_a_recording_without_an_asked_line_is_copied_but_never_deleted(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    rig.files.records.entries.clear()  # this run never asked for it (an old file, a lost line)
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["deleted"] is False and name in rig.sd.names and (tmp_path / "probe" / name).exists()
    (note,) = notes(rig, "failed")
    assert note["path"] == path


async def test_an_asked_line_that_could_not_be_written_leaves_the_recording_on_the_card(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    rig.files.records.fail_asked = OSError("disk full")
    path, name = await recorded(rig, tmp_path)  # the request itself still goes
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["deleted"] is False and name in rig.sd.names


async def test_a_failed_delete_leaves_the_answer_ok_with_deleted_false_and_a_note(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    rig.files.fail_next["tidy_delete"] = RuntimeError("the delete did not settle")
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["deleted"] is False and (tmp_path / "probe" / name).exists() and name in rig.sd.names
    assert "did not settle" in notes(rig, "failed")[0]["error"] and rig.service.run.latches == []
    again = await rig.service.record_get("testapp", rig.effect(), path)  # a second call tries the delete again
    assert again["deleted"] is True and name not in rig.sd.names


async def test_a_cancel_during_the_delete_propagates(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, _name = await recorded(rig, tmp_path)
    rig.files.fail_next["tidy_delete"] = anyio.get_cancelled_exc_class()()
    with pytest.raises(anyio.get_cancelled_exc_class()):
        await rig.service.record_get("testapp", rig.effect(), path)
    assert notes(rig, "failed") == []


async def test_a_slow_delete_stays_within_its_cap(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, _name = await recorded(rig, tmp_path)
    rig.files.stalls["tidy_delete"] = 60.0
    started = rig.world.t
    deadline = started + 100.0
    from threeds_mcp.appprobe.transport_files import Effect

    data = await rig.service.record_get("testapp", Effect(rig.pending.append, rig.pending.clear, lambda: deadline - rig.world.t), path)
    assert data["deleted"] is False and rig.world.t - started < 100.0 - 2.0  # the delete cost at most its cap, the gate's time was not used up
    assert notes(rig, "failed")


async def test_no_delete_starts_without_the_time_for_its_cap_and_the_slack(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    rig.left = 3.0
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["deleted"] is False and rig.files.tidy_calls == [] and (tmp_path / "probe" / name).exists()
    assert notes(rig, "skipped")


async def test_the_tool_replies_ok_with_the_copy_and_refuses_in_its_precheck(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    specs, prechecks = build_probe_tools(SimpleNamespace(calibration=rig.cal), rig.service)
    spec = next(s for s in specs if s.name == "n3ds_probe_record_get")
    assert spec.kind.value == "console" and not spec.needs_gdb and spec.precheck is prechecks["n3ds_probe_record_get"]
    with pytest.raises(Refused):
        prechecks["n3ds_probe_record_get"]({"app": "testapp", "file": f"{FOLDER}/rsp-00000001-00000002.bin"})
    path, name = await recorded(rig, tmp_path)
    prechecks["n3ds_probe_record_get"]({"app": "testapp", "file": path})
    session = SimpleNamespace(mark_effect_pending=rig.pending.append, clear_effect_pending=rig.pending.clear, time_left_s=lambda: 1e9)
    result = await spec.fn(session, "testapp", path)
    assert result.cls is ResultClass.OK and result.data["deleted"] is True and name not in rig.sd.names
    assert "n3ds_probe_record_get" in next(s for s in specs if s.name == "n3ds_probe_record").description
    assert spec.budget_for({"app": "testapp"}).deadline_s > 40.0


# ---- SDL-A5F: review fixes ---------------------------------------------------------------------------------------------
async def test_a_second_fetch_of_the_same_bytes_keeps_the_saved_file_without_a_write(tmp_path, monkeypatch) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    await rig.service.record_get("testapp", rig.effect(), path)
    rig.sd.names[name] = (tmp_path / "probe" / name).read_bytes()  # the card has it again (a lost delete)
    mtime = (tmp_path / "probe" / name).stat().st_mtime_ns
    monkeypatch.setattr(Path, "write_bytes", lambda *a, **k: pytest.fail("a write went out"))
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["file"] == str(tmp_path / "probe" / name) and (tmp_path / "probe" / name).stat().st_mtime_ns == mtime
    assert data["deleted"] is False and not list((tmp_path / "probe").glob("*.part"))  # the first delete wrote its removed line: no second one


async def test_a_differing_file_in_the_run_folder_is_never_replaced_and_the_card_copy_stays(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    (tmp_path / "probe").mkdir()
    (tmp_path / "probe" / name).write_bytes(b"older, other bytes")
    kind, reason, _ = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("FAILED", Reason.PROBE_NAME_TAKEN)
    assert (tmp_path / "probe" / name).read_bytes() == b"older, other bytes" and name in rig.sd.names and rig.files.tidy_calls == []


async def test_a_write_that_dies_half_way_leaves_no_truncated_file(tmp_path, monkeypatch) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)

    def dies(self, data):  # noqa: ANN001, ANN202
        self.open("wb").write(data[:3])  # the name is partly written, then the write fails
        raise OSError("disk full")

    monkeypatch.setattr(Path, "write_bytes", dies)
    kind, _reason, _exc = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert kind == "FAILED" and name in rig.sd.names and rig.files.tidy_calls == []
    assert not (tmp_path / "probe" / name).exists() and not list((tmp_path / "probe").glob("*.part"))


async def test_a_file_over_the_size_limit_is_failed_with_no_fetch_and_no_delete(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    rig.sd.names[name] = b"\0" * (SCRIPT_MAX_BYTES + 1)
    gets = len(rig.files.log)
    kind, reason, exc = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("FAILED", Reason.PROBE_BAD_ANSWER) and "nothing was deleted" in exc.text
    assert not [1 for step, n, _t in rig.files.log[gets:] if step.startswith("get") or step == "read"]
    assert name in rig.sd.names and rig.files.tidy_calls == [] and not (tmp_path / "probe" / name).exists()


async def test_a_version_2_recording_is_rejected_not_saved_and_not_deleted(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    good = rig.sd.names[name]
    frames = good[16:]  # a well-formed version 2 file (32-byte header, no flags): only its version stops it
    rig.sd.names[name] = good[:4] + struct.pack("<III", 2, 20, struct.unpack_from("<I", good, 12)[0]) + bytes(16) + frames
    kind, reason, exc = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("FAILED", Reason.PROBE_BAD_ANSWER) and "version 1" in exc.text
    assert name in rig.sd.names and rig.files.tidy_calls == [] and not (tmp_path / "probe" / name).exists()


async def test_a_delete_that_returns_false_leaves_ok_with_deleted_false_and_a_skipped_note(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)

    async def stale(*_a, **_k) -> bool:
        return False  # a stale route: nothing was sent

    rig.files.delete_probe_own = stale
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["deleted"] is False and name in rig.sd.names and (tmp_path / "probe" / name).exists()
    assert notes(rig, "skipped") and rig.service.run.latches == []


async def test_a_files_layer_with_no_delete_method_is_a_skipped_note_and_deleted_false(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await recorded(rig, tmp_path)
    rig.files.delete_probe_own = None
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["deleted"] is False and name in rig.sd.names
    (note,) = notes(rig, "skipped")
    assert "no delete method" in note["error"]


# ---- SDL-N9: a recording asked for in an older server session, fetched while the ask log has it open -------------------------------
from threeds_mcp.files.asklog import AskLog, rec_fields  # noqa: E402


async def older(rig: Rig, tmp_path, *, log: bool = True) -> tuple[str, str]:
    """(path, name) of a recording asked for in a session that has since ended (a new server session now)."""
    if log:
        rig.files.records.asks = AskLog(lambda: tmp_path)
    path, name = await recorded(rig, tmp_path)
    rig.service.transport.renew_session()
    rig.files.records.entries.clear()  # a new server process has no transcript line of the old session: only the ask proof can delete
    assert int(name.split("-")[1], 16) != rig.service.transport.session
    return path, name


async def test_an_older_sessions_asked_rec_is_fetched_and_deleted(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await older(rig, tmp_path)
    data = await rig.service.record_get("testapp", rig.effect(), path)
    assert data["deleted"] is True and name not in rig.sd.names and (tmp_path / "probe" / name).read_bytes()
    assert rig.files.records.asks.find_open(rec_fields(path))[0] is None  # the removed line closed it
    kind, reason, _ = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("REFUSED", Reason.PATH_POLICY)  # closed: refused, nothing sent


async def test_a_never_asked_older_rec_is_refused_with_nothing_sent(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    await older(rig, tmp_path)
    steps, tidies = len(rig.files.log), len(rig.files.tidy_calls)
    never = f"{FOLDER}/rec-{rig.service.transport.session ^ 1:08x}-00000063.bin"
    kind, reason, exc = await classify(rig, rig.service.record_get("testapp", rig.effect(), never))
    assert (kind, reason) == ("REFUSED", Reason.PATH_POLICY) and "another server session" in exc.text
    assert len(rig.files.log) == steps and len(rig.files.tidy_calls) == tidies


async def test_a_damaged_ask_log_refuses_the_older_rec(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, name = await older(rig, tmp_path)
    with open(tmp_path / "probe-asks.jsonl", "ab") as handle:
        handle.write(b"torn")
    kind, reason, exc = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("REFUSED", Reason.PATH_POLICY) and "cannot be trusted" in exc.text and name in rig.sd.names


async def test_a_files_layer_without_an_ask_log_refuses_the_older_rec(tmp_path) -> None:  # [F]
    rig = Rig(minor=2)
    path, _name = await older(rig, tmp_path, log=False)
    kind, reason, _ = await classify(rig, rig.service.record_get("testapp", rig.effect(), path))
    assert (kind, reason) == ("REFUSED", Reason.PATH_POLICY)
