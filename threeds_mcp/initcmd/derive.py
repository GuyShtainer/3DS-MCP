"""Find the project's files and work out the manifest values from them (B1 plan sections 2 and 3, field table 2.3).

``find_inputs`` locates and reads (Makefile, RSF, built files, ELF, build record); ``derive`` reconciles them into a
``Derived``. The built file wins every disagreement: a process name comes from the built exheader, never from ``APP_TITLE``
(N2). Every user-caused refusal is raised here as ``InitRefused``; a later schema refusal is then an init bug (exit 4).
Notes (WARN/INFO) never hold an absolute folder; a Makefile ``CURDIR`` is never printed.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path

from threeds_mcp.files.paths import IMAGE_EXTENSIONS, PathError, canonical
from threeds_mcp.gdb.policy import is_denied
from threeds_mcp.initcmd.binfiles import Smdh, decode_name, read_3dsx
from threeds_mcp.initcmd.makefile import MakeVars, expand, read_makefile
from threeds_mcp.initcmd.model import Derived, InitOptions, InitRefused, Kind, Note, SymbolLine, _Unknown
from threeds_mcp.initcmd.rsf import RsfFacts, read_rsf, title_id_from_unique
from threeds_mcp.install.cia import MAX_CIA_BYTES, CiaError, CiaInfo, parse_cia, read_regular
from threeds_mcp.install.scan import RECORD_NAME, BuildRecord, Untracked, elf_build_id, load_record, record_elf
from threeds_mcp.manifests.elf import MAX_ELF_BYTES, ElfError, ElfSymbol, parse_elf
from threeds_mcp.manifests.schema import (
    ELF_STEM,
    MAX_REPO_CHARS,
    MAX_SYMBOL_SIZE,
    ORDINARY_APP_TITLE_HIGH,
    PROBE_PROC8,
    PROBE_TREE,
    PROCESS_NAME_KERNEL_CHARS,
    PROCESS_NAME_MAX,
    valid_name,
)
from threeds_mcp.testapp import TEST_APP_NAME, TEST_APP_TITLE_ID

MAX_3DSX_BYTES = 64 << 20
MAX_BUILD_ID_SYMBOL = 4096
_HEX16 = re.compile(r"[0-9A-Fa-f]{16}")
_SLUG_OTHER = re.compile(r"[^a-z0-9_-]")


@dataclass(frozen=True)
class Found:
    """What ``find_inputs`` found and read. ``repo`` is None for a plugin target (nothing of the project is read)."""

    project: Path
    name: str
    repo: Path | None = None
    makefile: MakeVars | None = None
    target: str | None = None  # the Makefile TARGET, resolved; None when absent or unknown
    app_title: str | None = None  # the Makefile APP_TITLE, resolved and unquoted
    rsf: RsfFacts | None = None
    cia: CiaInfo | None = None
    cia_path: Path | None = None
    threedsx_path: Path | None = None
    smdh: Smdh | None = None
    binary_sha256: str = ""
    elf: bytes | None = None
    record: BuildRecord | None = None
    target_info: CiaInfo | None = None  # plugin target: the --target-cia
    notes: tuple[Note, ...] = field(default=())


# ---- small helpers --------------------------------------------------------------------------------------------------------
def _note(notes: list[Note], level: str, where: str, text: str) -> None:
    notes.append(Note(level, where, text))  # type: ignore[arg-type]


def find_repo(project: Path) -> Path | None:
    """The first folder at or above ``project`` that holds ``.git`` (a folder, or a file in a worktree); no git call."""
    start = Path(project).resolve()
    for folder in (start, *start.parents):
        if (folder / ".git").exists():
            return folder
    return None


def _default_name(project: Path) -> str:
    slug = _SLUG_OTHER.sub("-", project.name.lower())
    if not valid_name(slug):
        raise InitRefused("name", f"the folder name does not make a manifest name ({slug!r}); pass --name (lower case, digits, - and _)")
    return slug


def _unquote(text: str) -> str:
    text = text.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text


def _resolved(mk: MakeVars | None, var: str, notes: list[Note]) -> str | None:
    """The expanded value of a Makefile variable, or None (absent, unknown or conditional-only, each said once)."""
    if mk is None:
        return None
    if var in mk.conditional:
        _note(notes, "warn", var, f"Makefile variable {var} is assigned only inside a conditional block; not used")
    if var not in mk.values:
        return None
    value = expand(mk.values[var], mk.values)
    if isinstance(value, _Unknown):
        _note(notes, "info", var, f"Makefile variable {var} could not be worked out; not used")
        return None
    return value.strip()


def _hash(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unique(project: Path, pattern: str, label: str, flag: str, notes: list[Note]) -> Path | None:
    """The one file in the project root matching ``pattern``; two or more refuse; none is None."""
    hits = sorted(p for p in project.glob(pattern) if p.is_file())
    if len(hits) > 1:
        raise InitRefused(label, f"the project folder holds {len(hits)} {pattern} files; pass {flag} to say which")
    if hits:
        _note(notes, "info", label, f"{hits[0].name} found by glob (no usable TARGET)")
        return hits[0]
    return None


def _pick(opt: Path | None, project: Path, target: str | None, ext: str, label: str, notes: list[Note]) -> Path | None:
    if opt is not None:
        return Path(opt)
    if target:
        candidate = project / f"{target}{ext}"
        if candidate.is_file():
            return candidate
    return _unique(project, f"*{ext}", label, f"--{label}", notes)


def _read_binary(path: Path, label: str, cap: int) -> bytes:
    try:
        return read_regular(path, cap)
    except CiaError as exc:
        raise InitRefused(label, exc.text) from exc
    except OSError as exc:
        raise InitRefused(label, f"cannot read the file ({exc.strerror or 'error'})") from exc


def _load_elf(found_elf: Path | None, explicit: bool, notes: list[Note]) -> bytes | None:
    if found_elf is None:
        return None
    try:
        return _read_binary(found_elf, "elf", MAX_ELF_BYTES)
    except InitRefused:
        if explicit:
            raise
        _note(notes, "warn", "elf", "the ELF cannot be read; no symbols or build id")
        return None


# ---- find_inputs ----------------------------------------------------------------------------------------------------------
def _plugin_inputs(opts: InitOptions) -> Found:
    project = Path(opts.project).resolve()
    info = None
    if opts.target_cia is not None:
        try:
            info = parse_cia(_read_binary(Path(opts.target_cia), "target_cia", MAX_CIA_BYTES))
        except CiaError as exc:
            raise InitRefused("target_cia", f"{exc.reason}: {exc.text}") from exc
    return Found(project=project, name=opts.name or _default_name(project), target_info=info)


def _record_and_elf(found_repo: Path, opts: InitOptions, project: Path, target: str | None, notes: list[Note]) -> tuple[BuildRecord | None, bytes | None]:
    record: BuildRecord | None = None
    try:
        record = load_record(found_repo)
    except Untracked:
        level = "info" if not (found_repo / RECORD_NAME).exists() else "warn"
        _note(notes, level, "build_record", f"no usable {RECORD_NAME} at the repo root (build with the build-record target first)")
    elf: bytes | None = None
    elf_path: Path | None = None
    if record is not None:
        try:
            elf = record_elf(record, found_repo)
            elf_path = (found_repo / record.elf).resolve()
        except Untracked:
            _note(notes, "warn", "elf", f"the ELF the {RECORD_NAME} names cannot be read; trying --elf and the project folder")
    if elf is not None:
        if opts.elf is not None and Path(opts.elf).resolve() != elf_path:
            _note(notes, "warn", "elf", f"--elf names another file than the {RECORD_NAME} does; the record's ELF is used")
        beside = project / f"{target}.elf" if target else None
        if beside is not None and beside.is_file() and beside.resolve() != elf_path:
            _note(notes, "warn", "elf", f"{beside.name} in the project differs from the ELF the {RECORD_NAME} names; the record's is used")
        return record, elf
    path = Path(opts.elf) if opts.elf is not None else _pick(None, project, target, ".elf", "elf", notes)
    return record, _load_elf(path, opts.elf is not None, notes)


def _check_repo_text(repo: Path) -> None:
    """The manifest's ``repo`` key holds 1 to ``MAX_REPO_CHARS`` printable ASCII characters; refuse a folder that cannot (never printed)."""
    text = str(repo)
    if not 1 <= len(text) <= MAX_REPO_CHARS or any(not 0x20 <= ord(char) < 0x7F for char in text):
        raise InitRefused("repo", f"the repo folder's path must be 1 to {MAX_REPO_CHARS} printable ASCII characters (the manifest's repo key); "
                          "move the project or write repo by hand")  # fmt: skip


def find_inputs(opts: InitOptions) -> Found:
    """Locate and read everything init needs. Raises ``InitRefused`` for a missing build, two candidates or an unreadable file."""
    if opts.kind == "plugin-target":
        return _plugin_inputs(opts)
    project = Path(opts.project).resolve()
    if not project.is_dir():
        raise InitRefused("project", "the project folder does not exist")
    notes: list[Note] = []
    name = opts.name or _default_name(project)
    repo = find_repo(project)
    if repo is None:
        repo = project
        _note(notes, "info", "repo", "not in a git tree; every send is refused")
    elif repo != project:
        _note(notes, "info", "repo", "repo differs from project (the build record is read from the repo folder)")
    _check_repo_text(repo)
    mk_path = Path(opts.makefile) if opts.makefile is not None else project / "Makefile"
    mk: MakeVars | None = None
    if opts.makefile is not None or mk_path.is_file():
        mk = read_makefile(mk_path, project)
    else:
        _note(notes, "info", "makefile", "no Makefile found; TARGET, APP_TITLE and the RSF are read from flags and defaults only")
    target = _resolved(mk, "TARGET", notes)
    app_title = _unquote(_resolved(mk, "APP_TITLE", notes) or "") or None
    rsf = _read_rsf(opts, mk, project, notes)
    cia_path = threedsx_path = None
    if opts.kind != "3dsx":
        cia_path = _pick(opts.cia, project, target, ".cia", "cia", notes)
    if opts.kind not in ("cia", "two-core"):
        threedsx_path = _pick(opts.threedsx, project, target, ".3dsx", "3dsx", notes)
    if cia_path is not None and threedsx_path is not None and opts.kind is None:
        _note(notes, "info", "kind", "a .3dsx was also found; the .cia is used (pass --kind 3dsx for the .3dsx)")
        threedsx_path = None
    if cia_path is None and threedsx_path is None:
        raise InitRefused("binary", "no built .cia or .3dsx found; build first, or pass --cia or --3dsx")
    cia: CiaInfo | None = None
    smdh: Smdh | None = None
    binary_hash = ""
    if cia_path is not None:
        data = _read_binary(cia_path, "cia", MAX_CIA_BYTES)
        try:
            cia = parse_cia(data)
        except CiaError as exc:
            raise InitRefused("cia", f"{exc.reason}: {exc.text}") from exc
        binary_hash = _hash(data)
    else:
        assert threedsx_path is not None
        binary_hash = _hash(_read_binary(threedsx_path, "3dsx", MAX_3DSX_BYTES))
        smdh = read_3dsx(threedsx_path)
    record, elf = _record_and_elf(repo, opts, project, target, notes)
    _check_record(record, elf, binary_hash, notes)
    return Found(project, name, repo, mk, target, app_title, rsf, cia, cia_path, threedsx_path, smdh, binary_hash, elf, record, None, tuple(notes))


def _read_rsf(opts: InitOptions, mk: MakeVars | None, project: Path, notes: list[Note]) -> RsfFacts | None:
    values = {**mk.values, **mk.defines} if mk is not None else {}  # the makerom -D defines win over the Makefile's values
    path: Path | None = Path(opts.rsf) if opts.rsf is not None else None
    if path is None:
        named = _resolved(mk, "RSF", notes)
        path = (project / named) if named else project / "app.rsf"
        if not path.is_file():
            _note(notes, "info", "rsf", "no RSF found; the built file alone decides")
            return None
    return read_rsf(path, values)


def _check_record(record: BuildRecord | None, elf: bytes | None, binary_hash: str, notes: list[Note]) -> None:
    if record is None:
        return
    if record.sha256 != binary_hash:
        _note(notes, "warn", "build_record", f"{RECORD_NAME} is stale (its sha256 differs from the built file); rebuild before a send")
    if elf is not None and record.elf_sha256 is not None and record.elf_sha256 != _hash(elf):
        _note(notes, "warn", "build_record", f"{RECORD_NAME} is stale (its elf_sha256 differs from the ELF)")
    built = elf_build_id(elf) if elf is not None else None
    if built is not None and built != record.build_id:
        _note(notes, "warn", "build_id", "the ELF's build id differs from the record's: a send would be refused; rebuild")


# ---- ELF facts and the proof ----------------------------------------------------------------------------------------------
_READ_SYMBOLS = frozenset({"g_build_id", "g_frame", "mcpprobe_build_id", "mcpprobe_mailbox"})  # the only names init reads from the ELF


def _placed(elf: bytes | None, notes: list[Note]) -> dict[str, ElfSymbol]:
    if elf is None:
        return {}
    try:
        parsed = parse_elf(elf)
    except ElfError:
        _note(notes, "warn", "elf", "the ELF has no readable symbol table (stripped?); no symbol lines")
        return {}
    for name in sorted(parsed.ambiguous & _READ_SYMBOLS):
        _note(notes, "warn", "symbols", f"symbol {name} appears twice with different values; left out")
    return {n: s for n, s in parsed.symbols.items() if s.placed and s.kind == "object"}


def _symbol_line(sym: ElfSymbol, kind: str) -> SymbolLine:
    return SymbolLine(sym.name, sym.value, sym.size, kind)


def _text_symbol(placed: dict[str, ElfSymbol], name: str, notes: list[Note]) -> SymbolLine | None:
    sym = placed.get(name)
    if sym is None:
        return None
    if not 1 <= sym.size <= MAX_BUILD_ID_SYMBOL:
        _note(notes, "warn", name, f"{name} has size {sym.size}, outside 1 to {MAX_BUILD_ID_SYMBOL}; no symbol line")
        return None
    return _symbol_line(sym, f"char[{sym.size}]")


def _frame_symbol(placed: dict[str, ElfSymbol], notes: list[Note]) -> SymbolLine | None:
    sym = placed.get("g_frame")
    if sym is None:
        return None
    if not 1 <= sym.size <= MAX_SYMBOL_SIZE:
        _note(notes, "warn", "g_frame", f"g_frame has size {sym.size}; no symbol line")
        return None
    return _symbol_line(sym, "u32" if sym.size == 4 else "bytes")


def _boot_log_path(text: str) -> str:
    try:
        path = canonical(text)
    except PathError as exc:
        raise InitRefused("boot_log", f"not a usable SD path ({exc}); give one like sdmc:/3ds-mcp/<app>/boot.txt") from exc
    if path.casefold().endswith(IMAGE_EXTENSIONS):
        raise InitRefused("boot_log", "a game image or install file is never a log")
    return path


@dataclass(frozen=True)
class _Proof:
    probe: bool
    probe_boot: str
    logs: tuple[str, ...]
    install_proof: str | None
    build_id_symbol: str
    frame_symbol: str
    symbols: tuple[SymbolLine, ...]


def _proof(placed: dict[str, ElfSymbol], opts: InitOptions, *, is_cia: bool, proc8: str, notes: list[Note]) -> _Proof:
    """The proof, logs and probe rows of plan 2.3 (first match wins), plus the always-written symbol lines."""
    build_line = _text_symbol(placed, "g_build_id", notes)
    frame_line = _frame_symbol(placed, notes)
    probe = is_cia and "mcpprobe_mailbox" in placed
    if not is_cia and "mcpprobe_mailbox" in placed:
        _note(notes, "info", "probe", "the probe folder would be the host title's; no probe line written")
    if probe and not PROBE_PROC8.fullmatch(proc8):
        raise InitRefused("process_name", "the probe folder needs a process name without spaces (letters, digits, _ and - only, 1 to 8)")
    symbols = [line for line in (build_line, frame_line) if line is not None]
    frame_name = frame_line.name if frame_line else ""
    boot_log = _boot_log_path(opts.boot_log) if opts.boot_log is not None else None
    if boot_log is not None:
        if is_cia and build_line is None:
            raise InitRefused("boot_log", "no build id symbol: the ELF has no placed g_build_id for the boot log to be read against")
        _note(notes, "info", "install_proof", f"the install proof reads the boot log {boot_log}")
        return _Proof(probe, "", (boot_log,), "build_id" if is_cia else None, build_line.name if build_line else "", frame_name, tuple(symbols))
    if not is_cia:
        return _Proof(False, "", (), None, "", frame_name, tuple(symbols))
    probe_id = _text_symbol(placed, "mcpprobe_build_id", notes) if probe else None
    if probe_id is not None and build_line is None:
        boot = f"{PROBE_TREE}/{proc8}/boot.txt"
        _note(notes, "info", "install_proof", f"the install proof reads the probe boot file {boot}")
        return _Proof(True, boot, (), "build_id", probe_id.name, frame_name, (*symbols, probe_id))
    _note(notes, "info", "install_proof", "the install proof is the console's title list")
    return _Proof(probe, "", (), "title_list", "", frame_name, tuple(symbols))


# ---- the checks every kind shares -----------------------------------------------------------------------------------------
def _normal_title_id(text: str, where: str) -> str:
    if not _HEX16.fullmatch(text):
        raise InitRefused(where, "a title id is 16 hex digits")
    return text.upper()


def _check_identity(title_id: str, process_name: str) -> None:
    if not title_id.startswith(ORDINARY_APP_TITLE_HIGH):
        raise InitRefused("title_id", f"the title id must be an ordinary application (high half {ORDINARY_APP_TITLE_HIGH})")
    if not 1 <= len(process_name) <= PROCESS_NAME_MAX or any(not 0x20 <= ord(c) < 0x7F for c in process_name):
        raise InitRefused("process_name", f"the process name must be 1 to {PROCESS_NAME_MAX} printable ASCII characters")
    if is_denied(process_name) or is_denied(process_name[:PROCESS_NAME_KERNEL_CHARS]):
        raise InitRefused("process_name", "that process name is on the never-attach list of system processes")
    if process_name[:PROCESS_NAME_KERNEL_CHARS] == TEST_APP_NAME or title_id == TEST_APP_TITLE_ID:
        raise InitRefused("process_name", "init does not write the test app's identity (its title id or its process name)")


def _flag_title_id(opts: InitOptions) -> str | None:
    return _normal_title_id(opts.title_id, "title_id") if opts.title_id is not None else None


def _name8(text: str) -> str:
    return text[:PROCESS_NAME_KERNEL_CHARS].rstrip(" ")


def _check_category(found: Found) -> None:
    if found.rsf is not None and found.rsf.category not in (None, "Application"):
        raise InitRefused("category", "the RSF's TitleInfo.Category is not Application; a link install of that kind is not supported")


def _save_notes(built: int | None, rsf: RsfFacts | None, notes: list[Note]) -> None:
    if built is not None and rsf is not None and rsf.save_size is not None and rsf.save_size != built:
        _note(notes, "warn", "save_size", "the RSF's SaveDataSize differs from the built file's; rebuild")
    if built:
        _note(notes, "warn", "save_size", "a link install needs save size 0 (quickstart-game-saves.md)")


def _title(found: Found) -> str:
    return found.target if found.target and ELF_STEM.fullmatch(found.target) else found.name


# ---- derive ---------------------------------------------------------------------------------------------------------------
def _derive_plugin(found: Found, opts: InitOptions) -> Derived:
    notes = list(found.notes)
    info = found.target_info
    flag_id = _flag_title_id(opts)
    built_id = f"{info.title_id:016X}" if info is not None else None
    if info is None and (flag_id is None or opts.process_name is None):
        raise InitRefused("target", "a plugin target needs --target-cia, or both --title-id and --process-name")
    title_id = built_id or flag_id or ""
    if built_id is not None and flag_id is not None and flag_id != built_id:
        raise InitRefused("title_id", "--title-id differs from the --target-cia's title id")
    process_name = decode_name(info.name_raw) if info is not None else (opts.process_name or "")
    if info is not None and opts.process_name is not None and _name8(opts.process_name) != process_name:
        raise InitRefused("process_name", "--process-name differs from the --target-cia's process name")
    _check_identity(title_id, process_name)
    return Derived(
        name=found.name, kind="plugin-target", title=found.name, title_id=title_id, process_name=process_name, save_size=0, repo=None,
        install_proof="title_list", kill_safe=opts.kill_safe, menu_name="", notes=tuple(notes),
    )  # fmt: skip


def _derive_cia(found: Found, opts: InitOptions) -> Derived:
    notes = list(found.notes)
    info, rsf = found.cia, found.rsf
    assert info is not None
    _check_category(found)
    built_id = f"{info.title_id:016X}"
    _cia_title_checks(found, opts, built_id, notes)
    process_name = decode_name(info.name_raw)
    _cia_name_checks(found, opts, process_name, notes)
    kind = _cia_kind(found, opts, notes)
    _check_identity(built_id, process_name)
    _save_notes(info.save_size, rsf, notes)
    placed = _placed(found.elf, notes)
    proof = _proof(placed, opts, is_cia=True, proc8=process_name[:PROCESS_NAME_KERNEL_CHARS], notes=notes)
    return _build(found, opts, kind, built_id, process_name, info.save_size, proof, found.app_title or (rsf.title if rsf and rsf.title else ""), notes)


def _cia_title_checks(found: Found, opts: InitOptions, built_id: str, notes: list[Note]) -> None:
    rsf = found.rsf
    flag_id = _flag_title_id(opts)
    if flag_id is not None and flag_id != built_id:
        raise InitRefused("title_id", "--title-id differs from the built .cia's title id; rebuild or fix the flag")
    if rsf is None:
        return
    if rsf.unique_id is None:
        _note(notes, "info", "title_id", "the RSF's UniqueId could not be worked out; the built file's title id is used")
    elif title_id_from_unique(rsf.unique_id) != built_id:
        raise InitRefused("title_id", "the .cia was not built from this RSF (its UniqueId gives another title id); rebuild")


def _cia_name_checks(found: Found, opts: InitOptions, built: str, notes: list[Note]) -> None:
    if opts.process_name is not None and _name8(opts.process_name) != built:
        raise InitRefused("process_name", "--process-name differs from the built .cia's name; the built name is the truth")
    sources = (("RSF Title", found.rsf.title if found.rsf else None), ("APP_TITLE", found.app_title))
    for label, value in sources:
        if value and _name8(value) != built:
            shown = "a folder path" if value.startswith("/") else repr(_name8(value))  # never print a CURDIR-made value
            _note(notes, "warn", "process_name", f"{label} says {shown} but the built .cia's name is {built!r}; the built name is used")


def _cia_kind(found: Found, opts: InitOptions, notes: list[Note]) -> Kind:
    info, rsf = found.cia, found.rsf
    assert info is not None
    rsf_core = rsf.core2 if rsf is not None else None
    core = info.core2
    if core is None:
        _note(notes, "warn", "core2", "the build's core-2 bit could not be read; the RSF's CanAccessCore2 is used")
        core = bool(rsf_core)
    elif rsf_core is not None and rsf_core != core:
        _note(notes, "warn", "core2", "RSF and build disagree on core 2: rebuild")
    if rsf is not None:
        for label, built, said in (("CpuSpeed", info.cpu_804, rsf.cpu_804), ("EnableL2Cache", info.l2, rsf.l2)):
            if said is not None and said != built:
                _note(notes, "warn", "core2", f"RSF {label} and the build disagree: rebuild")
    if core and not (info.cpu_804 and info.l2):
        _note(notes, "info", "core2", "core 2 is set but 804 MHz or L2 is clear in the build")
    if opts.kind is None:
        return "two-core" if core else "cia"
    if opts.kind == "two-core" and not core:
        _note(notes, "warn", "kind", "--kind two-core but the build has no core-2 bit")
    if opts.kind == "cia" and core:
        _note(notes, "info", "kind", "the build has the core-2 bit; --kind cia writes a plain app")
    return opts.kind


def _derive_3dsx(found: Found, opts: InitOptions) -> Derived:
    notes = list(found.notes)
    rsf = found.rsf
    _check_category(found)
    flag_id = _flag_title_id(opts)
    rsf_id = title_id_from_unique(rsf.unique_id) if rsf is not None and rsf.unique_id is not None else None
    if flag_id is not None and rsf_id is not None and flag_id != rsf_id:
        raise InitRefused("title_id", "--title-id differs from the RSF's UniqueId")
    title_id = flag_id or rsf_id
    if title_id is None:
        raise InitRefused("title_id", "a .3dsx carries no title id; pass --title-id HEX16 (or build with an RSF UniqueId)")
    stem = found.target or (found.threedsx_path.stem if found.threedsx_path else "")
    process_name = opts.process_name or _name8(stem)
    if not process_name:
        raise InitRefused("process_name", "a .3dsx carries no process name; pass --process-name")
    _check_identity(title_id, process_name)
    _note(notes, "info", "process_name", "a name only: a .3dsx runs inside the loader's host title")
    placed = _placed(found.elf, notes)
    proof = _proof(placed, opts, is_cia=False, proc8=process_name[:PROCESS_NAME_KERNEL_CHARS], notes=notes)
    menu = found.smdh.short_title if found.smdh else ""
    return _build(found, opts, "3dsx", title_id, process_name, 0, proof, menu, notes)


def _build(found: Found, opts: InitOptions, kind: Kind, title_id: str, process_name: str, save_size: int | None, proof: _Proof,
           menu_name: str, notes: list[Note]) -> Derived:
    mk = found.makefile
    elf_id = elf_build_id(found.elf) if found.elf is not None else None
    return Derived(
        name=found.name, kind=kind, title=_title(found), title_id=title_id, process_name=process_name, save_size=save_size,
        repo=found.repo, probe=proof.probe, probe_boot=proof.probe_boot, logs=proof.logs, install_proof=proof.install_proof,
        build_id_symbol=proof.build_id_symbol, frame_symbol=proof.frame_symbol, symbols=proof.symbols, kill_safe=opts.kill_safe,
        binary=found.cia_path or found.threedsx_path, build_id=elf_id or "", menu_name=menu_name,
        has_build_record_target=bool(mk and "build-record" in mk.targets), notes=tuple(notes),
    )  # fmt: skip


def derive(found: Found, opts: InitOptions) -> Derived:
    """Choose every manifest value (built file first) and list the WARN/INFO notes; ``InitRefused`` for anything the schema would refuse."""
    if found.target_info is not None or opts.kind == "plugin-target":
        return _derive_plugin(found, opts)
    if found.cia is not None:
        return _derive_cia(found, opts)
    return _derive_3dsx(found, opts)


__all__ = ["Found", "derive", "find_inputs", "find_repo"]
