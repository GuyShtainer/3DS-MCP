"""The one door from a chat to the module update run: ``server/moduleupdate.py`` imports it and nothing else does (a lint in
tests/link/test_module_update_tool.py). It runs what ``update --apply`` runs, without a Terminal, behind more checks:

- the build is on the approved list and is found in ``rosalina-mcp/out/sets/`` by that list; a chat never gives a path;
- the battery is readable and the console charges or has at least 50 %;
- one console per ``NIGHT_S``, and a second console only with a build that was proven on the first (``_night_problem``);
- a pending latch of class ``module_update`` is written before anything is staged. Nothing here ever removes it: the keeper's
  check or a person does, so a run that died always leaves the console latched;
- after a good end the console is restarted once more, and only then is the build written down as proven there.

``run_flow`` is always called with ``sitting=False`` and ``no_commit=False``; there is no parameter for either.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from threeds_mcp import config
from threeds_mcp.files.treejob import MIN_BATTERY_PCT, battery_problems
from threeds_mcp.link import client as link
from threeds_mcp.link.client import CAP_TRIAL_UPDATE, LinkError, ResultKind
from threeds_mcp.link.frames import Status, TrialState
from threeds_mcp.link.fsops import FsOps
from threeds_mcp.rosalina import approved, autoupdate, guards, install
from threeds_mcp.rosalina.ledger import Ledger, LedgerError, LedgerStore
from threeds_mcp.rosalina.updatecmds import default_link_factory
from threeds_mcp.server import latchfiles
from threeds_mcp.unattended import freeze

LOG = logging.getLogger(__name__)

NIGHT_S = 12 * 3600.0  # one console per this long; a longer number or a different rule is changed here
PROOF_AGE_S = 12 * 3600.0  # how old a proof must be before a second console takes the build
MARKER_FLAG = 4  # STATUS trial_flags bit 2: the start marker is on the card; a start that finds it stays paused until a hand presses A
MARKER_WAIT_S = 150.0  # the longest wait before the second restart for the marker to go and the uptime to reach MIN_UPTIME_S
MARKER_POLL_S = 3.0
NIGHT_FILE = "module-night.json"  # beside each console's ledger: {"starts": [...], "proofs": [...]}
LOCK_FILE = "module-update.lock"  # in the state folder: one check-and-record at a time for every console
LATCH_CLASS = "module_update"
_DIGITS = re.compile(r"[0-9a-f]{8}")


class Refused(Exception):
    """Why no update starts. ``text`` is a sentence for the chat."""

    def __init__(self, code: str, text: str) -> None:
        super().__init__(text)
        self.code, self.text = code, text


@dataclass(frozen=True)
class Prepared:
    console_id: str
    build: install.Build
    entry: approved.Approved
    target: link.LinkTarget
    link_factory: Callable[[link.LinkTarget], link.Link]
    now: Callable[[], float]


@dataclass(frozen=True)
class Result:
    state: str  # "done", "failed", "unknown" or "cancelled"
    code: str
    text: str


# ------------------------------------------------------------------------------------------------------- which build
def find_approved(number: int, digits: str) -> approved.Approved:
    """The one approved build of this number whose SHA-256 starts with these 8 digits."""
    digits = digits.strip().lower()
    if not _DIGITS.fullmatch(digits):
        raise Refused("bad_digits", "give the first 8 digits of the build's SHA-256")
    try:
        rows = approved.load()
    except approved.ApprovedError as exc:
        raise Refused("approved_list", str(exc)) from exc
    found = [row for row in rows if row.build == number and row.sha256.startswith(digits)]
    if len(found) != 1:
        raise Refused("not_approved", f"build {number} with those digits is not on the list of approved builds")
    return found[0]


def find_build(entry: approved.Approved) -> install.Build:
    """The one folder under ``out/sets/`` that holds exactly the approved file."""
    found = [build for _, build in approved.folders(entry)]
    if len(found) != 1:
        how = "no folder" if not found else "more than one folder"
        raise Refused("build_folder", f"{how} under rosalina-mcp/out/sets holds the approved build {entry.build}")
    if str((found[0].manifest or {}).get("frozen_key", "")).lower() != entry.frozen_key:
        raise Refused("frozen_key", "the build's frozen key is not the one on the approved list")
    return found[0]


# ---------------------------------------------------------------------------------------------------- the night rule
def _row_ok(row: object, keys: tuple[str, ...]) -> bool:
    return (isinstance(row, dict) and set(row) == set(keys) and isinstance(row["sha256"], str) and type(row["build"]) is int
            and all(type(row[key]) in (int, float) for key in keys[2:]))


def _read_night(directory: Path) -> dict[str, list[dict[str, object]]]:
    """The console's record; a missing file is empty, a file that cannot be read exactly refuses."""
    shape = {"starts": ("sha256", "build", "at"), "proofs": ("sha256", "build", "committed_at", "at")}
    try:
        text = (directory / NIGHT_FILE).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"starts": [], "proofs": []}
    except (OSError, UnicodeDecodeError) as exc:
        raise Refused("night_record", f"a console's update record ({NIGHT_FILE}) cannot be read") from exc
    try:
        data = json.loads(text)
        if not (isinstance(data, dict) and set(data) == set(shape) and all(_row_ok(row, keys)
                for name, keys in shape.items() for row in data[name])):
            raise ValueError("another shape")
    except (ValueError, TypeError, RecursionError) as exc:
        raise Refused("night_record", f"a console's update record ({NIGHT_FILE}) cannot be used") from exc
    return data


def _add_night(directory: Path, name: str, row: dict[str, object]) -> None:
    data = _read_night(directory)
    data[name] = [*data[name], row]
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=f".{NIGHT_FILE}.", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, directory / NIGHT_FILE)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp)
        raise


def _other_consoles(console_id: str) -> list[str]:
    """Every other console this Mac keeps a folder for that could take an update over the link."""
    ids = {config.ONE_CONSOLE_ID}
    try:
        ids.update(path.name for path in (config.state_dir() / config.CONSOLES_FOLDER).iterdir() if path.is_dir())
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise Refused("night_record", "the consoles' folders cannot be listed") from exc
    return sorted(cid for cid in ids if cid != console_id and re.fullmatch(config.CONSOLE_ID_PATTERN, cid)
                  and not cid.startswith(install.OLD_ID_PREFIX))


def _night_problem(console_id: str, entry: approved.Approved, now: float) -> str | None:
    """Why the other consoles do not let ``console_id`` start this build now, or None."""
    hours = NIGHT_S / 3600
    for other in _other_consoles(console_id):
        directory = config.console_state_dir(other)
        try:
            ledger = LedgerStore(directory).read()
        except LedgerError as exc:
            raise Refused("night_record", f"console {other}: {exc}") from exc
        night = _read_night(directory)
        started = [row.at for row in ledger.applies] + [float(row["at"]) for row in night["starts"]]  # type: ignore[arg-type]
        if ledger.open is not None:
            started.append(ledger.open.at)
        if any(now - at < NIGHT_S for at in started):
            return f"console {other} had an update start within the last {hours:g} hours; one console at a time"
        if not _has_build(ledger, night, entry):
            continue
        if not entry.second_console:
            return f"console {other} has this build and the approved list keeps it to one console"
        if (why := _unproven(directory, ledger, night, entry, now)) is not None:
            return f"console {other} has this build and it is not proven there: {why}"
    return None


def _has_build(ledger: Ledger, night: dict[str, list[dict[str, object]]], entry: approved.Approved) -> bool:
    shas = {row.sha256 for row in ledger.builds}
    shas.update(row.sha256 for row in (ledger.running, ledger.open.new if ledger.open else None) if row is not None)
    shas.update(str(row["sha256"]) for row in night["starts"])
    return entry.sha256 in shas or any(row.build == entry.build for row in (*ledger.applies, *ledger.rollbacks))


def _unproven(directory: Path, ledger: Ledger, night: dict[str, list[dict[str, object]]], entry: approved.Approved,
              now: float) -> str | None:
    proofs = [row for row in night["proofs"] if row["sha256"] == entry.sha256]
    if not proofs:
        return "no second restart is written down"
    proof = max(proofs, key=lambda row: float(row["at"]))  # type: ignore[arg-type]
    committed, proven = float(proof["committed_at"]), float(proof["at"])  # type: ignore[arg-type]
    if now - proven < PROOF_AGE_S:
        return f"its proof is not {PROOF_AGE_S / 3600:g} hours old"
    if any(row.at >= committed for row in ledger.rollbacks):
        return "a rollback came after it"
    if any(row.at > committed for row in ledger.applies) or ledger.open is not None:
        return "another update came after it"
    if ledger.stop is not None:
        return "updates are stopped there"
    if latchfiles.read_latch(directory) is not None:
        return "a latch stands there"
    if ledger.running is None or ledger.running.sha256 != entry.sha256:
        return "it no longer runs there"
    return None


@contextlib.contextmanager
def _one_at_a_time() -> Iterator[None]:
    directory = config.state_dir()
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(directory / LOCK_FILE, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


# ---------------------------------------------------------------------------------------------------------- one read
def _check_records(console_id: str, entry: approved.Approved, now: float) -> Ledger:
    """What this Mac's own records say: no latch, no open update, and the night rule."""
    directory = config.console_state_dir(console_id)
    if (latch := latchfiles.read_latch(directory)) is not None:
        raise Refused("latched", f"a past update or restart ended without a known result ({latch})")
    try:
        ledger = LedgerStore(directory).read()
    except LedgerError as exc:
        raise Refused("ledger", str(exc)) from exc
    if ledger.open is not None:
        raise Refused("ledger_open", "an earlier update is still open; a person settles it (`3ds-mcp rosalina update --settle`)")
    if (why := _night_problem(console_id, entry, now)) is not None:
        raise Refused("one_console", why)
    return ledger


def _battery_text(status: Status) -> str | None:
    problems = battery_problems(status)
    if not problems:
        return None
    if problems[0].startswith("battery_unreadable"):
        return "the battery level is not reported"
    return (f"the battery reads at least {status.battery_pct} % and the console is not known to charge; an update needs "
            f"{MIN_BATTERY_PCT} % or the charger")


def _read_status(lk: link.Link) -> Status:
    got = FsOps(lk).status()
    if got.kind is not ResultKind.OK:
        raise Refused("status_unreadable", "the console's state could not be read")
    return got.value  # type: ignore[return-value]


def prepare(console_id: str, number: int, digits: str, *, target: link.LinkTarget | None,
            link_factory: Callable[[link.LinkTarget], link.Link] | None = None,
            now: Callable[[], float] = time.time) -> Prepared:
    """Every check that needs no change: the files, this Mac's records and one STATUS. Raises ``Refused``."""
    if (by_card := install.self_update_problem(console_id)) is not None:
        raise Refused("old_console", by_card)
    entry = find_approved(number, digits)
    build = find_build(entry)
    if (wrong := install.set_family_problem(console_id, install.manifest_set(build.manifest or {}))) is not None:
        raise Refused("wrong_set", wrong)
    ledger = _check_records(console_id, entry, now())
    refusal = guards.check_build(build.manifest, build.build_number) or guards.check_ledger(ledger, build.manifest or {}, now(), False)
    if refusal is not None:
        raise Refused(refusal.code, refusal.text)
    if target is None:
        raise Refused("not_paired", "no link key is stored")
    factory = link_factory or default_link_factory
    try:
        with factory(target) as lk:
            client = lk.client()
            has_cap = client.hello is not None and bool(client.hello.caps & CAP_TRIAL_UPDATE)
            status = _read_status(lk)
    except (LinkError, OSError) as exc:
        raise Refused("unreachable", "the console could not be reached") from exc
    if (why := _battery_text(status)) is not None:
        raise Refused("battery", why)
    if (refusal := guards.check_status(status, has_cap, ledger, build.build_number, build.sha256)) is not None:
        raise Refused(refusal.code, refusal.text)
    return Prepared(console_id, build, entry, target, factory, now)


# ----------------------------------------------------------------------------------------------------------- the run
class _Store:
    """The console's ledger, with one gate in front of ``open_update``: it is the last step before the apply, so a cancel
    that came first makes it fail, and from then on no cancel is taken."""

    def __init__(self, store: LedgerStore, pass_point: Callable[[], bool]) -> None:
        self._store, self._pass_point = store, pass_point

    def __getattr__(self, name: str) -> object:
        return getattr(self._store, name)

    def open_update(self, **row: object) -> Ledger:
        if not self._pass_point():
            raise LedgerError("cancelled")
        return self._store.open_update(**row)  # type: ignore[arg-type]


def _note_restarts(lk: link.Link, directory: Path) -> None:
    """A restart this run asks for is written down first, as ``n3ds_reboot`` does: the keeper reads the note."""
    reboot = lk.reboot

    def noted(*args: object, **kwargs: object) -> link.Settled:
        got = FsOps(lk).status()
        boot = got.value.boot_count if got.kind is ResultKind.OK else None  # type: ignore[attr-defined]
        with contextlib.suppress(OSError):
            freeze.write_note(directory, freeze.RestartNote(time.time(), boot))
        settled = reboot(*args, **kwargs)  # type: ignore[arg-type]
        if settled.kind is not ResultKind.UNKNOWN:
            with contextlib.suppress(OSError):
                freeze.drop_note(directory)
        return settled

    lk.reboot = noted  # type: ignore[method-assign]


def _latch_before_stage(prepared: Prepared, lk: link.Link) -> None:
    """Asked by the run after its checks and before the first frame that changes the console: check again, write the start
    down and write the latch. Any failure means no update."""
    if (why := _battery_text(_read_status(lk))) is not None:
        raise Refused("battery", why)
    cid, entry = prepared.console_id, prepared.entry
    directory = config.console_state_dir(cid)
    try:
        with _one_at_a_time():
            _check_records(cid, entry, prepared.now())
            _add_night(directory, "starts", {"sha256": entry.sha256, "build": entry.build, "at": prepared.now()})
            latchfiles.write_pending(
                f"module update from a chat: build {entry.build} {entry.sha256[:8]} started at {prepared.now():.0f}",
                directory, console_id=cid, cls=LATCH_CLASS)
    except OSError as exc:
        raise Refused("record", f"the start could not be written down ({exc.__class__.__name__})") from exc


def execute(prepared: Prepared, *, pass_point: Callable[[], bool], cancelled: Callable[[], bool],
            say: Callable[[str], object]) -> Result:
    """Run the update to its end; blocking. ``pass_point`` is asked once, right before the apply: False cancels."""
    cid = prepared.console_id
    directory = config.console_state_dir(cid)
    store = LedgerStore(directory)
    why: list[Refused] = []
    begun: list[bool] = []  # set once the start and the latch are written: before that no frame changes the console
    stays = f"The start is written down, so no chat updates another console for {NIGHT_S / 3600:g} hours"
    with prepared.link_factory(prepared.target) as lk:
        _note_restarts(lk, directory)

        def confirm(_old: object, _new: object) -> bool:
            try:
                if cancelled():
                    raise Refused("cancelled", "cancelled before anything was sent")
                _latch_before_stage(prepared, lk)
            except Refused as exc:
                why.append(exc)
                return False
            begun.append(True)
            return True

        try:
            outcome = autoupdate.run_flow(lk, prepared.build, _Store(store, pass_point),  # type: ignore[arg-type]
                                          sitting=False, no_commit=False, confirm=confirm, say=say, now=prepared.now,
                                          console_id=cid)
        except Exception as exc:
            if begun:
                raise  # the job reports it as unknown; the latch stands
            LOG.error("the module update broke off before its first frame: %s", type(exc).__name__)
            return Result("failed", "interrupted", f"the job broke off ({type(exc).__name__}); nothing was sent.")
        if why:
            left = f" {stays}." if why[0].code == "record" else ""
            return Result("cancelled" if why[0].code == "cancelled" else "failed", why[0].code,
                          f"{why[0].text}; nothing was sent.{left}")
        if outcome.kind is ResultKind.UNKNOWN:
            return Result("unknown", outcome.code, outcome.text)
        if outcome.kind is not ResultKind.OK:
            if cancelled():
                return Result("cancelled", "cancelled", "cancelled before the apply; nothing was replaced, the file is only "
                                                        "staged. The console stays latched until the keeper or a person has looked.")
            left = f" {stays}, and this one stays latched until the keeper or a person has looked." if begun else ""
            return Result("failed", outcome.code, f"{outcome.text}{left}")
        committed = prepared.now()
        say("committed; restarting once more to prove the new module ...")
        return _prove(prepared, lk, store, directory, committed, outcome.text)


def _marker_gone(lk: link.Link) -> bool:
    """Wait until the console may restart: its start marker is off the card and it has run as long as every other restart asks for.
    False when that did not happen within ``MARKER_WAIT_S``."""
    end = lk.clock.now() + MARKER_WAIT_S
    while True:
        got = FsOps(lk).status()  # one lost answer is asked again; only a known good one lets the console restart
        status = got.value if got.kind is ResultKind.OK else None
        if (status is not None and status.trial_flags is not None  # type: ignore[attr-defined]
                and not status.trial_flags & MARKER_FLAG and status.uptime_s >= freeze.MIN_UPTIME_S):  # type: ignore[attr-defined]
            return True
        if lk.clock.now() + MARKER_POLL_S > end:
            return False
        lk.clock.sleep(MARKER_POLL_S)


def _prove(prepared: Prepared, lk: link.Link, store: LedgerStore, directory: Path, committed: float, text: str) -> Result:
    """The second restart after a good update; only a console that comes back well is written down as proven."""
    entry = prepared.entry
    sha4 = bytes.fromhex(entry.sha256[:8])

    def good(status: Status) -> bool:
        return status.running_sha4 == sha4 and status.build == entry.build and status.trial_state == TrialState.NONE

    unproven = f"{text} It is not written down as proven, so no chat puts this build on another console."
    try:
        if not _marker_gone(lk):
            return Result("done", "updated_unproven", f"{text} The console's start-up marker did not go, so it was not restarted "
                                                      "again. It is not written down as proven.")
        before = _read_status(lk)
        running = store.read().running
        if not good(before) or running is None or running.sha256 != entry.sha256:
            return Result("done", "updated_unproven", unproven)
        settled = lk.reboot(force=False)
        if settled.kind is ResultKind.UNKNOWN:
            unknown = f"{text} The restart that follows ended without a known result."
            try:
                latchfiles.write_pending("module update from a chat: the second restart ended UNKNOWN", directory,
                                         console_id=prepared.console_id)
            except OSError as exc:  # never "done": what the console does now is not known
                LOG.error("module update: the latch of the second restart was not written: %s", type(exc).__name__)
                unknown += " Its own latch could not be written; a person must look at the console."
            return Result("unknown", settled.code, unknown)
        if settled.kind is not ResultKind.OK:
            return Result("done", "updated_unproven", unproven)
        after = _read_status(lk)
        if not good(after) or after.boot_count <= before.boot_count:
            return Result("done", "updated_unproven", unproven)
        _add_night(directory, "proofs", {"sha256": entry.sha256, "build": entry.build, "committed_at": committed,
                                         "at": prepared.now()})
    except (Refused, LinkError, LedgerError, OSError) as exc:
        LOG.warning("module update: the second restart was not proven: %s", type(exc).__name__)
        return Result("done", "updated_unproven", unproven)
    return Result("done", "updated", f"{text} Restarted once more and it runs well: written down as proven.")
