"""What a standing approval may answer yes to (PLAN 3.9 item 6 and the fact table).

Pure code: no file, no clock, no socket. The guard passes ``now``, the latch state and the asking client's token, so
every condition is testable on its own. A request is auto-answered only when :func:`allows` returns ``None``; any
other return is the reason the question is shown to the human as today.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

# One-way things (delete a title, system data, another app's save) are not here and never can be (rule S9).
ALLOWED_CLASSES: frozenset[str] = frozenset({"install_own", "save_own"})

_HEX64 = re.compile(r"[0-9a-fA-F]{64}")
_HEX16 = re.compile(r"[0-9a-fA-F]{16}")
_OK_SLOTS = frozenset({"absent", "owned"})

_TOP_KEYS = frozenset({"class", "manifest_digest", "title_id", "facts"})
_INSTALL_FACTS = frozenset({"cia_title_id", "slot", "save_size", "nocrypto", "seed", "vet", "c10_hits"})
_SAVE_FACTS = frozenset({"paths", "owned", "running"})


@dataclass(frozen=True)
class PinnedEntry:
    """One manifest Guy saw on the guard screen: its digest, title id and the save paths it lists.

    ``saves`` holds only the manifest's ``saves``; the plan's fact rule names saves, optional_saves and backup, so SA-2 flattens
    all three into ``saves`` when it builds the entry."""

    digest: str
    title_id: str
    saves: tuple[str, ...] = ()


@dataclass(frozen=True)
class Standing:
    """The grant, as the guard keeps it in memory (``until`` is a monotonic deadline in seconds)."""

    id: str
    client_token: str
    classes: frozenset[str]
    pinned: tuple[PinnedEntry, ...]
    until: float


@dataclass(frozen=True)
class StandingBlock:
    """The ``standing`` block of a confirm: the class, the pinned identity and the console facts."""

    klass: str
    manifest_digest: str
    title_id: str
    facts: Mapping[str, Any]

    @staticmethod
    def parse(obj: object) -> StandingBlock | None:
        """Return the block, or ``None`` when ``obj`` is not exactly a well-typed block of an allowed class.

        Strict: wrong types, extra or missing keys (top level or facts) and any class outside
        ``ALLOWED_CLASSES`` all give ``None``. The input is never changed.
        """
        if not isinstance(obj, dict) or set(obj) != _TOP_KEYS:
            return None
        klass = obj["class"]
        digest = obj["manifest_digest"]
        title_id = obj["title_id"]
        facts = obj["facts"]
        if not isinstance(klass, str) or klass not in ALLOWED_CLASSES:
            return None
        if not isinstance(digest, str) or not _HEX64.fullmatch(digest):
            return None
        if not isinstance(title_id, str) or not _HEX16.fullmatch(title_id):
            return None
        if not isinstance(facts, dict) or _facts_problem(klass, facts) is not None:
            return None
        return StandingBlock(klass, digest, title_id, dict(facts))


def _is_int(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _facts_problem(klass: str, facts: Mapping[str, Any]) -> str | None:
    """Return ``"bad_facts"`` when the facts of ``klass`` are missing, extra or wrongly typed, else ``None``."""
    if klass == "install_own":
        ok = (
            set(facts) == _INSTALL_FACTS
            and isinstance(facts["cia_title_id"], str)
            and isinstance(facts["slot"], str)
            and _is_int(facts["save_size"])
            and isinstance(facts["nocrypto"], bool)
            and isinstance(facts["seed"], bool)
            and isinstance(facts["vet"], str)
            and _is_int(facts["c10_hits"])
        )
    elif klass == "save_own":
        paths = facts.get("paths")
        ok = (
            set(facts) == _SAVE_FACTS
            and isinstance(paths, (list, tuple))
            and all(isinstance(p, str) for p in paths)
            and isinstance(facts["owned"], bool)
            and isinstance(facts["running"], bool)
        )
    else:
        ok = False
    return None if ok else "bad_facts"


def _install_problem(title_id: str, facts: Mapping[str, Any]) -> str | None:
    if facts["cia_title_id"] != title_id:
        return "cia_title_mismatch"
    if facts["slot"] not in _OK_SLOTS:
        return "slot_not_ours"
    if facts["save_size"] != 0:
        return "save_size"
    if facts["nocrypto"] is not True:
        return "crypto"
    if facts["seed"] is not False:
        return "seed"
    if facts["vet"] != "clean":
        return "vet_not_clean"
    if facts["c10_hits"] != 0:
        return "c10_hits"
    return None


def _save_problem(entry: PinnedEntry, facts: Mapping[str, Any]) -> str | None:
    paths = facts["paths"]
    if not paths or any(path not in entry.saves for path in paths):
        return "path_not_pinned"
    if facts["owned"] is not True:
        return "not_owned"
    if facts["running"] is not False:
        return "running"
    return None


def allows(
    standing: Standing,
    block: StandingBlock,
    *,
    now: float,
    latched: bool,
    client_token: str,
) -> str | None:
    """Return ``None`` when the grant answers yes to ``block``, else a short reason word (the question is shown).

    Checked in order: latch, expiry (``now >= until`` is expired), the asking client, the class (allowed, then
    granted), the pinned digest and title id, and the fact rule of the class. A wrongly typed fact is ``bad_facts``.
    """
    if latched:
        return "latched"
    if not now < standing.until:  # not-less-than, so a NaN on either side is expired
        return "expired"
    if not client_token or client_token != standing.client_token:
        return "wrong_client"
    if block.klass not in ALLOWED_CLASSES:
        return "class_not_allowed"
    if block.klass not in standing.classes:
        return "class_not_granted"
    entries = [e for e in standing.pinned if e.digest == block.manifest_digest]
    if not entries:
        return "digest_not_pinned"
    entry = next((e for e in entries if e.title_id == block.title_id), None)
    if entry is None:
        return "title_id_mismatch"
    if _facts_problem(block.klass, block.facts) is not None:
        return "bad_facts"
    if block.klass == "install_own":
        return _install_problem(block.title_id, block.facts)
    return _save_problem(entry, block.facts)
