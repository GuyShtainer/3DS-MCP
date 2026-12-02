"""The pure parts of a recipe's evidence (PLAN 5.10): hashing, shortening, the summary's first line and its markdown.

Nothing here touches the disk or the console. The runner writes every file through ``run.evidence.write_evidence`` (the run
folder's one private-write path); this module only builds the bytes and text. ``jsonl_line`` and ``json_bytes`` give the
canonical encoding, ``clean`` redacts through ``run.redact`` first, so a record holds no console address.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from typing import Any

from threeds_mcp.run import redact

FOLDER = "recipe"
HEADER = "header.json"
STEPS = "steps.jsonl"
SUMMARY_JSON = "summary.json"
SUMMARY_MD = "summary.md"
RECIPE_SHA = "recipe.sha256"
SOAK_PASSES = "soak-passes.jsonl"  # K23: one line per [[repeat]] pass
SOAK_SUMMARY = "soak-summary.json"  # K23: n3ds_soak_summary writes it
STR_MAX = 512
LIST_MAX = 40
DEPTH_MAX = 5


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def shorten(value: Any, depth: int = 0) -> Any:
    """Cut long strings and lists (the transcript's ``redact`` does the same for a line); keeps the shape."""
    if depth >= DEPTH_MAX:
        return "..." if isinstance(value, (dict, list, tuple)) else value
    if isinstance(value, str):
        return value if len(value) <= STR_MAX else value[:STR_MAX] + f"...({len(value)} chars)"
    if isinstance(value, Mapping):
        return {str(k): shorten(v, depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        items = [shorten(v, depth + 1) for v in value[:LIST_MAX]]
        if len(value) > LIST_MAX:
            items.append(f"...({len(value) - LIST_MAX} more)")
        return items
    return value


def json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, ensure_ascii=True, separators=(",", ":"), default=str).encode("ascii")



def clean(value: Any, scrub: Callable[[str], str] | None = None) -> Any:
    """Redacted, scrubbed, shortened, JSON-safe copy of ``value``."""
    return redact.clean(shorten(redact.redact(value)), scrub or redact.Scrubber().text)


def jsonl_line(record: Mapping[str, Any], scrub: Callable[[str], str] | None = None) -> bytes:
    """One cleaned line of ``steps.jsonl`` (the runner appends the bytes to its running buffer)."""
    return json_bytes(clean(record, scrub)) + b"\n"


def first_line(verdict: str, reason: str, build_id: str | None, proven_by: str | None) -> str:
    """The summary's first line (PLAN 5.10, 5.9): the verdict first, so it always agrees with the end line.

    ``PASS - build X (proven by S)``; ``PASS (build not identified)`` when the recipe has no build id; for FAIL and UNPROVEN
    the reason follows the verdict."""
    build = f"build {build_id} (proven by {proven_by})" if build_id else "build not identified"
    if verdict == "PASS":
        return f"PASS - {build}" if build_id else "PASS (build not identified)"
    return f"{verdict} ({reason}) - {build}"


def render_markdown(summary: Mapping[str, Any]) -> str:
    """``summary.md`` from the summary dict (its ``first_line`` first)."""
    out = [str(summary.get("first_line", "")), ""]
    out.append(f"recipe: {summary.get('recipe', '')} (revision {summary.get('revision', '')}, sha256 {summary.get('recipe_sha256', '')})")
    out.append(f"verdict: {summary.get('verdict', '')}; why: {summary.get('why', '')}")
    counts = summary.get("counts", {})
    out.append("steps: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items())))
    for key, label in (
        ("windows", "timed windows"), ("not_checked", "not checked"), ("weak", "weak"), ("taint", "taint"),
        ("lost_records", "lost step records"), ("flag_changes", "flags that differ from the previous run"),
        ("skipped", "skipped finally steps"), ("observations", "build observations"),
    ):
        value = summary.get(key)
        if value:
            out.append(f"{label}: {json.dumps(value, sort_keys=True, default=str)}")
    integrity = summary.get("integrity")
    if integrity is not None:
        out.append(f"transcript integrity: {json.dumps(integrity, sort_keys=True, default=str)}")
    return "\n".join(out)
