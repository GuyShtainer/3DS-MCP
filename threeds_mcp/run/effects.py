"""R15: the one place every effect inside a title is checked, recorded and ended (KIT-PLAN R15, K18's first commit).

An effect is a change the kit makes inside a running title: a breakpoint or watchpoint in a title we did not build (K18), a memory
write, freeze or search (K19), a ``code.ips``, romfs mod or plugin (K11). The ledger holds, per console id and title:

* the effects live now and the clash list (S8): a pair not in ``ALLOWED`` is REFUSED ``effects_clash``;
* the save copies of this run (B3, S4): a write effect needs both ``save`` and ``ext`` recorded, each a copy or ``none``;
* the tags the verdict carries and the audit line of each write (``<run>/effects.jsonl``); an effect ends with its catch;
* the durable live record ``effects-live-<console id>.json`` (S3), so a killed server's open effects show at the next start.

The IP rules built here (IP2, IP8): ``local_file_arg`` refuses a URL-shaped path before anything is read, and nothing in this
module or in ``gdb/breaks.py`` imports a network library (``tests/test_effects_no_fetch.py`` walks both). K20's rows (the
``cheat_run`` switch, ``codes_put`` entries' latch) are parked and not built: an effect the table does not name is an
``effects_clash`` with any other live effect.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from threeds_mcp.config import state_dir
from threeds_mcp.gdb.catchrecord import pid_alive
from threeds_mcp.run.tags import Tag
from threeds_mcp.server.latchfiles import check_console_id
from threeds_mcp.server.results import Reason, Refused

BREAK_ANY, MEM_WRITE, MEM_FREEZE, MEM_SEARCH = "break_any", "mem_write", "mem_freeze", "mem_search"
CODE_IPS, ROMFS_MOD, PLUGIN = "code_ips", "romfs_mod", "plugin"

#: The clash list (revision 1, S8; N3, N6), as unordered pairs. Everything else, two different effects included, is
#: REFUSED ``effects_clash``; an effect asked twice on one title is the same effect and never clashes with itself.
ALLOWED: frozenset[frozenset[str]] = frozenset(frozenset(pair) for pair in (
    (BREAK_ANY, MEM_WRITE), (BREAK_ANY, MEM_FREEZE), (BREAK_ANY, MEM_SEARCH),  # one catch session
    (MEM_WRITE, MEM_FREEZE), (MEM_WRITE, MEM_SEARCH),  # only a freeze and a search starve each other (N3)
    (CODE_IPS, BREAK_ANY), (CODE_IPS, MEM_WRITE), (CODE_IPS, MEM_FREEZE), (CODE_IPS, MEM_SEARCH),  # the patch is applied at load
    (ROMFS_MOD, BREAK_ANY), (ROMFS_MOD, MEM_WRITE), (ROMFS_MOD, MEM_FREEZE), (ROMFS_MOD, MEM_SEARCH),
    (PLUGIN, BREAK_ANY), (PLUGIN, MEM_WRITE), (PLUGIN, MEM_FREEZE), (PLUGIN, MEM_SEARCH),
    (CODE_IPS, ROMFS_MOD), (CODE_IPS, PLUGIN), (ROMFS_MOD, PLUGIN),  # one K11 launch
))  # fmt: skip

KIT_EFFECTS = frozenset({CODE_IPS, ROMFS_MOD, PLUGIN})  # the effects the kit's ``undo`` ends (K11)
SAVE_KINDS = ("save", "ext")
COPY_RESULTS = ("copy", "none")  # what ``n3ds_kit_save`` reports for an archive it copied, or one the title has not got (S2)
LIVE_PREFIX, LIVE_SUFFIX = "effects-live-", ".json"
NO_FETCH = "a local file only; the kit fetches nothing"


def local_file_arg(path: str) -> str:
    """IP2: a path argument of an effect tool is a local file. One that holds ``://`` or starts with ``//`` or a backslash pair is
    REFUSED ``bad_argument`` before anything is read."""
    if "://" in path or path.startswith(("//", "\\\\")):
        raise Refused(Reason.BAD_ARGUMENT, NO_FETCH)
    return path


def sha256_of(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


@dataclass
class _Live:
    effect: str
    alive: Callable[[], bool]


@dataclass(frozen=True)
class StaleEntry:
    """An effect a dead server left open (read from a live record at start)."""

    console_id: str
    kind: str
    title: str


@dataclass
class EffectLedger:
    """Per server run. ``directory`` is the state folder holding the live records (default ``state_dir()``)."""

    directory: Path | None = None
    run_id: str = ""
    _live: dict[tuple[str, str], list[_Live]] = field(default_factory=dict)
    _copies: dict[tuple[str, str], set[str]] = field(default_factory=dict)
    _tags: dict[str, list[str]] = field(default_factory=dict)
    stale: list[StaleEntry] = field(default_factory=list)

    # ---- the clash list -------------------------------------------------------------------------
    def live_effects(self, console_id: str, title: str) -> list[str]:
        """The effects live on this title now (an effect whose ``alive`` says it ended is dropped)."""
        rows = [row for row in self._live.get((console_id, title), []) if row.alive()]
        self._live[(console_id, title)] = rows
        return [row.effect for row in rows]

    def check_clash(self, console_id: str, title: str, effect: str) -> None:
        """REFUSED ``effects_clash`` when ``effect`` may not share the title with a live one (an unlisted pair clashes)."""
        for other in self.live_effects(console_id, title):
            if other != effect and frozenset((other, effect)) not in ALLOWED:
                raise Refused(Reason.EFFECTS_CLASH, f"{effect} and {other} may not run on one title in one run")

    def begin(self, console_id: str, title: str, effect: str, alive: Callable[[], bool] = lambda: True) -> None:
        """Check the clash list and record ``effect`` as live; ``alive`` turns False when it ended by itself (a catch's end)."""
        self.check_clash(console_id, title, effect)
        rows = self._live.setdefault((console_id, title), [])
        if not any(row.effect == effect for row in rows):
            rows.append(_Live(effect, alive))

    def finish(self, console_id: str, title: str, effect: str) -> None:
        self._live[(console_id, title)] = [r for r in self._live.get((console_id, title), []) if r.effect != effect]

    def finish_kit_effects(self, console_id: str) -> list[str]:
        """The kit undid its writes (``undo all``, or the start of its next undoing op): end every K11 effect of the console, plugin,
        romfs mod and ``code.ips``, and close the ``code_ips`` live records. The tag ``code patched`` stays: it describes the run.
        Returns the ``"effect in title"`` rows ended. Local state only."""
        ended: list[str] = []
        for (console, title), rows in list(self._live.items()):
            if console != console_id:
                continue
            gone = [r.effect for r in rows if r.effect in KIT_EFFECTS]
            self._live[(console, title)] = [r for r in rows if r.effect not in KIT_EFFECTS]
            ended += [f"{effect} in {title}" for effect in gone]
            if CODE_IPS in gone:
                with contextlib.suppress(OSError):
                    self.close_entry(console, CODE_IPS, title)
        return ended

    # ---- the save copy (B3, S4) -----------------------------------------------------------------
    def record_save_copy(self, console_id: str, title: str, kind: str, result: str) -> bool:
        """``n3ds_kit_save`` calls this for ``out`` (``kind`` save) and ``ext_out`` (``kind`` ext). Only a ``copy`` or a ``none``
        counts; any other result records nothing. True when recorded."""
        if kind not in SAVE_KINDS:
            raise ValueError(f"unknown save kind {kind!r}")
        if result not in COPY_RESULTS:
            return False
        self._copies.setdefault((console_id, title), set()).add(kind)
        return True

    def has_save_copy(self, console_id: str, title: str) -> bool:
        return self._copies.get((console_id, title), set()) >= set(SAVE_KINDS)

    def require_save_copy(self, console_id: str, title: str) -> None:
        """REFUSED ``mem_no_save_copy`` until both passes are recorded this run, whatever the manifest's ``save_size`` says (B3)."""
        have = self._copies.get((console_id, title), set())
        if not have >= set(SAVE_KINDS):
            missing = " and ".join(f"n3ds_kit_save(op={'out' if k == 'save' else 'ext_out'})" for k in SAVE_KINDS if k not in have)
            raise Refused(Reason.MEM_NO_SAVE_COPY, f"no save copy of this title yet this run: {missing} first")

    # ---- the tag, the audit line -----------------------------------------------------------------
    def tag(self, console_id: str, tag: Tag) -> None:
        tags = self._tags.setdefault(console_id, [])
        if tag.value not in tags:
            tags.append(tag.value)

    def tags(self, console_id: str) -> list[str]:
        return list(self._tags.get(console_id, []))

    def audit(self, run_dir: Path | None, console_id: str, pid: int, name: str, effect: str, target: str, length: int,
              old: bytes | None, new: bytes, result: str) -> dict[str, Any]:
        """One JSON line of ``<run>/effects.jsonl`` (R15): Mac time, console, pid, manifest name, effect, address or file, length,
        SHA-256 of old and new, result. No bytes. Built but not written when there is no run folder."""
        line = {"time": time.time(), "console": console_id, "pid": pid, "name": name, "effect": effect, "target": target,
                "length": length, "old_sha256": None if old is None else sha256_of(old), "new_sha256": sha256_of(new), "result": result}  # fmt: skip
        if run_dir is None:
            return line
        run_dir.mkdir(parents=True, exist_ok=True)
        with open(run_dir / "effects.jsonl", "a", encoding="utf-8") as handle:
            handle.write(json.dumps(line, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
        return line

    # ---- what is still on (R15 "The end", K9b B-R1) --------------------------------------------
    def left_on(self, console_id: str) -> list[str]:
        """The effects live on this console now, each with its title (``"break_any in <title>"``). Local state only: it sends
        nothing, so ``n3ds_run_end`` (a SAFETY tool) can report it. A catch's end, not the run's, is what ends a breakpoint."""
        found: list[str] = []
        for (console, title), _rows in sorted(self._live.items()):
            if console == console_id:
                found += [f"{effect} in {title}" for effect in self.live_effects(console, title)]
        return found

    def clear_run(self, console_id: str) -> None:
        """A new run starts on this console (X11 b): drop its tags and its save copies, so nothing earlier in the server's life
        counts toward the new run. Its live effects stay: they are on the console, not in a run's bookkeeping. Local state
        only, sends nothing."""
        self._tags.pop(console_id, None)
        for key in [k for k in self._copies if k[0] == console_id]:
            del self._copies[key]

    # ---- the live record (S3) --------------------------------------------------------------------
    def _path(self, console_id: str) -> Path:
        return (self.directory or state_dir()) / f"{LIVE_PREFIX}{check_console_id(console_id)}{LIVE_SUFFIX}"

    def _read_entries(self, console_id: str) -> list[dict[str, str]]:
        try:
            data = json.loads(self._path(console_id).read_text(encoding="utf-8"))
            return [dict(e) for e in data["entries"] if data.get("server_pid") == os.getpid()]
        except (OSError, ValueError, KeyError, TypeError):
            return []

    def _write_entries(self, console_id: str, entries: list[dict[str, str]]) -> None:
        path = self._path(console_id)
        if not entries:
            with contextlib.suppress(FileNotFoundError):
                path.unlink()
            return
        temp = path.with_name(path.name + ".tmp")
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(temp, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"server_pid": os.getpid(), "run": self.run_id, "entries": entries}))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp, path)

    def open_entry(self, console_id: str, kind: str, title: str) -> None:
        """Written and fsynced BEFORE the step that makes the effect (a memory write's first ``M``). ``OSError`` means: do not make it."""
        entries = self._read_entries(console_id)
        if {"kind": kind, "title": title} not in entries:
            entries.append({"kind": kind, "title": title})
        self._write_entries(console_id, entries)

    def close_entry(self, console_id: str, kind: str, title: str) -> None:
        """Removed only after the effect's confirmed end."""
        self._write_entries(console_id, [e for e in self._read_entries(console_id) if e != {"kind": kind, "title": title}])

    def recover_at_start(self) -> list[StaleEntry]:
        """Before any tool is served: every record whose server pid is not alive gives its entries (kept in ``stale``); the file is
        removed once read. A memory write gives a note, not a latch; ``codes_put`` entries are K20's to latch (parked)."""
        base = self.directory or state_dir()
        found: list[StaleEntry] = []
        for path in sorted(base.glob(f"{LIVE_PREFIX}*{LIVE_SUFFIX}")) if base.is_dir() else []:
            try:
                data = json.loads(path.read_text(encoding="utf-8"))
                console_id = check_console_id(path.name[len(LIVE_PREFIX) : -len(LIVE_SUFFIX)])
                pid = int(data["server_pid"])
                rows = [(str(e["kind"]), str(e["title"])) for e in data["entries"]]
            except (OSError, ValueError, KeyError, TypeError):
                continue
            if pid != os.getpid() and pid_alive(pid):
                continue
            found += [StaleEntry(console_id, kind, title) for kind, title in rows]
            with contextlib.suppress(OSError):
                path.unlink()
        self.stale.extend(found)
        return found

    def status_section(self) -> dict[str, Any]:
        """What ``n3ds_status`` shows (it only shows; ``recover_at_start`` ran before the first tool)."""
        notes = [f"memory was written in the last run of {s.console_id}; restart the title" for s in self.stale if s.kind == "mem_write"]
        notes += [f"a code patch may still be on {s.title} of {s.console_id}; n3ds_kit_status(undo_all=true) undoes it" for s in self.stale if s.kind == CODE_IPS]
        return {"effects": {"left_by_a_dead_server": len(self.stale), "notes": notes}} if self.stale else {}
