"""Privacy scrub for everything ``3ds-mcp run`` writes out (B4 plan section 4.2).

A recipe that is not from the repo carries no free text at all: only its verdict, a ``Reason`` code and a step index.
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
_REASON_CODES = frozenset(reason.value for reason in Reason)
_PATH = re.compile(r"(?<![\w.:/\\-])(?:/(?=[^\s/])|[A-Za-z]:[\\/])[^\s'\"<>|;,)\]]*[\w.\-]")
_MAC = re.compile(r"(?<![0-9A-Fa-f:-])(?:[0-9A-Fa-f]{2}([:-]))(?:[0-9A-Fa-f]{2}\1){4}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:-])")
_IPV4 = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.]*\w)")
_IPV6 = re.compile(r"(?<![\w:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![\w:])")
_TITLE_ID = re.compile(r"(?<![0-9A-Za-z])(?:0[xX])?[0-9A-Fa-f]{16}(?![0-9A-Za-z])")


class Scrub:
    """Scrubs text and outcomes for one run. ``known`` lists the strings of every local recipe in the listing."""

    def __init__(self, host: str, console_id: str, known: Iterable[str]) -> None:
        pairs = [(host, "[an address]"), (console_id, "[the console]")]
        pairs += [(name, "[local]") for name in known]
        self._known = sorted(((s, tag) for s, tag in pairs if s), key=lambda pair: len(pair[0]), reverse=True)
        self._identity = Scrubber()

    def text(self, value: str) -> str:
        """Return ``value`` with every private kind of string replaced by its tag, cut to a fixed length."""
        out = value
        for needle, tag in self._known:
            out = out.replace(needle, tag)
        out = _PATH.sub("[a path]", out)
        out = _MAC.sub("[a MAC]", out)
        out = _IPV4.sub("[an address]", out)
        out = _IPV6.sub("[an address]", out)
        out = _TITLE_ID.sub("[a title id]", out)
        return self._identity.text(out)[:TEXT_LIMIT]

    def outcome(self, outcome: Outcome) -> Outcome:
        """Return the outcome as it may leave the process: no private key or folder, a short build, no free text for
        a recipe that is not from the repo."""
        build = self.text(outcome.build[:BUILD_CHARS])
        common = {"key": "", "run_private": "", "build": build, "label": self.text(outcome.label),
                  "run_public": self.text(outcome.run_public), "diff": _counts(outcome.diff)}  # fmt: skip
        if outcome.source == REPO_SOURCE:
            text = {"reason": self.text(outcome.reason), "cause": self.text(outcome.cause),
                    "skipped": tuple(self.text(step) for step in outcome.skipped)}  # fmt: skip
        else:
            text = {"reason": outcome.reason if outcome.reason in _REASON_CODES else "", "cause": "", "skipped": ()}
        return replace(outcome, **common, **text)


def _counts(diff: Mapping[str, Any] | None) -> dict[str, int] | None:
    """Keep only the whole-number entries of a diff: counts say how much differs, never what."""
    if diff is None:
        return None
    return {str(k): v for k, v in diff.items() if isinstance(v, int) and not isinstance(v, bool)}
