"""Privacy scrub for everything ``3ds-mcp run`` writes out (B4 plan section 4.2).

A recipe that is not from the repo carries no free text at all: only its verdict, a ``Reason`` code and a step index.
No outcome carries a free-text ``reason`` or ``cause``: both are checked against closed sets.
A repo recipe's text is scrubbed in a fixed order: known strings, paths, MACs, addresses, title ids, then the user's
home and login (``run/redact.py``)."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import replace
from typing import Any

from threeds_mcp.run.redact import Scrubber
from threeds_mcp.runcli.codes import Outcome
from threeds_mcp.server.results import Reason

BUILD_CHARS = 12
TEXT_LIMIT = 300
REPO_SOURCE = "repo"
REASON_CODES = frozenset(reason.value for reason in Reason)
CAUSES = frozenset({"emulator", "lease", "plan", "build", "host", "busy", "stopped", "output", "no results", "no verdict", "unknown",
                    "start", "end", "claudecode", "tty", "console", "lock", "pin", "run_open", "guard", "latch", "lease_other",
                    "calibration", "lease_cap", "bind", "lease_short", "interrupted"})  # fmt: skip
_PATH = re.compile(r"(?<![\w.:/\\-])(?:/(?=[^\s/])|[A-Za-z]:[\\/])[^\s'\"<>|;,)\]]*[\w.\-]")
_MAC = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}([:-]))(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
_MAC_BARE = re.compile(r"(?i)(\bmac\b[^0-9A-Fa-f\n]{0,4})[0-9A-Fa-f]{12}(?![0-9A-Fa-f])")
_IPV4 = re.compile(r"(?<![A-Za-z0-9.])(?:\d{1,3}\.){3}\d{1,3}(?![A-Za-z0-9.]*[A-Za-z0-9])")
_IPV6 = re.compile(r"(?<![\w:])(?=[0-9A-Fa-f:]*(?:::|[A-Fa-f]))(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
_WORD = "A-Za-z0-9"
_TITLE_ID = re.compile(r"(?<![0-9A-Za-z])(?:0[xX])?[0-9A-Fa-f]{16}(?![0-9A-Za-z])")


class Scrub:
    """Scrubs text and outcomes for one run. ``known`` lists the strings of every local recipe in the listing."""

    def __init__(self, host: str, console_id: str, known: Iterable[str]) -> None:
        self._tags = self._tag_map([(host, "[an address]"), (console_id, "[the console]")] + [(name, "[local]") for name in known])
        self._own = self._tag_map([(host, "[an address]"), (console_id, "[the console]")])  # m-c: replaced also when known=False
        # Whole tokens only (M2): a known string inside a longer word (``emulator_unavailable`` is a reason code, a repo
        # label, a run name) is not that string. ``_`` and ``-`` are not word characters here, so ``<slug>-x`` and ``x_<slug>`` match.
        self._known = self._pattern(self._tags)
        self._own_pattern = self._pattern(self._own)
        self._identity = Scrubber()

    @staticmethod
    def _tag_map(pairs: Iterable[tuple[str, str]]) -> dict[str, str]:
        return {s: tag for s, tag in sorted(pairs, key=lambda pair: len(pair[0])) if s}

    @staticmethod
    def _pattern(tags: Mapping[str, str]) -> re.Pattern[str] | None:
        if not tags:
            return None
        return re.compile(f"(?<![{_WORD}])(?:" + "|".join(re.escape(s) for s in sorted(tags, key=len, reverse=True)) + f")(?![{_WORD}])")

    def text(self, value: str, *, known: bool = True) -> str:
        """Return ``value`` with every private kind of string replaced by its tag, cut to a fixed length. ``known=False``
        skips the local names only, never the host or console id (for public names that must stay as they are: repo labels and run names)."""
        out = value
        if known and self._known is not None:
            out = self._known.sub(lambda m: self._tags[m.group(0)], out)
        elif self._own_pattern is not None:  # the host and the console id go always; only the local names are skipped
            out = self._own_pattern.sub(lambda m: self._own[m.group(0)], out)
        out = _PATH.sub("[a path]", out)
        out = _MAC.sub("[a MAC]", out)
        out = _MAC_BARE.sub(r"\1[a MAC]", out)
        out = _IPV4.sub("[an address]", out)
        out = _IPV6.sub("[an address]", out)
        out = _TITLE_ID.sub("[a title id]", out)
        return self._identity.text(out)[:TEXT_LIMIT]

    def outcome(self, outcome: Outcome) -> Outcome:
        """Return the outcome as it may leave the process: no private key or folder, a short build, and no free text.
        ``reason`` and ``cause`` come from closed sets (m10); only a repo recipe keeps a scrubbed ``detail``. Labels, run
        names and skipped step ids of a repo recipe are public and never go through the known-strings pass."""
        repo = outcome.source == REPO_SOURCE
        common = {"key": "", "run_private": "", "build": self.text(outcome.build[:BUILD_CHARS], known=False),
                  "label": self.text(outcome.label, known=not repo), "run_public": self.text(outcome.run_public, known=not repo),
                  "diff": _counts(outcome.diff),
                  "reason": outcome.reason if outcome.reason in REASON_CODES else "",
                  "cause": outcome.cause if outcome.cause in CAUSES else "",
                  "detail": self.text(outcome.detail) if repo else "",
                  "skipped": tuple(self.text(step, known=False) for step in outcome.skipped) if repo else ()}  # fmt: skip
        return replace(outcome, **common)


def _counts(diff: Mapping[str, Any] | None) -> dict[str, int] | None:
    """Keep only the whole-number entries of a diff: counts say how much differs, never what."""
    if diff is None:
        return None
    return {str(k): v for k, v in diff.items() if isinstance(v, int) and not isinstance(v, bool)}
