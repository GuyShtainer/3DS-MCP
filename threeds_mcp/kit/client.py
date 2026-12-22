"""The kit app's Mac client (KIT-PLAN 2.K10, "Mac side"; K10-0 review B1, B2, S1, S2, S8, N9).

One call is: write ``req-<n>.txt`` into the inbox, start the kit app (an owned title, ``LaunchArming.launch`` with ``catch=False``, the
one DISARM it owes paid at the end), wait for its process to leave ``osdata``, read ``res-<n>.txt``, and map the answer.

* **Requests** use the grammar ``kitapp/core/kitreq.c`` parses: ``KIT1``, ``key=value`` lines, ``crc=<8 hex>`` last (CRC-32 of every byte
  before it). The numbers are one above the larger of our last request and the kit's own ``last_req`` (S1), kept per console in
  ``<state>/kit-state-<console id>.json`` and never reused, whatever became of the request.
* **A result is ours** only when its crc line is right and its ``id`` and ``req_crc`` match the request; anything else is UNKNOWN
  ``kit_no_result`` (latched). A ``res-<n>-replayed.txt`` ``req_replayed`` answer means nothing ran: the client renumbers once and sends again.
* **Save copies** (IP-e, S2): ``<state>/save-copies-<console id>.json`` holds, for each copy the kit made, its title, kind (``save`` or
  ``ext``), seq and manifest SHA-256, written atomically. ``in`` and ``ext_in`` are REFUSED ``bad_argument``, before any request, unless
  a record of the same title and kind names the seq; the request carries that record's ``manifest_sha=``. An OK ``out`` or ``ext_out``
  is reported to ``EffectLedger.record_save_copy`` (R15, N9): a seq is ``copy``, ``archive=none`` or ``extdata=none`` is ``none``.
* **``ack_unsure=<seq>``** (S8) goes on a request only after a human cleared the latch: an UNKNOWN ``journal_unsure`` records its seq,
  and the next call after the latch is clear (``latch_clear()``) carries the key once.
* **Plugins and mods (K11).** ``plugin_next`` puts the 3GX at ``/3ds-mcp/kit/plugins/<sha256>.3gx`` and sends the op; ``mod_write`` stages each
  file under ``/3ds-mcp/kit/mods/<run>-<hash8>/`` and sends the op with that folder. Both first send ``status`` and refuse on a kit
  answer of ``loader=0`` or ``game_patching=0`` (REFUSED ``plugin_loader_off`` or ``game_patching_off``) before any put. An OK ``undo all``
  ends the ledger's K11 effects. The kit's start undoes only the writes of an *other* run (``kitj_start``), so a second mod of one run adds to the first.
* The client writes only ``/3ds-mcp/kit/req-<n>.txt`` (and, K11, the two staging folders above) and reads only ``res-<n>.txt``, ``res-<n>-replayed.txt`` and ``journal.txt``;
  never a copy's ``console`` file (N8). The tag is dropped from any answer it appears in.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import zlib
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol

import anyio

from threeds_mcp.manifests.boot import process_key
from threeds_mcp.server.latchfiles import check_console_id
from threeds_mcp.server.results import Failed, Reason, Refused, Unknown

if TYPE_CHECKING:
    from threeds_mcp.run.effects import EffectLedger
    from threeds_mcp.server.facade import Manifest, ProcessInfo

INBOX = "/3ds-mcp/kit"
STATE = "/luma/kit"
WAIT_S = 60.0  # how long the kit app may run before the call is UNKNOWN (plan: "bound 60 s")
POLL_S = 0.5
MAX_REQUEST_BYTES = 4096
JOURNAL_TAIL_LINES = 8
# Words K10-1d's save copies added (KIT-PLAN 0.R3b: no new Mac reason). Each is FAILED ``kit_refused`` with the word and this hint in the text.
SAVE_WORD_HINTS = {
    "copy_bad": "The card gave back other bytes than were written, so the copy is not trusted; check the SD card and take the copy again.",
    "save_unsupported": "This save has too many entries, folders too deep, a path too long or a name that is not plain ASCII for the kit to copy.",
    "path_refused": "The kit's own path rule refused a path it meant to write; this is a kit fault, report it with the build id.",
    "fs_error": "The SD card refused a call; check the card, its free space and that it is not locked, then try again.",
    "journal_error": "The kit could not write its journal, so it did nothing; check the SD card, then read n3ds_kit_status.",
}

KINDS = {"out": ("save_out", "save"), "in": ("save_in", "save"), "wipe": ("save_wipe", "save"),
         "ext_out": ("ext_out", "ext"), "ext_in": ("ext_in", "ext")}
SAVE_OPS = tuple(KINDS)
_TITLE = re.compile(r"[0-9A-Fa-f]{16}")
_WORD = re.compile(r"[0-9a-z_]{1,16}")
HB_FOLDER = "/3ds-mcp/kit/hb"
HB_PATH_MAX, HB_ARGV_MAX = 255, 200  # kitapp/core/kitreq.h KITREQ_PATH_MAX, KITREQ_ARGV_MAX
_HB_PATH = re.compile(r"/3ds-mcp/kit/hb/[A-Za-z0-9._-]+\.3dsx")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX8 = re.compile(r"[0-9a-f]{8}")
_RUN = re.compile(r"[0-9a-z]{1,16}")
_EXTDATA = re.compile(r"[0-9A-Fa-f]{16}|none")
_SECRET_KEYS = frozenset({"console"})  # the console tag file's content never leaves the kit's answer (N8)
STATE_PREFIX, COPIES_PREFIX = "kit-state-", "save-copies-"
_REL = re.compile(r"[A-Za-z0-9._-]+(/[A-Za-z0-9._-]+)*")

def bad_segment(path: str) -> str | None:
    """Why a name the regex admits is still refused: a ``.`` or ``..`` segment, a segment ending in ``.`` (``...`` too), which the
    console's wall refuses as an alias only after the folders were made (L3)."""
    for seg in path.split("/"):
        if seg in (".", "..") or seg.endswith("."):
            return f"the segment {seg!r} is a dot name or ends in a dot"
    return None


class KitFiles(Protocol):
    """The files seam: the real one goes through the link; the tests' one is a fake."""

    async def put_request(self, n: int, data: bytes) -> None:
        """Write ``/3ds-mcp/kit/req-<n>.txt``."""
        ...

    async def put_file(self, session: Any, path: str, data: bytes) -> None:
        """Write one file under ``/3ds-mcp/kit/plugins/`` or ``/3ds-mcp/kit/mods/`` (K11): the staging the kit app reads from. Nothing else."""
        ...

    async def read_result(self, name: str) -> bytes | None:
        """Read ``/luma/kit/<name>`` (``res-<n>.txt`` or ``res-<n>-replayed.txt``); None when it is absent."""
        ...

    async def read_journal_tail(self) -> bytes | None:
        """The end of ``/luma/kit/journal.txt``, or None."""
        ...


class Arming(Protocol):
    """``LaunchArming``'s two calls the client uses (R1.11): no other arm or disarm call exists in the client."""

    async def launch(self, session: Any, manifest: Manifest, *, catch: bool = False) -> Any: ...

    async def owe_disarm(self, session: Any, name: str) -> str | None: ...


@dataclass(frozen=True)
class KitResult:
    """A parsed ``res-<n>.txt``."""

    n: int
    result: str
    reason: str
    req_crc: str
    last_req: int | None
    fields: dict[str, str]


@dataclass(frozen=True)
class KitReply:
    """An OK answer: the request number, the op's outputs (the console tag removed) and the journal seq."""

    n: int
    fields: dict[str, str]
    journal: int | None = None

    @property
    def text(self) -> str:
        return ", ".join(f"{k}={v}" for k, v in sorted(self.fields.items()))


def crc_hex(body: bytes) -> str:
    return f"{zlib.crc32(body) & 0xFFFFFFFF:08x}"


def encode_request(n: int, op: str, run: str, keys: Mapping[str, str], ack_unsure: int | None = None) -> bytes:
    """The bytes of ``req-<n>.txt`` (ASCII, LF, ``crc=`` last)."""
    lines = ["KIT1", f"op={op}", f"id={n}", f"run={run}"]
    lines += [f"{k}={v}" for k, v in keys.items()]
    if ack_unsure is not None:
        lines.append(f"ack_unsure={ack_unsure}")
    body = ("\n".join(lines) + "\n").encode("ascii")
    data = body + f"crc={crc_hex(body)}\n".encode("ascii")
    if len(data) > MAX_REQUEST_BYTES:
        raise Refused(Reason.BAD_ARGUMENT, "the request would be over 4 KiB")
    return data


def parse_result(raw: bytes | None) -> KitResult | None:
    """The result file, or None when it is not whole: bytes, ``KIT1``, ``key=value`` lines, ``crc=`` last and right."""
    if not raw or len(raw) > 16384 or not raw.endswith(b"\n"):
        return None
    cut = raw.rfind(b"crc=")
    if cut < 1 or raw[cut - 1 : cut] != b"\n" or raw.count(b"\ncrc=") != 1 or raw[cut:].count(b"\n") != 1:
        return None
    if raw[cut + 4 : -1].decode("ascii", "replace") != crc_hex(raw[:cut]):
        return None
    try:
        lines = raw[:cut].decode("ascii").split("\n")[:-1]
    except UnicodeDecodeError:
        return None
    if not lines or lines[0] != "KIT1":
        return None
    fields: dict[str, str] = {}
    for line in lines[1:]:
        key, sep, value = line.partition("=")
        if not sep or not key or key in fields:
            return None
        fields[key] = value
    try:
        n = int(fields.pop("id"))
        result = fields.pop("result")
        req_crc = fields.pop("req_crc").lower()
        last = fields.pop("last_req", None)
        last_req = int(last) if last is not None else None
    except (KeyError, ValueError):
        return None
    if result not in ("OK", "REFUSED", "FAILED"):
        return None
    return KitResult(n, result, fields.pop("reason", ""), req_crc, last_req, fields)


def _atomic_json(path: Path, data: Any) -> None:
    """tmp, fsync, ``os.replace``: a kill before the rename leaves the old file whole."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    with open(tmp, "w", encoding="utf-8") as handle:
        handle.write(json.dumps(data, sort_keys=True))
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def _load(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _to_int(value: str | None) -> int | None:
    return int(value) if value is not None and value.isdigit() and 0 < int(value) < 2**32 else None


class KitClient:
    """See the module docstring. ``files``, ``processes`` and ``arming`` are seams; one call at a time."""

    def __init__(
        self, console_id: str, directory: Path, files: KitFiles, processes: Callable[[], Awaitable[list[ProcessInfo]]],
        arming: Arming, manifest: Manifest, *, effects: EffectLedger | None = None, run_id: str = "run",
        latch_clear: Callable[[], bool] | None = None, catch_live: Callable[[], bool] = lambda: False,
        poll_s: float = POLL_S, max_polls: int | None = None,
    ) -> None:
        self.console_id = check_console_id(console_id)
        self._dir = directory
        self._files, self._processes, self._arming, self._manifest = files, processes, arming, manifest
        self._effects = effects
        self._run = run_id.lower() if _RUN.fullmatch(run_id.lower()) else "run"
        self._latch_clear = latch_clear if latch_clear is not None else self._latch_is_clear
        self._catch_live = catch_live
        self._poll_s = poll_s
        self._max_polls = max_polls if max_polls is not None else max(1, round(WAIT_S / poll_s)) if poll_s > 0 else 120
        self._lock = anyio.Lock()

    # ---- the state files ------------------------------------------------------------------------------------------------
    @property
    def state_path(self) -> Path:
        return self._dir / f"{STATE_PREFIX}{self.console_id}.json"

    @property
    def copies_path(self) -> Path:
        return self._dir / f"{COPIES_PREFIX}{self.console_id}.json"

    def _latch_is_clear(self) -> bool:
        from threeds_mcp.server.gate import module_update_latch  # noqa: PLC0415
        from threeds_mcp.server.latchfiles import read_latch  # noqa: PLC0415

        return read_latch(self._dir) is None and module_update_latch(self._dir) is None  # an open module update locks too

    def _state(self) -> dict[str, Any]:
        data = _load(self.state_path)
        last = data.get("last_req")
        unsure = data.get("unsure")
        return {
            "last_req": last if isinstance(last, int) and not isinstance(last, bool) and last >= 0 else 0,
            "unsure": sorted({s for s in unsure if isinstance(s, int) and not isinstance(s, bool) and s > 0}) if isinstance(unsure, list) else [],
        }

    def _put_state(self, state: dict[str, Any]) -> None:
        _atomic_json(self.state_path, state)

    def open_unsure(self) -> list[int]:
        """The seqs the kit called unsure and nobody has closed (S8)."""
        return list(self._state()["unsure"])

    def copies(self) -> list[dict[str, Any]]:
        """The copy records; an unreadable or malformed file counts as no record."""
        rows = _load(self.copies_path).get("copies")
        good = []
        for row in rows if isinstance(rows, list) else []:
            if (isinstance(row, dict) and isinstance(row.get("title"), str) and row.get("kind") in ("save", "ext")
                    and isinstance(row.get("seq"), int) and isinstance(row.get("manifest_sha"), str) and _HEX64.fullmatch(row["manifest_sha"])):
                good.append({k: row[k] for k in ("title", "kind", "seq", "manifest_sha")})
        return good

    def _record_copy(self, title: str, kind: str, seq: int, sha: str) -> None:
        rows = [r for r in self.copies() if not (r["title"] == title and r["kind"] == kind and r["seq"] == seq)]
        rows.append({"title": title, "kind": kind, "seq": seq, "manifest_sha": sha})
        _atomic_json(self.copies_path, {"copies": rows})

    # ---- the one call ---------------------------------------------------------------------------------------------------
    async def _call(self, session: Any, op: str, keys: Mapping[str, str],
                    on_answer: Callable[[KitResult], None] | None = None) -> tuple[KitResult, int]:
        """Send one request, return the kit's matching answer and its number. Raises the mapped Refused, Failed or Unknown."""
        if self._catch_live():
            raise Refused(Reason.CATCH_LIVE, "the kit app is started like any app and cannot run under a live catch")
        async with self._lock:
            replayed = False
            while True:
                state = self._state()
                n = state["last_req"] + 1
                ack = None
                if state["unsure"] and self._latch_clear():
                    ack = state["unsure"][0]
                request = encode_request(n, op, self._run, keys, ack)
                crc = request.rsplit(b"crc=", 1)[1].strip().decode("ascii")
                state["last_req"] = n  # a number is spent before the request exists, so none is ever used twice
                self._put_state(state)
                try:
                    await self._files.put_request(n, request)
                except OSError as exc:
                    raise Failed(Reason.KIT_REFUSED, f"the request could not be written: {exc}") from exc
                answer = await self._run_kit(session, n, crc)
                if answer.result == "REFUSED" and answer.reason == "req_replayed" and not replayed:
                    replayed = True  # nothing ran: take the kit's own count and send once more
                    state = self._state()
                    state["last_req"] = max(state["last_req"], answer.last_req or 0)
                    self._put_state(state)
                    continue
                if answer.result == "OK" and op == "undo" and keys.get("seq") == "all" and self._effects is not None:
                    self._effects.finish_kit_effects(self.console_id)  # ``undo all`` is the end of the run's K11 effects (R15)
                if on_answer is not None:
                    on_answer(answer)  # M3: before _map raises, so a fresh copy a refused or partial restore names is recorded
                self._after(answer, n, ack)
                return answer, n

    async def _run_kit(self, session: Any, n: int, crc: str) -> KitResult:
        """Start the kit, wait for it to leave, read ``res-<n>``. UNKNOWN ``kit_no_result`` when nothing of ours is there."""
        try:
            await self._arming.launch(session, self._manifest, catch=False)
            left = await self._wait_exit()
            answer = None
            for name in (f"res-{n}.txt", f"res-{n}-replayed.txt"):
                parsed = parse_result(await self._files.read_result(name))
                if parsed is not None and parsed.n == n and parsed.req_crc == crc:
                    answer = parsed
                    break
        finally:
            with anyio.CancelScope(shield=True):
                await self._arming.owe_disarm(session, self._manifest.name)
        if answer is None or not left:
            tail = await self._tail()
            why = "the kit app was still running after 60 s" if not left else "no result of ours (id and req_crc) was found"
            raise Unknown(Reason.KIT_NO_RESULT, f"{why}; the kit app may have changed something. {tail}".strip())
        return answer

    async def _wait_exit(self) -> bool:
        for _ in range(self._max_polls):
            if not any(process_key(p.name) == process_key(self._manifest.process_name) for p in await self._processes()):
                return True
            await anyio.sleep(self._poll_s)
        return False

    async def _tail(self) -> str:
        try:
            raw = await self._files.read_journal_tail()
        except OSError:
            return "the journal could not be read."
        if not raw:
            return "the journal is empty or absent."
        lines = raw.decode("ascii", "replace").splitlines()[-JOURNAL_TAIL_LINES:]
        return "journal tail: " + " | ".join(lines[-JOURNAL_TAIL_LINES:])

    def _after(self, answer: KitResult, n: int, ack: int | None) -> None:
        """Keep the kit's own count and close the ack we sent (S8), then map a refusal or failure."""
        state = self._state()
        state["last_req"] = max(state["last_req"], n, answer.last_req or 0)
        seq = _to_int(answer.fields.get("journal"))
        unsure_again = answer.result == "FAILED" and answer.reason in ("journal_unsure", "journal_damaged")
        if ack is not None and self._ack_ran(answer, ack) and not (unsure_again and seq == ack):
            state["unsure"] = [s for s in state["unsure"] if s != ack]
        if unsure_again and seq is not None and seq not in state["unsure"]:
            state["unsure"] = sorted([*state["unsure"], seq])
        self._put_state(state)
        self._map(answer)
        self._check_status_archive_unsure(answer)

    @staticmethod
    def _ack_ran(answer: KitResult, ack: int) -> bool:
        """True when the kit ran the ack we sent: it echoes ``acked=<seq>`` once ``ack_unsure`` succeeded, or it answered ``no_such_seq`` for
        a line that is not open (the ack's own error; every later ``no_such_seq`` carries the echo). A rule refusal, a bad request, a damaged
        journal or a failed request line is answered BEFORE the kit reaches the ack: those keep it queued, so the next call sends it again."""
        if _to_int(answer.fields.get("acked")) == ack:
            return True
        return answer.result == "FAILED" and answer.reason == "no_such_seq" and "acked" not in answer.fields

    def _check_status_archive_unsure(self, answer: KitResult) -> None:
        """NIGHT DECISION m-c(2): an OK answer that says ``archive_unsure=<seq>`` is UNKNOWN ``archive_unsure`` (it latches like
        journal_unsure) until a human rules. The seq a status reports is the cut-off op's, never a fresh copy's, so no record of a copy
        can show the line is settled: the latch is unconditional. The kit closes that line at its first look, so the next status no
        longer shows it: only this latch remembers it. No ack is queued: the kit holds no open line. Flip: remove this method."""
        seq = _to_int(answer.fields.get("archive_unsure"))
        if answer.result != "OK" or seq is None:
            return
        raise Unknown(Reason.ARCHIVE_UNSURE, f"a cut-off archive op (seq {seq}) is unsettled: the save or extdata may be half restored; "
                                             "look at the title's save, then clear the latch.")

    @staticmethod
    def _map(answer: KitResult) -> None:
        if answer.result == "OK":
            return
        detail = answer.fields.get("detail", "")
        fresh = _to_int(answer.fields.get("fresh"))  # the kit sends fresh=0 when the line had no fresh copy: that names nothing
        said = f"{answer.reason}: {detail}".rstrip(": ") + (f" (fresh copy seq {fresh})" if fresh else "")
        if answer.reason in SAVE_WORD_HINTS:
            # K10-1d's five words: an in-flight copy that stopped, never a rule the caller can retry past: FAILED whatever the kit's kind
            raise Failed(Reason.KIT_REFUSED, f"{said} {SAVE_WORD_HINTS[answer.reason]}")
        if answer.result == "REFUSED":
            if answer.reason == "game_patching_off":
                raise Refused(Reason.GAME_PATCHING_OFF, said)
            if answer.reason == "loader_off":
                raise Refused(Reason.PLUGIN_LOADER_OFF, said)
            raise Refused(Reason.KIT_REFUSED, said)
        for word, reason in (("journal_unsure", Reason.JOURNAL_UNSURE), ("journal_damaged", Reason.JOURNAL_UNSURE),
                             ("archive_unsure", Reason.ARCHIVE_UNSURE), ("restore_partial", Reason.RESTORE_PARTIAL)):
            if answer.reason == word:
                raise Unknown(reason, said)
        if answer.reason == "restore_refused":
            raise Failed(Reason.RESTORE_REFUSED, said)
        raise Failed(Reason.KIT_REFUSED, said)

    @staticmethod
    def _reply(answer: KitResult, n: int) -> KitReply:
        fields = {k: v for k, v in answer.fields.items() if k not in _SECRET_KEYS}
        return KitReply(n, fields, _to_int(answer.fields.get("journal")))

    # ---- the ops ----------------------------------------------------------------------------------------------------------
    async def status(self, session: Any, *, undo_all: bool = False) -> KitReply:
        """``status`` (touches nothing), or with ``undo_all`` the op ``undo`` with ``seq=all``."""
        answer, n = await self._call(session, "undo" if undo_all else "status", {"seq": "all"} if undo_all else {}, on_answer=self._note_fresh_open_line)
        return self._reply(answer, n)

    async def locale(self, session: Any, title: str, region: str = "", language: str = "", clear: bool = False) -> KitReply:
        title = self._title(title)
        region, language = region.lower(), language.lower()
        if clear == bool(region or language) or bool(region) != bool(language) or not (clear or (_WORD.fullmatch(region) and _WORD.fullmatch(language))):
            raise Refused(Reason.BAD_ARGUMENT, "locale takes region and language (1 to 16 of a-z, 0-9, _), or clear=true alone")
        keys = {"title": title, **({"clear": "1"} if clear else {"region": region, "language": language})}
        answer, n = await self._call(session, "locale", keys, on_answer=self._note_fresh_open_line)
        return self._reply(answer, n)

    async def hbldr_target(self, session: Any, path: str, argv: str = "") -> KitReply:
        """``hbldr_target`` (K4b): set the homebrew loader's target to ``path`` (a ``.3dsx`` under ``/3ds-mcp/kit/hb/``) with ``argv``.
        The kit refuses a path outside that folder too; this check only spares the launch of the kit app for a path it would refuse."""
        if (not _HB_PATH.fullmatch(path) or ".." in path.split("/") or len(path) > HB_PATH_MAX or len(argv) > HB_ARGV_MAX
                or not argv.isascii() or not argv.isprintable()):
            raise Refused(Reason.BAD_ARGUMENT, f"hbldr_target takes a .3dsx path below {HB_FOLDER}/ (no spaces, at most {HB_PATH_MAX} characters) "
                                               f"and printable ASCII argv of at most {HB_ARGV_MAX} characters")
        answer, n = await self._call(session, "hbldr_target", {"path": path, "argv": argv})
        return self._reply(answer, n)

    async def plugin_next(self, session: Any, title: str, data: bytes) -> KitReply:
        """Arm one 3GX for the title's next load: REFUSED ``plugin_loader_off`` (a status call first, before any put), put the file
        at ``plugins/<sha256>.3gx``, send ``plugin_next``. The caller launches the title."""
        title = self._title(title)
        loader = (await self.status(session)).fields.get("loader")
        if loader != "on":  # kitops.c:545: on, off or unknown; anything but on refuses (fail closed) before any put
            raise Refused(Reason.PLUGIN_LOADER_OFF, f"the kit app reports Luma's plugin loader {loader or 'unreported'}")
        path = f"{INBOX}/plugins/{hashlib.sha256(data).hexdigest()}.3gx"
        await self._put(session, path, data)
        answer, n = await self._call(session, "plugin_next", {"title": title, "path": path})
        return self._reply(answer, n)

    async def mod_write(self, session: Any, title: str, files: Mapping[str, bytes]) -> KitReply:
        """Stage ``files`` (path under the title's ``romfs/``, or ``code.ips``) and send ``mod_write``: REFUSED ``game_patching_off``
        before any put when the kit reports it off. The kit undoes the write by ``undo all`` or at its next start."""
        title = self._title(title)
        bad = [rel for rel in files if not _REL.fullmatch(rel) or bad_segment(rel) is not None]
        if not files or bad:
            raise Refused(Reason.BAD_ARGUMENT, f"files names paths of letters, digits, . _ - and / under romfs/ (or code.ips), with no dot-only or dot-ending "
                                               f"name; bad: {bad[:3] or 'none given'}")
        if len({rel.casefold() for rel in files}) != len(files):  # the card ignores case: the second file would replace the first (L3)
            raise Refused(Reason.BAD_ARGUMENT, "two of the files differ only in letter case; the card would keep one")
        patching = (await self.status(session)).fields.get("game_patching")
        if patching != "on":  # kitops.c:546: on or off; anything but on refuses before any put
            raise Refused(Reason.GAME_PATCHING_OFF, f"the kit app reports Luma's game patching {patching or 'unreported'}")
        digest = hashlib.sha256()
        for rel in sorted(files):
            digest.update(rel.encode("ascii") + b"\0" + hashlib.sha256(files[rel]).digest())
        folder = f"{INBOX}/mods/{self._run}-{digest.hexdigest()[:8]}"
        for rel in sorted(files):
            await self._put(session, f"{folder}/{rel if rel == 'code.ips' else 'romfs/' + rel}", files[rel])  # kitops.c:428-431: romfs/ or code.ips at the top
        answer, n = await self._call(session, "mod_write", {"title": title, "from": folder})
        return self._reply(answer, n)

    async def _put(self, session: Any, path: str, data: bytes) -> None:
        try:
            await self._files.put_file(session, path, data)
        except OSError as exc:
            raise Failed(Reason.KIT_REFUSED, f"{path.rsplit('/', 1)[-1]} could not be written: {exc}") from exc

    async def save(self, session: Any, title: str, op: str, copy: int = 0, extdata: str | None = None) -> KitReply:
        """``out``, ``in``, ``wipe``, ``ext_out`` or ``ext_in`` (the ``n3ds_kit_save`` ops)."""
        if op not in KINDS:
            raise Refused(Reason.BAD_ARGUMENT, f"op must be one of {', '.join(SAVE_OPS)}")
        title = self._title(title)
        kit_op, kind = KINDS[op]
        keys: dict[str, str] = {"title": title}
        if extdata is not None:
            if kind != "ext" or not _EXTDATA.fullmatch(extdata):
                raise Refused(Reason.BAD_ARGUMENT, "extdata is 16 hex digits or none, for ext_out and ext_in only")
            keys["extdata"] = extdata.upper() if extdata != "none" else extdata
        if op in ("in", "ext_in"):
            record = self._pick_copy(title, kind, copy)  # S2: nothing is sent without a record of the same title and kind
            keys.update({"copy": str(record["seq"]), "manifest_sha": record["manifest_sha"]})
        elif copy:
            raise Refused(Reason.BAD_ARGUMENT, f"copy is for in and ext_in only; {op} takes the copy itself")
        answer, n = await self._call(session, kit_op, keys, on_answer=lambda a: self._note_fresh(title, kind, a))
        self._note_copies(title, kind, op, answer)
        return self._reply(answer, n)

    def _pick_copy(self, title: str, kind: str, copy: int) -> dict[str, Any]:
        rows = [r for r in self.copies() if r["title"] == title and r["kind"] == kind]
        row = max(rows, key=lambda r: r["seq"], default=None) if copy == 0 else next((r for r in rows if r["seq"] == copy), None)
        if row is None:
            which = "a copy" if copy == 0 else f"copy {copy}"
            raise Refused(Reason.BAD_ARGUMENT, f"no record of {which} of this title's {kind} made by n3ds_kit_save; make one first (op=\"{'out' if kind == 'save' else 'ext_out'}\")")
        return row

    def _note_fresh_open_line(self, answer: KitResult) -> None:
        """``on_answer`` of the ops that carry no title of their own for a copy (status, undo, locale): an ``archive_unsure`` answer names
        the open line's owner itself, so its fresh copy is recorded; any other answer records nothing (the request's title is not the owner)."""
        if answer.reason == "archive_unsure":
            self._note_fresh("", "", answer)

    def _note_fresh(self, title: str, kind: str, answer: KitResult) -> None:
        """Record the copy the kit took first (a ``fresh`` answer), whatever the result: the fix line names it for put-back."""
        fresh, fresh_sha = _to_int(answer.fields.get("fresh")), answer.fields.get("fresh_manifest_sha", "").lower()
        owner = self._fresh_owner(title, kind, answer)
        if fresh is not None and _HEX64.fullmatch(fresh_sha) and owner is not None:
            self._record_copy(owner[0], owner[1], fresh, fresh_sha)

    @staticmethod
    def _fresh_owner(title: str, kind: str, answer: KitResult) -> tuple[str, str] | None:
        """Whose copy a ``fresh`` answer names. An ``archive_unsure`` answer is about the open line's title and kind (m-c (1)), not the
        request's: the kit sends them; with none, or a bad one, nothing is recorded (a copy under the wrong title would be put back wrongly)."""
        if answer.reason != "archive_unsure":
            return title, kind
        owner_title, owner_kind = answer.fields.get("unsure_title", ""), answer.fields.get("unsure_kind", "")
        if _TITLE.fullmatch(owner_title) and owner_kind in ("save", "ext"):
            return owner_title.upper(), owner_kind
        return None

    def _note_copies(self, title: str, kind: str, op: str, answer: KitResult) -> None:
        """Keep the record of each copy the answer names and tell R15 (N9). Only ``out`` and ``ext_out`` count for R15."""
        fields = answer.fields
        fresh, fresh_sha = _to_int(fields.get("fresh")), fields.get("fresh_manifest_sha", "").lower()
        owner = self._fresh_owner(title, kind, answer)
        if fresh is not None and _HEX64.fullmatch(fresh_sha) and owner is not None:
            self._record_copy(owner[0], owner[1], fresh, fresh_sha)  # the copy taken first by in or wipe: it can be put back
        if op not in ("out", "ext_out"):
            return
        seq, sha = _to_int(fields.get("seq")), fields.get("manifest_sha", "").lower()
        none = fields.get("archive" if kind == "save" else "extdata") == "none"
        if seq is not None and _HEX64.fullmatch(sha) and not none:
            self._record_copy(title, kind, seq, sha)
            outcome = "copy"
        elif none:
            outcome = "none"
        else:
            raise Failed(Reason.KIT_REFUSED, "the kit answered OK with neither a copy seq and manifest_sha nor none: no copy is recorded")
        if self._effects is not None:
            self._effects.record_save_copy(self.console_id, title, kind, outcome)

    @staticmethod
    def _title(title: str) -> str:
        if not _TITLE.fullmatch(title):
            raise Refused(Reason.BAD_ARGUMENT, "title is 16 hex digits")
        return title.upper()


__all__ = ["Arming", "KitClient", "KitFiles", "KitReply", "KitResult", "encode_request", "parse_result"]
