"""``3ds-mcp init``: the run that joins derive, render, check and write (B1 plan sections 4-7).

Exit codes (never 3, which means UNKNOWN in this CLI): 0 written or dry run and the check passed; 1 an OS error writing the
state folder; 2 refused (the first stderr line starts
``init: refused <field>:``; an input file that cannot be read is refused too); 4 the generated files fail the loader, the parser or the plan check
(an init bug: nothing is written). No printed line holds an absolute folder.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import TextIO

from threeds_mcp.config import ConfigError, read_console_config, state_dir
from threeds_mcp.initcmd.check import check
from threeds_mcp.initcmd.derive import derive, find_inputs, find_repo
from threeds_mcp.initcmd.makefile import MakeVars
from threeds_mcp.initcmd.model import Derived, InitOptions, InitRefused, Note
from threeds_mcp.initcmd.render import render_build_record, render_manifest, render_recipe
from threeds_mcp.initcmd.write import STATE_LABEL, collisions, crowded_note, repo_guard, targets, write_new
from threeds_mcp.manifests.schema import valid_name

EXIT_OK = 0
EXIT_OS_ERROR = 1
EXIT_REFUSED = 2
EXIT_BAD_FILES = 4
_EMPTY_MAKE = MakeVars({}, frozenset(), {}, (), False, frozenset())


def _recipe_dirs() -> tuple[Path, ...]:
    """The ``recipe_dirs`` folders of ``console.toml`` (read only); none when the file is absent or unreadable."""
    try:
        return tuple(Path(item) for item in read_console_config().recipe_dirs)
    except (ConfigError, OSError):
        return ()


def _label(state: Path, path: Path) -> str:
    return f"{STATE_LABEL}/{path.relative_to(state).as_posix()}"


def _print_notes(notes: Sequence[Note], out: TextIO) -> None:
    for note in notes:
        print(f"{note.level.upper()} {note.field}: {note.text}", file=out)


def _elf_note(d: Derived) -> Note | None:
    """Q4: a placed ELF symbol needs the ELF in the state folder; init copies nothing (a copy goes stale)."""
    if not d.symbols:
        return None
    return Note("info", "elf", f"symbol reads need the ELF at {STATE_LABEL}/elf/{d.title}.elf: copy it there after every build "
                f"(cp <your .elf> \"{STATE_LABEL}/elf/{d.title}.elf\"); a stale one is refused by its build id")  # fmt: skip


def _plan(opts: InitOptions, state: Path) -> tuple[Derived, MakeVars, list[Note]]:
    found = find_inputs(opts)
    d = derive(found, opts)
    if not valid_name(d.name):
        raise InitRefused("name", f"{d.name!r} is not a valid manifest name; pass --name")
    notes = list(d.notes)
    for extra in (_elf_note(d), crowded_note(state)):
        if extra is not None:
            notes.append(extra)
    own_repo = find_repo(Path(opts.project)) if d.repo is None else None  # a plugin target: a walk only, no file is read
    guard = repo_guard(state, d, (own_repo,))
    if guard == "refuse":
        raise InitRefused("state-dir", "the state folder lies inside the project's repo or this server's checkout; use another --state-dir")
    if guard == "warn":
        notes.append(Note("warn", "state-dir", "the state folder lies inside a git tree; keep it out of git: its manifests hold title ids"))
    clashes = collisions(state, d, _recipe_dirs())
    if clashes:
        raise InitRefused("collision", "; ".join(clashes))
    return d, found.makefile or _EMPTY_MAKE, notes


def _dry_run(d: Derived, manifest: str, recipe: tuple[str, str] | None, files: dict[str, Path], state: Path, out: TextIO) -> None:
    print(f"--- {_label(state, files['manifest'])} (dry run; nothing is written)", file=out)
    print(manifest, file=out)
    if recipe is not None and "recipe" in files:
        print(f"--- {_label(state, files['recipe'])}", file=out)
        print(recipe[1], file=out)


def _run(opts: InitOptions, out: TextIO, err: TextIO) -> int:
    state = Path(opts.state_dir) if opts.state_dir is not None else state_dir()
    try:
        d, mk, notes = _plan(opts, state)
    except InitRefused as exc:
        print(f"init: refused {exc.field}: {exc.text}", file=err)
        return EXIT_REFUSED
    recipe = render_recipe(d)
    manifest = render_manifest(d, shown=False)
    result = check(d, manifest, recipe)
    if not result.ok:
        print("init: the generated files failed the check (an init bug; nothing written):", file=err)
        for line in result.lines:
            print(f"init: {line}", file=err)
        return EXIT_BAD_FILES
    files = targets(state, d, recipe[0] if recipe is not None else None)
    _print_notes(notes, out)
    for line in result.lines:
        print(line, file=out)
    if opts.dry_run:
        taken = [path for path in files.values() if os.path.lexists(path)]  # the real run refuses these (exit 2): predict it
        if taken:
            print(f"init: refused target: {_label(state, taken[0])} already exists; init never overwrites (move or delete it, then run again)", file=err)
            return EXIT_REFUSED
        _dry_run(d, render_manifest(d, shown=True), recipe, files, state, out)
        return EXIT_OK
    texts = {files["manifest"]: manifest}
    if recipe is not None:
        texts[files["recipe"]] = recipe[1]
    if "build_record" in files:
        texts[files["build_record"]] = render_build_record(d, mk)
    try:
        written = write_new(texts, state)
    except InitRefused as exc:
        print(f"init: refused {exc.field}: {exc.text}", file=err)
        return EXIT_REFUSED
    for path in written:
        print(f"wrote {_label(state, path)}", file=out)
    print(f"next: n3ds_manifest_accept {d.name}" + (f"; n3ds_recipe_check {d.name}/{recipe[0]}" if recipe is not None else ""), file=out)
    if "build_record" in files:
        print(f"INFO build-record: your Makefile has no build-record target; paste {_label(state, files['build_record'])}", file=out)
    return EXIT_OK


def run_init(opts: InitOptions, out: TextIO, err: TextIO) -> int:
    """Run ``3ds-mcp init``: derive, render, check, then write (or print, with ``opts.dry_run``). Returns the exit code
    (0, 1, 2 or 4, see the module text); an ``OSError`` is caught here and printed without its file name."""
    try:
        return _run(opts, out, err)
    except OSError as exc:
        print(f"init: could not read or write: {exc.strerror or type(exc).__name__}", file=err)
        return EXIT_OS_ERROR
