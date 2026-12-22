"""K10-3a: the Mac side of the kit app (KIT-PLAN 2.K10, K10-0 review B1, B2, S1, S2, S8, N9).

The client talks to a fake transport: a files seam (write ``req-<n>.txt``, read ``res-*.txt`` and the journal tail), a process list
and the launch arming. No console and no emulator; the fake plays the kit app's side of the files, using the same request
format ``kitapp/core/kitreq.c`` parses (``KIT1``, ``key=value`` lines, ``crc=`` last, CRC-32 of the bytes before it).
"""

from __future__ import annotations

import json
import os
import re
import zlib
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from threeds_mcp.kit.client import KitClient, parse_result
from threeds_mcp.kit.tools import build_kit_tools
from threeds_mcp.rosalina.ledger import LEDGER_FILE, BuildRow, LedgerStore
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.server.facade import Manifest, ProcessInfo
from threeds_mcp.server.results import Failed, Reason, Refused, ResultClass, Unknown

pytestmark = pytest.mark.anyio

TITLE = "000400000ABCDE00"
OTHER = "0004000000ABCDEF"
SHA = "a" * 64
SHA2 = "b" * 64
KIT = Manifest("kit", "0004000000F3DE77", "kit", save_size=0)


def crc_hex(body: bytes) -> str:
    return f"{zlib.crc32(body) & 0xFFFFFFFF:08x}"


def parse_request(raw: bytes) -> dict[str, str]:
    """A request as the kit parser reads it: framing and crc checked, keys returned."""
    assert len(raw) <= 4096 and raw.isascii() and raw.endswith(b"\n")
    lines = raw.decode("ascii").split("\n")[:-1]
    assert lines[0] == "KIT1" and lines[-1].startswith("crc=")
    assert lines[-1] == "crc=" + crc_hex(raw[: raw.rindex(b"crc=")]), "the crc covers every byte before its line"
    assert all(len(line) <= 256 for line in lines)
    keys: dict[str, str] = {}
    for line in lines[1:-1]:
        key, _, value = line.partition("=")
        assert key and key not in keys, f"repeated or empty key {line!r}"
        keys[key] = value
    keys["crc"] = lines[-1][4:]
    return keys


def result_bytes(n: int, req_crc: str, result: str = "OK", reason: str = "", last_req: int | None = None, **fields: str) -> bytes:
    lines = ["KIT1", f"id={n}", f"result={result}"]
    if reason:
        lines.append(f"reason={reason}")
    lines += [f"{k}={v}" for k, v in fields.items()]
    lines += [f"last_req={n if last_req is None else last_req}", f"req_crc={req_crc}"]
    body = ("\n".join(lines) + "\n").encode()
    return body + f"crc={crc_hex(body)}\n".encode()


@dataclass
class FakeKit:
    """The kit app's side: ``script(n, keys)`` returns the result file (or None for none); ``last_req`` is its journal's."""

    script: object = None
    last_req: int = 0
    writes: list[tuple[int, bytes]] = field(default_factory=list)
    reads: list[str] = field(default_factory=list)
    launches: list[tuple[object, str, bool]] = field(default_factory=list)
    disarms: list[str] = field(default_factory=list)
    results: dict[str, bytes] = field(default_factory=dict)
    journal: bytes | None = b"begin 3 mod_write /luma/titles/x/locale.txt\n"
    running: int = 0  # polls the process list still shows the kit
    stuck: bool = False
    listed_as: str = "kit"  # the name osdata lists the kit under
    pending: dict[int, dict[str, str]] = field(default_factory=dict)

    # the files seam
    async def put_request(self, n: int, data: bytes) -> None:
        self.writes.append((n, data))
        self.pending[n] = parse_request(data)

    async def read_result(self, name: str) -> bytes | None:
        self.reads.append(name)
        return self.results.get(name)

    async def read_journal_tail(self) -> bytes | None:
        self.reads.append("journal.txt")
        return self.journal

    # the process list
    async def processes(self) -> list[ProcessInfo]:
        if self.stuck or self.running > 0:
            self.running -= 1
            return [ProcessInfo(5, self.listed_as)]
        return []

    # the arming
    async def launch(self, session: object, manifest: Manifest, *, catch: bool = False) -> ProcessInfo:
        self.launches.append((session, manifest.name, catch))
        n = min(self.pending) if self.pending else 0
        if self.script is not None and n:
            keys = self.pending.pop(n)
            answer = self.script(n, keys, self)
            if answer is not None:
                name, raw = answer
                self.results[name] = raw
        return ProcessInfo(5, "kit")

    async def owe_disarm(self, session: object, name: str) -> str | None:
        self.disarms.append(name)
        return ""


def ok_script(**fields: str):
    def script(n: int, keys: dict[str, str], kit: FakeKit):
        kit.last_req = max(kit.last_req, n)
        return f"res-{n}.txt", result_bytes(n, keys["crc"], **fields)

    return script


def make(tmp_path: Path, script=None, *, latch_clear=lambda: False, catch_live=lambda: False, effects=None, **kw):
    fake = FakeKit(script=script)
    client = KitClient(
        "n1", tmp_path, fake, fake.processes, fake, KIT, effects=effects if effects is not None else EffectLedger(tmp_path / "eff"),
        run_id="r1", latch_clear=latch_clear, catch_live=catch_live, poll_s=0.0, max_polls=kw.pop("max_polls", 3), **kw,
    )
    return client, fake


SESSION = object()


# ---- the request on the wire (K10-1a's grammar) ------------------------------------------------------------------------
async def test_a_status_request_is_text_in_the_kit_grammar(tmp_path):
    client, fake = make(tmp_path, ok_script())
    await client.status(SESSION)
    (n, raw), = fake.writes
    keys = parse_request(raw)
    assert n == 1 and keys["op"] == "status" and keys["id"] == "1" and re.fullmatch(r"[0-9a-z]{1,16}", keys["run"])
    assert set(keys) == {"op", "id", "run", "crc"}


async def test_undo_all_is_the_op_undo_with_seq_all_and_plain_status_is_not(tmp_path):
    client, fake = make(tmp_path, ok_script())
    await client.status(SESSION, undo_all=True)
    await client.status(SESSION)
    assert [parse_request(raw)["op"] for _, raw in fake.writes] == ["undo", "status"]
    assert parse_request(fake.writes[0][1])["seq"] == "all"


async def test_locale_carries_region_and_language_or_clear(tmp_path):
    client, fake = make(tmp_path, ok_script())
    await client.locale(SESSION, TITLE, region="USA", language="EN")
    await client.locale(SESSION, TITLE, clear=True)
    first, second = (parse_request(raw) for _, raw in fake.writes)
    assert (first["op"], first["title"], first["region"], first["language"]) == ("locale", TITLE, "usa", "en")
    assert second["clear"] == "1" and "region" not in second


@pytest.mark.parametrize("args", [
    dict(title="123"), dict(title=TITLE + "0"), dict(title=TITLE, region="us a", language="en"),
    dict(title=TITLE, region="usa"), dict(title=TITLE, region="usa", language="en", clear=True), dict(title=TITLE),
])
async def test_a_bad_locale_argument_is_refused_before_any_request(tmp_path, args):
    client, fake = make(tmp_path, ok_script())
    with pytest.raises(Refused) as caught:
        await client.locale(SESSION, **args)
    assert caught.value.reason is Reason.BAD_ARGUMENT and not fake.writes and not fake.launches


# ---- numbering, results, replays (S1) ------------------------------------------------------------------------------------
async def test_numbers_follow_last_req_and_are_kept_per_console(tmp_path):
    client, fake = make(tmp_path, ok_script())
    await client.status(SESSION)
    await client.status(SESSION)
    assert [n for n, _ in fake.writes] == [1, 2]
    again, fake2 = make(tmp_path, ok_script())  # a new server on the same state folder
    await again.status(SESSION)
    assert [n for n, _ in fake2.writes] == [3]
    assert json.loads((tmp_path / "kit-state-n1.json").read_text())["last_req"] == 3


async def test_the_next_number_is_one_above_the_kits_own_last_req(tmp_path):
    def script(n, keys, kit):
        return f"res-{n}.txt", result_bytes(n, keys["crc"], last_req=n + 6)

    client, fake = make(tmp_path, script)
    await client.status(SESSION)
    await client.status(SESSION)
    assert [n for n, _ in fake.writes] == [1, 8]


@pytest.mark.parametrize("damage", ["id", "req_crc", "file_crc", "magic"])
async def test_a_result_that_is_not_ours_is_no_result_and_latches(tmp_path, damage):
    def script(n, keys, kit):
        wrong = {"id": (n + 1, keys["crc"]), "req_crc": (n, "0" * 8)}.get(damage, (n, keys["crc"]))
        raw = result_bytes(wrong[0], wrong[1])
        if damage == "file_crc":
            raw = raw.replace(b"result=OK", b"result=NO")  # a byte changed under the crc line
        if damage == "magic":
            raw = raw.replace(b"KIT1", b"KIT2", 1)
        return f"res-{n}.txt", raw

    client, fake = make(tmp_path, script)
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.KIT_NO_RESULT
    assert len(fake.writes) == 1  # a bad answer is never answered with a second request


async def test_no_result_file_is_unknown_and_the_journal_tail_is_named(tmp_path):
    client, fake = make(tmp_path, script=lambda n, keys, kit: None)
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.KIT_NO_RESULT and "begin 3 mod_write" in caught.value.text
    await_next, fake2 = make(tmp_path, ok_script())
    await await_next.status(SESSION)
    assert fake2.writes[0][0] == 2, "the number of a request that got no result is never used again"


async def test_a_kit_that_never_leaves_osdata_is_no_result_after_the_bound(tmp_path):
    client, fake = make(tmp_path, ok_script(), max_polls=4)
    fake.stuck = True
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.KIT_NO_RESULT and "60 s" in caught.value.text


async def test_a_replayed_answer_renumbers_once_and_sends_again(tmp_path):
    state = {"first": True}

    def script(n, keys, kit):
        if state.pop("first", False):  # the kit's journal is at 5: our request 1 is stale; nothing ran
            return f"res-{n}-replayed.txt", result_bytes(n, keys["crc"], "REFUSED", "req_replayed", last_req=5)
        return f"res-{n}.txt", result_bytes(n, keys["crc"], last_req=n)

    client, fake = make(tmp_path, script)
    reply = await client.status(SESSION)
    assert [n for n, _ in fake.writes] == [1, 6] and len(fake.launches) == 2 and reply.n == 6
    assert fake.disarms == ["kit", "kit"], "one DISARM per ARM"


async def test_a_second_replay_is_refused_not_looped(tmp_path):
    def script(n, keys, kit):
        return f"res-{n}-replayed.txt", result_bytes(n, keys["crc"], "REFUSED", "req_replayed", last_req=n + 4)

    client, fake = make(tmp_path, script)
    with pytest.raises(Refused) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.KIT_REFUSED and "req_replayed" in caught.value.text and len(fake.writes) == 2


async def test_the_client_reads_only_result_files_and_the_journal(tmp_path):
    client, fake = make(tmp_path, ok_script(seq="4", manifest_sha=SHA))
    await client.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "in", copy=4)
    assert fake.reads and all(re.fullmatch(r"res-\d+(-replayed)?\.txt|journal\.txt", name) for name in fake.reads), fake.reads
    assert not any("console" in name for name in fake.reads)  # N8: never a copy's console tag file


# ---- the arming (R1.11, S3) ----------------------------------------------------------------------------------------------
async def test_one_arm_and_one_disarm_per_kit_call_even_when_it_fails(tmp_path):
    client, fake = make(tmp_path, ok_script())
    await client.status(SESSION)
    assert fake.launches == [(SESSION, "kit", False)] and fake.disarms == ["kit"]
    bad, fake2 = make(tmp_path, script=lambda n, keys, kit: None)
    with pytest.raises(Unknown):
        await bad.status(SESSION)
    assert len(fake2.launches) == 1 and fake2.disarms == ["kit"]


async def test_a_live_catch_is_refused_before_any_request_or_launch(tmp_path):
    client, fake = make(tmp_path, ok_script(), catch_live=lambda: True)
    for call in (lambda: client.status(SESSION, undo_all=True), lambda: client.save(SESSION, TITLE, "out")):
        with pytest.raises(Refused) as caught:
            await call()
        assert caught.value.reason is Reason.CATCH_LIVE
    assert not fake.writes and not fake.launches and not fake.disarms


# ---- the kit's answers, mapped (B2, S8, IP-e) ----------------------------------------------------------------------------
@pytest.mark.parametrize(("result", "reason", "exc", "mapped"), [
    ("REFUSED", "title_not_listed", Refused, Reason.KIT_REFUSED),
    ("REFUSED", "journal_unsure", Refused, Reason.KIT_REFUSED),  # a write on an unsure T: nothing ran, so no latch
    ("REFUSED", "game_patching_off", Refused, Reason.GAME_PATCHING_OFF),
    ("FAILED", "backup_bad", Failed, Reason.KIT_REFUSED),
    ("FAILED", "restore_refused", Failed, Reason.RESTORE_REFUSED),
    ("FAILED", "journal_unsure", Unknown, Reason.JOURNAL_UNSURE),
    ("FAILED", "journal_damaged", Unknown, Reason.JOURNAL_UNSURE),
    ("FAILED", "archive_unsure", Unknown, Reason.ARCHIVE_UNSURE),
    ("FAILED", "restore_partial", Unknown, Reason.RESTORE_PARTIAL),
])
async def test_each_kit_answer_maps_to_its_result_kind(tmp_path, result, reason, exc, mapped):
    def script(n, keys, kit):
        return f"res-{n}.txt", result_bytes(n, keys["crc"], result, reason, detail="why", journal="5", fresh="9")

    client, _ = make(tmp_path, script)
    with pytest.raises(exc) as caught:
        await client.save(SESSION, TITLE, "wipe")
    assert caught.value.reason is mapped and reason in caught.value.text
    if mapped in (Reason.ARCHIVE_UNSURE, Reason.RESTORE_PARTIAL, Reason.RESTORE_REFUSED):
        assert "9" in caught.value.text, "the fresh copy's seq is named"


@pytest.mark.parametrize(("reason", "exc"), [("restore_refused", Failed), ("restore_partial", Unknown), ("archive_unsure", Unknown)])
async def test_the_fresh_copy_of_a_refused_or_partial_restore_is_recorded_so_the_fix_line_works(tmp_path, reason, exc):
    """K10-FIX M3: the kit's fresh copy is kept before the answer raises; n3ds_kit_save(op=in, copy=<fresh>) then goes out."""
    def script(n, keys, kit):
        if keys["op"] == "save_wipe":
            owner = {"unsure_title": TITLE, "unsure_kind": "save"} if reason == "archive_unsure" else {}  # K10-FIX3 m-c (1): the kit names the open line's owner
            return f"res-{n}.txt", result_bytes(n, keys["crc"], "FAILED", reason, detail="why", journal="5", fresh="9", fresh_manifest_sha=SHA2, **owner)
        return f"res-{n}.txt", result_bytes(n, keys["crc"])

    client, fake = make(tmp_path, script)
    with pytest.raises(exc):
        await client.save(SESSION, TITLE, "wipe")
    assert {"title": TITLE, "kind": "save", "seq": 9, "manifest_sha": SHA2} in client.copies()
    await client.save(SESSION, TITLE, "in", copy=9)
    sent = parse_request(fake.writes[-1][1])
    assert (sent["op"], sent["copy"], sent["manifest_sha"]) == ("save_in", "9", SHA2)


# ---- ack_unsure, only after a human clear (S8) ---------------------------------------------------------------------------
def _echoing(n, keys, kit):
    """An OK answer as kitops.c run_op sends it: ``acked=<seq>`` rides every answer after a good ack."""
    extra = {"acked": keys["ack_unsure"]} if "ack_unsure" in keys else {}
    return f"res-{n}.txt", result_bytes(n, keys["crc"], **extra)


def unsure_script(n, keys, kit):
    if "ack_unsure" in keys:
        kit.acked = keys["ack_unsure"]
        return _echoing(n, keys, kit)
    return f"res-{n}.txt", result_bytes(n, keys["crc"], "FAILED", "journal_unsure", detail="T changed", journal="5")


async def test_ack_unsure_waits_for_a_human_clear_and_is_sent_once(tmp_path):
    cleared = {"v": False}
    client, fake = make(tmp_path, unsure_script, latch_clear=lambda: cleared["v"])
    with pytest.raises(Unknown) as caught:
        await client.locale(SESSION, TITLE, clear=True)
    assert caught.value.reason is Reason.JOURNAL_UNSURE
    assert (await _status_keys(client, fake))["op"] == "status"
    assert "ack_unsure" not in parse_request(fake.writes[-1][1]), "the latch is still set: no ack"
    cleared["v"] = True
    fake.script = _echoing
    await client.status(SESSION)
    assert parse_request(fake.writes[-1][1])["ack_unsure"] == "5"
    await client.status(SESSION)
    assert "ack_unsure" not in parse_request(fake.writes[-1][1]), "once only"


@pytest.mark.parametrize(("result", "reason"), [("REFUSED", "path_refused"), ("REFUSED", "bad_argument"), ("FAILED", "journal_damaged")])
async def test_an_answer_before_the_ack_keeps_the_ack_queued_for_the_next_call(tmp_path, result, reason):
    """K10-FIX5: a rule refusal, a bad request or a damaged journal is answered before the kit reaches the ack: no ``acked`` echo, so the ack stays."""
    client, fake = make(tmp_path, unsure_script, latch_clear=lambda: True)
    with pytest.raises(Unknown):
        await client.locale(SESSION, TITLE, clear=True)
    fake.script = lambda n, keys, kit: (f"res-{n}.txt", result_bytes(n, keys["crc"], result, reason))
    with pytest.raises((Refused, Failed, Unknown)):
        await client.locale(SESSION, TITLE, clear=True)
    assert parse_request(fake.writes[-1][1])["ack_unsure"] == "5"
    fake.script = ok_script()  # no echo: the kit answered before its ack
    await client.status(SESSION)
    assert parse_request(fake.writes[-1][1])["ack_unsure"] == "5", "re-sent: the first answer never ran it"
    fake.script = lambda n, keys, kit: (f"res-{n}.txt", result_bytes(n, keys["crc"], acked="5"))
    await client.status(SESSION)
    assert parse_request(fake.writes[-1][1])["ack_unsure"] == "5"
    await client.status(SESSION)
    assert "ack_unsure" not in parse_request(fake.writes[-1][1]), "the echo spent it"


async def test_a_no_such_seq_without_the_echo_is_the_acks_own_error_and_drops_it(tmp_path):
    client, fake = make(tmp_path, unsure_script, latch_clear=lambda: True)
    with pytest.raises(Unknown):
        await client.locale(SESSION, TITLE, clear=True)
    fake.script = lambda n, keys, kit: (f"res-{n}.txt", result_bytes(n, keys["crc"], "FAILED", "no_such_seq"))
    with pytest.raises((Refused, Failed, Unknown)):
        await client.status(SESSION)
    await _status_keys(client, fake)
    assert "ack_unsure" not in parse_request(fake.writes[-1][1])


async def test_fresh_zero_prints_no_fresh_copy_and_a_status_archive_check_is_shown(tmp_path):
    client, fake = make(tmp_path, ok_script(fresh="0", archive_check="archive_io"))
    reply = await client.status(SESSION)
    assert "fresh copy" not in str(reply.text if hasattr(reply, "text") else reply)
    assert reply.fields.get("archive_check") == "archive_io"
    # K10-FIX6: a FAILED answer is the one that reaches the fresh line, so fresh=0 is tried there (fresh=9 prints it)
    for fresh, shown in (("0", False), ("9", True)):
        client, fake = make(tmp_path / fresh, lambda n, keys, kit, f=fresh: (f"res-{n}.txt", result_bytes(n, keys["crc"], "FAILED", "fs_error", detail="why", fresh=f)))
        with pytest.raises(Failed) as err:
            await client.status(SESSION)
        assert ("fresh copy seq 9" in str(err.value)) is shown and ("fresh copy" in str(err.value)) is shown


async def _status_keys(client, fake):
    fake.script = _echoing
    await client.status(SESSION)
    return parse_request(fake.writes[-1][1])


async def test_an_open_unsure_survives_a_restart_and_status_lists_it(tmp_path):
    client, fake = make(tmp_path, unsure_script)
    with pytest.raises(Unknown):
        await client.locale(SESSION, TITLE, clear=True)
    again, fake2 = make(tmp_path, _echoing, latch_clear=lambda: True)
    assert again.open_unsure() == [5]
    reply = await again.status(SESSION)
    assert parse_request(fake2.writes[0][1])["ack_unsure"] == "5" and reply.n == 2
    assert again.open_unsure() == []


# ---- the save copies, the second wall (IP-e, S2, S7) ---------------------------------------------------------------------
def out_script(seq="4", sha=SHA, **extra):
    return ok_script(seq=seq, manifest_sha=sha, **extra)


def records(tmp_path):
    return json.loads((tmp_path / "save-copies-n1.json").read_text())["copies"]


async def test_an_out_records_title_kind_seq_and_manifest_sha_and_never_the_console_tag(tmp_path):
    client, fake = make(tmp_path, out_script(console="deadbeef"))
    reply = await client.save(SESSION, TITLE.lower(), "out")
    assert records(tmp_path) == [{"title": TITLE, "kind": "save", "seq": 4, "manifest_sha": SHA}]
    assert "deadbeef" not in json.dumps(reply.fields) and "deadbeef" not in (tmp_path / "save-copies-n1.json").read_text()
    assert reply.fields["seq"] == "4"


async def test_the_copies_file_is_written_atomically(tmp_path, monkeypatch):
    client, _ = make(tmp_path, out_script())
    await client.save(SESSION, TITLE, "out")
    before = (tmp_path / "save-copies-n1.json").read_text()
    client2, _ = make(tmp_path, out_script(seq="5", sha=SHA2))
    monkeypatch.setattr(os, "replace", lambda *a, **k: (_ for _ in ()).throw(OSError("killed before the rename")))
    with pytest.raises(OSError):
        await client2.save(SESSION, TITLE, "out")
    monkeypatch.undo()
    assert (tmp_path / "save-copies-n1.json").read_text() == before, "a kill before the rename leaves the old file whole"
    assert json.loads(before)["copies"][0]["seq"] == 4


async def test_a_seq_the_record_already_holds_is_replaced(tmp_path):
    client, _ = make(tmp_path, out_script(seq="4", sha=SHA))
    await client.save(SESSION, TITLE, "out")
    again, _ = make(tmp_path, out_script(seq="4", sha=SHA2))  # Guy moved /luma/kit aside: the seq counts again
    await again.save(SESSION, TITLE, "out")
    other, _ = make(tmp_path, out_script(seq="2", sha=SHA))
    await other.save(SESSION, OTHER, "out")
    assert sorted((r["title"], r["seq"], r["manifest_sha"]) for r in records(tmp_path)) == sorted([(TITLE, 4, SHA2), (OTHER, 2, SHA)])


async def test_ext_out_records_kind_ext_and_an_in_needs_the_same_kind(tmp_path):
    client, fake = make(tmp_path, out_script(seq="6", sha=SHA2))
    await client.save(SESSION, TITLE, "ext_out")
    assert records(tmp_path)[0]["kind"] == "ext"
    n_before = len(fake.writes)
    with pytest.raises(Refused) as caught:
        await client.save(SESSION, TITLE, "in", copy=6)  # an ext copy is not a save copy
    assert caught.value.reason is Reason.BAD_ARGUMENT and len(fake.writes) == n_before


@pytest.mark.parametrize(("op", "title", "copy"), [("in", TITLE, 3), ("ext_in", TITLE, 4), ("in", OTHER, 4), ("in", TITLE, 9)])
async def test_an_in_without_a_matching_record_is_refused_before_any_request(tmp_path, op, title, copy):
    client, fake = make(tmp_path, out_script())
    await client.save(SESSION, TITLE, "out")
    writes = len(fake.writes)
    with pytest.raises(Refused) as caught:
        await client.save(SESSION, title, op, copy=copy)
    assert caught.value.reason is Reason.BAD_ARGUMENT and len(fake.writes) == writes and len(fake.launches) == 1


async def test_an_in_carries_the_records_manifest_sha_and_copy_zero_means_the_newest(tmp_path):
    client, fake = make(tmp_path, out_script(seq="4", sha=SHA))
    await client.save(SESSION, TITLE, "out")
    newer, _ = make(tmp_path, out_script(seq="7", sha=SHA2))
    await newer.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "in", copy=4)
    await client.save(SESSION, TITLE, "in")
    first, second = (parse_request(raw) for _, raw in fake.writes[-2:])
    assert (first["op"], first["copy"], first["manifest_sha"], first["title"]) == ("save_in", "4", SHA, TITLE)
    assert (second["copy"], second["manifest_sha"]) == ("7", SHA2)


async def test_the_fresh_copy_of_an_in_is_recorded_so_it_can_be_put_back(tmp_path):
    client, _ = make(tmp_path, out_script(seq="4", sha=SHA))
    await client.save(SESSION, TITLE, "out")
    again, _ = make(tmp_path, ok_script(fresh="8", fresh_manifest_sha=SHA2))
    await again.save(SESSION, TITLE, "in", copy=4)
    assert {"title": TITLE, "kind": "save", "seq": 8, "manifest_sha": SHA2} in records(tmp_path)


async def test_a_corrupt_copies_file_is_treated_as_no_record(tmp_path):
    (tmp_path / "save-copies-n1.json").write_text("{not json")
    client, fake = make(tmp_path, out_script())
    with pytest.raises(Refused) as caught:
        await client.save(SESSION, TITLE, "in", copy=4)
    assert caught.value.reason is Reason.BAD_ARGUMENT and not fake.writes


# ---- R15's save copy (S4, N9) ---------------------------------------------------------------------------------------------
async def test_a_write_effect_passes_only_after_both_calls_made_through_the_tool(tmp_path):
    ledger = EffectLedger(tmp_path / "eff")
    client, _ = make(tmp_path, out_script(), effects=ledger)
    with pytest.raises(Refused):
        ledger.require_save_copy("n1", TITLE)
    await client.save(SESSION, TITLE, "out")
    with pytest.raises(Refused) as caught:
        ledger.require_save_copy("n1", TITLE)  # the save pass alone is not enough
    assert caught.value.reason is Reason.MEM_NO_SAVE_COPY and "ext_out" in caught.value.text
    await client.save(SESSION, TITLE, "ext_out")
    ledger.require_save_copy("n1", TITLE)


async def test_none_counts_as_a_copy_a_failure_or_unknown_counts_for_nothing(tmp_path):
    ledger = EffectLedger(tmp_path / "eff")
    client, fake = make(tmp_path, ok_script(archive="none"), effects=ledger)
    await client.save(SESSION, TITLE, "out")
    fake.script = ok_script(extdata="none")
    await client.save(SESSION, TITLE, "ext_out")
    ledger.require_save_copy("n1", TITLE)
    assert records_absent(tmp_path), "a none has no copy to put back"
    other = EffectLedger(tmp_path / "eff2")
    bad, _ = make(tmp_path, lambda n, keys, kit: (f"res-{n}.txt", result_bytes(n, keys["crc"], "FAILED", "archive_open_failed")), effects=other)
    with pytest.raises(Failed):
        await bad.save(SESSION, TITLE, "out")
    lost, _ = make(tmp_path, lambda n, keys, kit: None, effects=other)
    with pytest.raises(Unknown):
        await lost.save(SESSION, TITLE, "ext_out")
    assert not other.has_save_copy("n1", TITLE) and other._copies == {}  # noqa: SLF001


def records_absent(tmp_path) -> bool:
    path = tmp_path / "save-copies-n1.json"
    return not path.exists() or json.loads(path.read_text())["copies"] == []


async def test_a_copy_from_an_earlier_run_does_not_count(tmp_path):
    ledger = EffectLedger(tmp_path / "eff")
    client, _ = make(tmp_path, out_script(), effects=ledger)
    await client.save(SESSION, TITLE, "out")
    await client.save(SESSION, TITLE, "ext_out")
    ledger.require_save_copy("n1", TITLE)
    ledger.clear_run("n1")  # a new run starts: the record is per run, in memory
    with pytest.raises(Refused) as caught:
        ledger.require_save_copy("n1", TITLE)
    assert caught.value.reason is Reason.MEM_NO_SAVE_COPY


async def test_an_out_that_answers_neither_a_seq_nor_none_is_not_recorded(tmp_path):
    ledger = EffectLedger(tmp_path / "eff")
    client, _ = make(tmp_path, ok_script(), effects=ledger)
    with pytest.raises(Failed) as caught:
        await client.save(SESSION, TITLE, "out")
    assert caught.value.reason is Reason.KIT_REFUSED and ledger._copies == {}  # noqa: SLF001


# ---- the tools ------------------------------------------------------------------------------------------------------------
def specs(client):
    return {spec.name: spec for spec in build_kit_tools(client)}


async def test_three_console_tools_declare_every_reason_they_can_return():
    by_name = specs(None)
    assert set(by_name) == {"n3ds_kit_status", "n3ds_kit_save", "n3ds_kit_locale", "n3ds_plugin_run", "n3ds_mod_run"}
    declared = set().union(*(spec.reasons for spec in by_name.values()))
    assert {Reason.KIT_ABSENT, Reason.KIT_REFUSED, Reason.KIT_NO_RESULT, Reason.JOURNAL_UNSURE, Reason.ARCHIVE_UNSURE,
            Reason.RESTORE_PARTIAL, Reason.RESTORE_REFUSED, Reason.GAME_PATCHING_OFF, Reason.CATCH_LIVE, Reason.BAD_ARGUMENT} <= declared
    assert Reason.GAME_PATCHING_OFF in by_name["n3ds_kit_locale"].reasons
    assert Reason.GAME_PATCHING_OFF not in by_name["n3ds_kit_save"].reasons


@pytest.mark.parametrize(("name", "args"), [
    ("n3ds_kit_status", {}), ("n3ds_kit_save", {"title": TITLE, "op": "out"}), ("n3ds_kit_locale", {"title": TITLE, "clear": True}),
])
async def test_without_a_kit_install_every_tool_is_refused_kit_absent(name, args):
    with pytest.raises(Refused) as caught:
        await specs(None)[name].fn(SESSION, **args)
    assert caught.value.reason is Reason.KIT_ABSENT


async def test_a_tool_returns_ok_data_and_refuses_an_unknown_op(tmp_path):
    client, fake = make(tmp_path, out_script())
    by_name = specs(client)
    result = await by_name["n3ds_kit_save"].fn(SESSION, title=TITLE, op="out")
    assert result.cls is ResultClass.OK and result.data["seq"] == "4"
    with pytest.raises(Refused) as caught:
        await by_name["n3ds_kit_save"].fn(SESSION, title=TITLE, op="format")
    assert caught.value.reason is Reason.BAD_ARGUMENT
    status = await by_name["n3ds_kit_status"].fn(SESSION, undo_all=True)
    assert status.cls is ResultClass.OK and parse_request(fake.writes[-1][1])["op"] == "undo"


def test_parse_result_checks_framing_and_crc():
    good = result_bytes(3, "12345678", seq="4")
    parsed = parse_result(good)
    assert parsed is not None and parsed.n == 3 and parsed.result == "OK" and parsed.req_crc == "12345678" and parsed.fields["seq"] == "4"
    assert parse_result(good[:-1]) is None and parse_result(b"") is None and parse_result(good + good) is None
    assert parse_result(good.replace(b"id=3", b"id=4")) is None


# ---- K10-FIX3 NIGHT DECISION m-c(2): a status that is OK but reports an archive_unsure seq with no copy on record -------------------
async def test_a_status_ok_with_archive_unsure_and_no_copy_on_record_is_unknown(tmp_path):
    client, _ = make(tmp_path, ok_script(archive_unsure="7", unsure="none", would_undo="none"))
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.ARCHIVE_UNSURE and "7" in caught.value.text
    assert client.open_unsure() == [], "no ack is queued: the kit holds no open line for it"


async def test_a_status_ok_with_archive_unsure_latches_even_when_a_copy_of_that_seq_is_on_record(tmp_path):
    """K10-FIX4 m-c(2): the status seq is the cut-off op's, never a fresh copy's, so a record with that number proves nothing."""
    client, _ = make(tmp_path, ok_script(archive_unsure="7", unsure="none", would_undo="none"))
    client._record_copy(TITLE, "save", 7, SHA)  # noqa: SLF001
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.ARCHIVE_UNSURE and "7" in caught.value.text


async def test_a_status_ok_without_archive_unsure_is_plain(tmp_path):
    client, _ = make(tmp_path, ok_script(unsure="none", would_undo="none"))
    assert (await client.status(SESSION)).fields["unsure"] == "none"


# ---- K10-FIX4: locale and status(undo_all) record the fresh copy an archive_unsure answer names; status declares the reason ----------
def _cutoff_script(op_name: str):
    def script(n, keys, kit):
        if keys["op"] == op_name:
            return f"res-{n}.txt", result_bytes(n, keys["crc"], "FAILED", "archive_unsure", fresh="9", fresh_manifest_sha=SHA2,
                                                unsure="5", unsure_title=TITLE, unsure_kind="save")
        return f"res-{n}.txt", result_bytes(n, keys["crc"])
    return script


async def test_a_locale_answer_of_archive_unsure_records_its_fresh_copy_under_the_open_lines_owner(tmp_path):
    client, _ = make(tmp_path, _cutoff_script("locale"))
    with pytest.raises(Unknown) as caught:
        await client.locale(SESSION, OTHER, "eur", "fr")  # the request's title is not the owner
    assert caught.value.reason is Reason.ARCHIVE_UNSURE
    assert client.copies() == [{"title": TITLE, "kind": "save", "seq": 9, "manifest_sha": SHA2}]


async def test_a_status_undo_all_answer_of_archive_unsure_records_its_fresh_copy(tmp_path):
    client, _ = make(tmp_path, _cutoff_script("undo"))
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION, undo_all=True)
    assert caught.value.reason is Reason.ARCHIVE_UNSURE
    assert client.copies() == [{"title": TITLE, "kind": "save", "seq": 9, "manifest_sha": SHA2}]


async def test_an_answer_of_another_reason_on_locale_records_nothing(tmp_path):
    def script(n, keys, kit):
        return f"res-{n}.txt", result_bytes(n, keys["crc"], "FAILED", "fs_error", fresh="9", fresh_manifest_sha=SHA2)

    client, _ = make(tmp_path, script)
    with pytest.raises(Failed):
        await client.locale(SESSION, TITLE, "eur", "fr")
    assert client.copies() == []


def test_n3ds_kit_status_declares_archive_unsure_and_its_docstring_says_when_it_comes():
    spec = specs(None)["n3ds_kit_status"]
    assert Reason.ARCHIVE_UNSURE in spec.reasons
    assert "archive_unsure" in spec.description
    assert Reason.ARCHIVE_UNSURE in specs(None)["n3ds_kit_locale"].reasons


def test_the_archive_unsure_fix_line_names_no_copy_the_answer_does_not_name():
    from threeds_mcp.server.fixlines import FIX_LINES as FIXLINES  # noqa: PLC0415

    text = FIXLINES[Reason.ARCHIVE_UNSURE][0]
    assert "if the reply names a fresh copy" in text and "else check it" in text and "named above" not in text


async def test_n2_the_menu_name_of_the_kit_still_matches_the_name_osdata_lists(tmp_path):
    """K16-FIXN2: a manifest that says "3DS-MCP kit" (the menu name) must see the listed `3DS-MCP` as the same process, so
    the wait runs to its bound (the app is still there) instead of ending at once and reading the result early."""
    fake = FakeKit(script=ok_script(), stuck=True, listed_as="3DS-MCP")
    kit = Manifest("kit", "0004000000F3DE77", "3DS-MCP kit", save_size=0)
    client = KitClient("n1", tmp_path, fake, fake.processes, fake, kit, effects=EffectLedger(tmp_path / "eff"),
                       run_id="r1", poll_s=0.0, max_polls=4)
    with pytest.raises(Unknown) as caught:
        await client.status(SESSION)
    assert caught.value.reason is Reason.KIT_NO_RESULT and "60 s" in caught.value.text


def open_module_update(directory, kind):
    """A module update left open in ``directory`` (``open``), or an update record that cannot be read (``unreadable``)."""
    store = LedgerStore(directory)
    if kind == "open":
        row = BuildRow(267, "cd" * 32, "ef" * 32, "auto-pack", 1.0)
        store.open_update(new=row, old=row, old_sha4="abababab", now=10.0, step="apply", sitting=False, boot_count=5, result_file=None)
    else:
        directory.mkdir(parents=True, exist_ok=True)
        (directory / LEDGER_FILE).write_text("{ not json", encoding="utf-8")
    return directory / LEDGER_FILE


@pytest.mark.parametrize("kind", ["open", "unreadable"])
async def test_no_ack_unsure_while_a_module_update_is_open(tmp_path, kind):
    client, fake = make(tmp_path, unsure_script, latch_clear=None)  # the client's own look at the latch
    with pytest.raises(Unknown):
        await client.locale(SESSION, TITLE, clear=True)
    record = open_module_update(tmp_path, kind)
    before = record.read_bytes()
    fake.script = _echoing
    await client.status(SESSION)
    assert "ack_unsure" not in parse_request(fake.writes[-1][1]) and record.read_bytes() == before
    record.unlink()
    await client.status(SESSION)
    assert parse_request(fake.writes[-1][1])["ack_unsure"] == "5"
