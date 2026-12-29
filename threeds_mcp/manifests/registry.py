"""The manifest registry: loads, checks, holds pending ones, and implements ``ManifestsFacade``.

Sources: ``recipes/*/app.toml`` in the repo (name = folder) and ``<state dir>/manifests/*.toml`` (name =
file stem). A bad manifest is skipped with a reason (see :meth:`ManifestRegistry.report`); it never raises.
Two manifests that share a name, a title ID or an 8-character process name are all refused as ambiguous.
Only *accepted* manifests (widening digest recorded after a guard ``confirm``) are returned by the facade.
"""

from __future__ import annotations

import dataclasses
import os
import stat
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from threeds_mcp.config import current_console_id
from threeds_mcp.manifests import accept as _accept
from threeds_mcp.manifests.accept import AcceptanceStore, AcceptOutcome, question_for
from threeds_mcp.manifests.elf import MAX_ELF_BYTES, ElfError, ElfSymbols, parse_elf
from threeds_mcp.manifests.resolve import ELF_UNUSABLE, Resolution, resolve
from threeds_mcp.manifests.schema import (
    ELF_STEM,
    MAX_MANIFEST_BYTES,
    ManifestError,
    ManifestModel,
    parse_manifest,
    to_facade,
    valid_name,
)
from threeds_mcp.server.answers import NOBODY, REASK_GAP_S, ReaskBook, is_human_no, is_human_yes, is_unattended
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.standing.log import StandingLog, make_line
from threeds_mcp.unattended import policy as pol

MAX_FILES_PER_DIR = 64
ACCEPT_TOOL = "n3ds_manifest_accept"
NOT_BOUND_REASON = "let this server in at the guard first (n3ds_status shows its code)"
DECLINED_REASON = "you declined this version of the manifest; change the manifest to be asked again"
CHANGED_REASON = "the manifest changed while you were asked; accept again to review the new version"


@dataclass(frozen=True)
class LoadEntry:
    """What happened to one manifest file: ``status`` is ``accepted``, ``pending`` or ``refused``."""

    name: str
    source: str
    status: str
    reason: str = ""
    model: ManifestModel | None = field(default=None, repr=False)


_OWN_TREE = "sdmc:/3ds"  # where an app's files may lie for full control to accept its manifest, besides its save folder


def _installed_policy() -> pol.Policy:
    return pol.load_installed(today=date.today())


def _within_rule(model: ManifestModel, title: pol.Title) -> bool:
    """True for a manifest of the listed title whose every path lies below ``sdmc:/3ds`` or in the title's save folder.

    Narrow on purpose: a loader host or a probe (its folder is outside both) is left for a person."""
    from threeds_mcp.files import paths  # noqa: PLC0415 - deferred: the files package imports the gate, which imports this
    if model.title_id.upper() not in title.title_ids or model.kind or model.probe:
        return False
    save = paths.key(title.save_folder.rstrip("/")) if title.save_folder else ""
    named = (*model.writable, *model.saves, *model.logs, *model.backup, *model.optional_saves, *model.transient,
             model.app_folder, model.probe_boot, model.net_address_file)
    for path in filter(None, named):
        try:
            found = paths.key(paths.canonical(path, allow_trailing_slash=True))
        except paths.PathError:
            return False
        below_own = found != paths.key(_OWN_TREE) and paths.is_under(found, paths.key(_OWN_TREE))
        if not (below_own or (save and paths.is_under(found, save))):
            return False
    return True


def default_recipes_dir() -> Path:
    """The repo's ``recipes/`` folder (next to the ``threeds_mcp`` package)."""
    return Path(__file__).resolve().parents[2] / "recipes"


_OPEN_FLAGS = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)


class FileTooLarge(ManifestError):
    """A file is over the read limit (a typed error, so callers never match its message)."""


def _read_regular(path: Path, limit: int, what: str, *, owned: bool = False) -> bytes:
    """Read a plain file at most ``limit`` bytes: opened without following links and checked on the descriptor.

    ``owned`` also requires it to belong to this user and not be group- or world-writable.
    """
    try:
        fd = os.open(path, _OPEN_FLAGS)
    except OSError as exc:
        if isinstance(exc, FileNotFoundError):
            raise
        raise ManifestError(f"{what} cannot be opened (a link, or unreadable)") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ManifestError(f"{what} is not a plain file")
        if info.st_size > limit:
            raise FileTooLarge(f"{what} is larger than {limit} bytes")
        if owned and (info.st_uid != os.geteuid() or info.st_mode & 0o022):
            raise ManifestError(f"{what} is not owned by you, or is writable by others")
        with os.fdopen(fd, "rb", closefd=False) as handle:
            return handle.read(limit + 1)
    finally:
        os.close(fd)


def _read_small(path: Path) -> bytes:
    return _read_regular(path, MAX_MANIFEST_BYTES, "manifest")


@dataclass(frozen=True)
class CrashSymbols:
    """The crash decoder's view of one accepted manifest."""

    name: str
    build_id_symbol: str
    expected_build_id: str | None
    read_elf: Callable[[], bytes]


def _symbolize_cap() -> int:
    from threeds_mcp.gdb.symbolize import MAX_SYMBOLIZE_ELF_BYTES  # local: symbolize imports the manifest ELF reader

    return MAX_SYMBOLIZE_ELF_BYTES + 1


def _bind_code(session: Any) -> str | None:
    """This server's bind code, when the session can name it (it goes in ``guard_code``, never in text)."""
    ident = getattr(session, "identity", None) or getattr(getattr(session, "_gate", None), "identity", None)
    code = getattr(ident, "code", None)
    return code if isinstance(code, str) else None


@dataclass(frozen=True)
class AcceptReply(AcceptOutcome):
    """An ``AcceptOutcome`` that can carry the bind code as data (never in ``reason``: result text is not redacted)."""

    guard_code: str | None = None
    needs_human: bool = False  # a keeper answered: nobody was asked


class ManifestRegistry:
    """Implements ``ManifestsFacade`` (``names``/``get``/``for_process``) over accepted manifests."""

    def __init__(self, state_dir: Path, *, recipes_dir: Path | None = None, elf_dirs: Sequence[Path] = (),
                 clock: Callable[[], float] = time.monotonic,
                 load_policy: Callable[[], pol.Policy] = _installed_policy) -> None:  # fmt: skip
        self._load_policy = load_policy
        self._state_dir = Path(state_dir)
        self._recipes_dir = recipes_dir
        self._elf_dirs = tuple(Path(d) for d in elf_dirs)
        self._store = AcceptanceStore(self._state_dir)
        self._clock = clock
        self._reasks = ReaskBook()  # non-answers per (name, widening digest): spaced and capped, this process only
        self._entries: list[LoadEntry] = []
        self._accepted: dict[str, dict[str, Any]] = {}
        self._resolutions: dict[str, Resolution] = {}
        self._declined: set[tuple[str, str]] = set()  # (name, widening digest) a human pressed `n` for, this process only
        self.reload()

    # ------------------------------------------------------------ loading
    def reload(self) -> None:
        """Re-read every manifest and the acceptance record. Never raises."""
        parsed: list[tuple[str, str, ManifestModel | None, str]] = []
        sources: list[tuple[str, Path, bool]] = []  # (name, file, from the repo's recipes/)
        if self._recipes_dir is not None:
            sources += [(d.name, d / "app.toml", True) for d in self._listing(self._recipes_dir, dirs=True)]
        sources += [(f.stem, f, False) for f in self._listing(self._state_dir / "manifests", suffix=".toml")]
        for name, path, from_recipes in sources:
            try:
                if not valid_name(name):
                    raise ManifestError("manifest name must be 1 to 32 characters of a-z 0-9 _ -")
                model = parse_manifest(name, _read_small(path), may_claim_test_app=from_recipes)
                parsed.append((name, str(path), model, ""))
            except FileNotFoundError:
                continue  # a recipe folder without app.toml is not a manifest
            except (ManifestError, OSError) as exc:
                reason = str(exc) if isinstance(exc, ManifestError) else "unreadable"
                parsed.append((name, str(path), None, reason))
        self._accepted = self._store.load()
        self._entries = self._classify(parsed)
        self._resolutions = {k: v for k, v in self._resolutions.items() if k in self._visible()}

    @staticmethod
    def _listing(folder: Path, *, dirs: bool = False, suffix: str = "") -> list[Path]:
        try:
            names = sorted(os.listdir(folder))[:MAX_FILES_PER_DIR]
        except OSError:
            return []
        return [folder / n for n in names if dirs or n.endswith(suffix)]

    def _classify(self, parsed: list[tuple[str, str, ManifestModel | None, str]]) -> list[LoadEntry]:
        models = [item[2] for item in parsed if item[2] is not None]
        keys: dict[str, dict[str, list[str]]] = {"name": {}, "title_id": {}, "process_name": {}, "app_folder": {}}
        for m in models:
            keys["name"].setdefault(m.name, []).append(m.name)
            keys["title_id"].setdefault(m.title_id, []).append(m.name)
            keys["process_name"].setdefault(m.process8, []).append(m.name)
            if m.app_folder:  # HF-AF: two manifests may not claim one top-level folder (case-folded)
                keys["app_folder"].setdefault(m.app_folder.casefold(), []).append(m.name)
        entries = []
        for name, source, model, reason in parsed:
            if model is None:
                entries.append(LoadEntry(name, source, "refused", reason))
                continue
            clash = next(
                (f"{label} shared with {', '.join(sorted(set(group) - {name}) or [name])}"
                 for label, key in (("name", model.name), ("title_id", model.title_id), ("process_name", model.process8),
                                    ("app_folder", model.app_folder.casefold()))
                 if key and len((group := keys[label][key])) > 1),
                "",
            )  # fmt: skip
            if clash:
                entries.append(LoadEntry(name, source, "refused", f"ambiguous: {clash}"))
                continue
            record = self._accepted.get(name)
            if record is not None and record["widening_digest"] == model.widening_digest:
                entries.append(LoadEntry(name, source, "accepted", "", model))
            else:
                why = "first load: waiting for your confirmation" if record is None else "safety-relevant fields changed: waiting for your confirmation"
                entries.append(LoadEntry(name, source, "pending", why, model))
        return entries

    def _visible(self) -> set[str]:
        return {e.name for e in self._entries if e.status == "accepted"}

    # ------------------------------------------------------------ reports
    def report(self) -> list[LoadEntry]:
        """Every manifest file seen, with its status and reason (for the status tool)."""
        return list(self._entries)

    def describe(self) -> dict[str, Any]:
        """A JSON-able summary for ``n3ds_status``."""
        return {
            "manifests": [
                {"name": e.name, "status": e.status, "reason": e.reason, "declined": self._is_declined(e)}
                for e in self._entries
            ],
            "acceptance_note": self._store.note,
        }

    def _is_declined(self, entry: LoadEntry) -> bool:
        return entry.model is not None and (entry.name, entry.model.widening_digest) in self._declined

    def pending(self) -> list[LoadEntry]:
        """The manifests waiting for a guard ``confirm``."""
        return [e for e in self._entries if e.status == "pending"]

    # ------------------------------------------------------------ acceptance
    async def accept(self, name: str, session_or_guard: Any) -> AcceptOutcome:
        """Ask the human (guard ``confirm``) to accept pending manifest ``name`` and record a yes.

        ``session_or_guard`` is a ``GateSession`` (its ``console.guard`` is used) or anything with ``confirm``.
        """
        self.reload()
        entry = next((e for e in self._entries if e.name == name), None)
        if entry is None:
            return AcceptOutcome(False, "no manifest by that name")
        if entry.status == "refused" or entry.model is None:
            return AcceptOutcome(False, f"manifest is refused: {entry.reason}")
        if entry.status == "accepted":
            return AcceptOutcome(True, "already accepted")
        key = (name, entry.model.widening_digest)
        if key in self._declined:
            return AcceptOutcome(False, DECLINED_REASON)
        waiting = self._reasks.check(key, self._clock())
        if waiting is not None:
            return AcceptOutcome(False, waiting)  # refused with no prompt
        guard = session_or_guard.console.guard if hasattr(session_or_guard, "console") else session_or_guard
        old = self._accepted.get(name, {}).get("widening")
        question = question_for(entry.model, old)
        if len(question) > _accept.GUARD_QUESTION_MAX:
            return AcceptOutcome(False, _accept.QUESTION_TOO_LARGE)
        try:
            answer = await guard.confirm(question, ACCEPT_TOOL)
        except OSError:
            self._reasks.note_unanswered(key, self._clock())
            return AcceptOutcome(False, f"the guard did not answer: not a no; ask again in {int(REASK_GAP_S)} s")
        if is_unattended(answer):  # nobody was asked: no re-ask is spent and nothing is declined
            if self._accept_by_rule(entry.model):
                return self._recorded(name, entry.model, by="full control")
            return AcceptReply(False, f"{NOBODY}; it is accepted later at the window", needs_human=True)
        if not is_human_yes(answer):
            if is_human_no(answer):
                self._declined.add(key)  # only a pressed `n`: not asked again for this version of the manifest
                return AcceptOutcome(False, f"not accepted ({answer.reason})")
            if "not the bound client" in answer.reason:  # no question was shown: do not spend a re-ask
                return AcceptReply(False, NOT_BOUND_REASON, guard_code=_bind_code(session_or_guard))
            self._reasks.note_unanswered(key, self._clock())
            return AcceptOutcome(
                False, f"no answer at the guard ({answer.reason or 'none'}): not a no; ask again in {int(REASK_GAP_S)} s"
            )
        return self._recorded(name, entry.model)

    def _accept_by_rule(self, model: ManifestModel) -> bool:
        """True when full control accepts ``model`` on this console and the line saying so is written."""
        try:
            policy = self._load_policy()
        except pol.PolicyError:
            return False
        console, title = current_console_id(), policy.titles.get(model.name)
        if title is None or not pol.allows(policy, console, "full_control") or not _within_rule(model, title):
            return False
        try:
            StandingLog(self._state_dir / "unattended-installs.log").append(make_line(
                time=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"), grant="full_control", klass="manifest_accept",
                digest=model.widening_digest, tool=ACCEPT_TOOL, slot=console))
        except (OSError, ValueError):
            return False
        return True

    def _recorded(self, name: str, model: ManifestModel, by: str = "") -> AcceptOutcome:
        try:
            self._store.record(model, by=by)  # the digest that was judged, whatever the file says now
        except OSError:
            return AcceptOutcome(False, "could not write the acceptance record")
        self.reload()
        now = next((e for e in self._entries if e.name == name), None)
        if now is None or now.status != "accepted":
            return AcceptOutcome(False, CHANGED_REASON)
        return AcceptOutcome(True)

    # ------------------------------------------------------------ boot and ELF
    def refresh_boot(self, name: str, boot_text: str | None) -> Resolution:
        """Resolve accepted manifest ``name`` against ``boot_text`` (the content of its ``boot.txt``)."""
        model = self._model(name)
        if model is None:
            return Resolution(False, "no accepted manifest by that name")
        elf, unreadable = self._load_elf(model)
        result = resolve(model, boot_text, elf)
        if unreadable:
            result = dataclasses.replace(result, elf_status=ELF_UNUSABLE)
        self._resolutions[name] = result
        return result

    def resolution(self, name: str) -> Resolution | None:
        """The last resolution of ``name``, if any."""
        return self._resolutions.get(name)

    def invalidate_regions(self, name: str) -> None:
        """Forget the resolution (and so the readable regions) of ``name``.

        The wiring calls this on launch, kill and reconnect: the old addresses belong to the old process.
        """
        self._resolutions.pop(name, None)

    def _load_elf(self, model: ManifestModel) -> tuple[ElfSymbols | None, bool]:
        """The ELF for ``model`` and whether a candidate was found but unusable.

        The file is ``<title>.elf`` for a title that is a plain slug (W1-2), its real path must lie inside the real
        path of one of ``elf_dirs``, it is opened without following links, and it must be a regular file owned by
        this user and not group- or world-writable. A bad candidate in one directory does not stop the search.
        """
        if ELF_STEM.fullmatch(model.title) is None:
            return None, False
        unusable = False
        for folder in self._elf_dirs:
            try:
                root = Path(os.path.realpath(folder))
                path = root / f"{model.title}.elf"
                if Path(os.path.realpath(path)).parent != root:
                    unusable = True
                    continue
                return parse_elf(_read_regular(path, MAX_ELF_BYTES, "ELF", owned=True)), False
            except FileNotFoundError:
                continue
            except (OSError, ElfError, ManifestError):
                unusable = True
        return None, unusable

    def crash_symbols(self, title_id: str) -> CrashSymbols | None:
        """What the crash decoder needs for the accepted manifest whose title id is ``title_id`` (16 hex digits), or None.

        ``expected_build_id`` is the last resolution's build id (from boot.txt), None when none was read yet; the symbolizer
        then refuses ``elf_mismatch`` rather than trust an ELF of unknown age. ``read_elf`` opens the ELF as ``_load_elf`` does
        (no links, regular file, owned by this user, inside an ELF folder) and reads at most the symbolizer cap plus one byte.
        """
        wanted = title_id.upper()
        model = next((e.model for e in self._entries if e.status == "accepted" and e.model and e.model.title_id.upper() == wanted), None)
        if model is None:
            return None
        resolution = self._resolutions.get(model.name)
        return CrashSymbols(model.name, model.build_id_symbol, (resolution.build_id or None) if resolution else None,
                            lambda: self._read_symbolize_elf(model))

    def _read_symbolize_elf(self, model: ManifestModel) -> bytes:
        if ELF_STEM.fullmatch(model.title) is None:
            raise Refused(Reason.ELF_MISMATCH, "the manifest's title is not a plain name, so no ELF can be looked up for it")
        for folder in self._elf_dirs:
            try:
                root = Path(os.path.realpath(folder))
                path = root / f"{model.title}.elf"
                if Path(os.path.realpath(path)).parent != root:
                    continue
                return _read_regular(path, _symbolize_cap(), "ELF", owned=True)
            except FileNotFoundError:
                continue
            except FileTooLarge as exc:
                raise Refused(Reason.ELF_TOO_BIG, "the ELF is over the 64 MiB symbolizer cap") from exc
            except (OSError, ManifestError):
                continue
        raise Refused(Reason.ELF_MISMATCH, f"no ELF for {model.title} was found in the ELF folders")

    # ------------------------------------------------------------ the facade
    def _model(self, name: str) -> ManifestModel | None:
        return next((e.model for e in self._entries if e.name == name and e.status == "accepted"), None)

    def _facade(self, model: ManifestModel) -> Manifest:
        resolution = self._resolutions.get(model.name)
        fields = to_facade(model, resolution.regions if resolution else ())
        known = {f.name for f in dataclasses.fields(Manifest)}
        return Manifest(**{k: v for k, v in fields.items() if k in known})

    def digest(self, name: str) -> str | None:
        """The accepted manifest's full digest (what a recipe's plan pins and the runner re-reads between steps), or None."""
        model = self._model(name)
        return model.digest if model else None

    def widening_digest(self, name: str) -> str | None:
        """The accepted manifest's widening digest (what the install confirm is recorded against), or None."""
        model = self._model(name)
        return model.widening_digest if model else None

    def names(self) -> list[str]:
        """The accepted manifest names."""
        return [e.name for e in self._entries if e.status == "accepted"]

    def get(self, name: str) -> Manifest | None:
        """The accepted manifest called ``name``."""
        model = self._model(name)
        return self._facade(model) if model else None

    def for_process(self, process_name: str) -> Manifest | None:
        """The accepted manifest whose 8-character process name equals the first 8 characters of ``process_name``."""
        wanted = process_name[:8]
        model = next((e.model for e in self._entries if e.status == "accepted" and e.model and e.model.process8 == wanted), None)
        return self._facade(model) if model else None
