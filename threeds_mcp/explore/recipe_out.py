"""Write an explore finding's minimal input log as a K7 recipe (B2 plan sections 6 and 7).

The recipe goes to ``<state dir>/recipes/<app>/x<yymmddhhmmss>-<n>-<hex>.toml`` and never into a repo, since it names the app. It runs
``processes``, then ``launch`` under a catch, then the inputs, then one check that proves the finding, and ends with ``catch_end``.
It carries no ``needs`` and no ``reset`` or ``close``. The writer parses its own text with the real schema and hands the parsed
recipe to the caller's plan check; a recipe that does not parse and plan is not saved, and ``RecipeOut.note`` says why.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from threeds_mcp.explore.model import NEUTRAL_TAIL_MS, Action, ExploreLog, action_step
from threeds_mcp.explore.signature import Signature
from threeds_mcp.recipes.schema import MAX_FINALLY, MAX_STEPS, TITLE_MAX, Recipe, RecipeError, parse_recipe
from threeds_mcp.recipes.steps import SEQUENCE_MAX_STEPS
from threeds_mcp.run.evidence import _inside_git_tree
from threeds_mcp.script import SCRIPT_MAX_MS

SLEEP_GAP_MS = 1000  # a gap this long or longer becomes a ``sleep`` step; a shorter one is dropped (each step is its own call)
PACKED = frozenset({"press", "chord", "stick", "cstick"})
CHECKED = frozenset({"fault", "panic", "hang"})  # the kinds a check step can prove
HANG_CHECK = {"seconds": 3, "source": "probe", "expect": "alive"}  # asserts the fixed state: the recipe FAILs while the hang is in
COMMENT_MAX = 300
NAME_TRIES = 5  # a taken name draws a new suffix; only five taken in a row ends the save


@dataclass(frozen=True)
class Finding:
    """What the recipe must prove: its number in the run, its ``kind`` (fault, panic, hang, user_break, exit), the full
    ``signature`` and the ``function`` named in the title (the first frame, or empty)."""

    n: int
    kind: str
    signature: Signature
    function: str = ""
    unconfirmed: bool = False  # saved without a confirming replay: the title and the first comment say so


@dataclass(frozen=True)
class RecipeOut:
    """``recipe`` is ``<app>/<name>`` when the file was saved (at ``path``), else None. ``note`` says why not, or what the saved
    recipe lacks. ``steps`` is the main step count the formula gave (0 when the log never got that far)."""

    recipe: str | None
    path: Path | None
    note: str | None
    steps: int = 0


def printable(value: object, high: int) -> str:
    """``value`` as one line of printable ASCII (anything else becomes ``?``), cut to ``high`` characters."""
    return "".join(c if 0x20 <= ord(c) < 0x7F else "?" for c in str(value)[:high])


def quote(value: object, high: int = 200) -> str:
    """The one TOML string escaper: a basic string of printable ASCII, with only the quote and the backslash escaped."""
    return '"' + printable(value, high).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _literal(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, str):
        return quote(value)
    if isinstance(value, Sequence):
        return "[" + ", ".join(_literal(v) for v in value) + "]"
    if isinstance(value, dict):
        return "{ " + ", ".join(f"{quote(k)} = {_literal(v)}" for k, v in value.items()) + " }"
    raise TypeError(f"no TOML form for {type(value).__name__}")


def _sub_steps(action: Action) -> list[dict[str, Any]]:
    """The ``sequence`` sub-steps that play one packable action; a press or chord ends with a neutral step so two never join."""
    if action.kind in ("press", "chord"):
        return [{"buttons": list(action.args["buttons"]), "ms": action.args["hold_ms"]}, {"buttons": [], "ms": NEUTRAL_TAIL_MS}]
    return [dict(step) for step in action_step(action)["steps"]]


def _total_ms(subs: Sequence[dict[str, Any]]) -> int:
    return sum(sub["ms"] for sub in subs)


def pack(actions: Sequence[Action]) -> list[dict[str, Any]]:
    """The recipe steps for ``actions``: runs of press, chord, stick and cstick join into ``sequence`` steps (at most
    ``SEQUENCE_MAX_STEPS`` sub-steps and ``SCRIPT_MAX_MS`` each); touch and swipe never join; a gap of ``SLEEP_GAP_MS`` or more is a
    ``sleep`` that also ends the run."""
    out: list[dict[str, Any]] = []
    run: list[dict[str, Any]] = []

    def flush() -> None:
        if run:
            out.append({"do": "sequence", "steps": list(run)})
            run.clear()

    for action in actions:
        if action.gap_ms >= SLEEP_GAP_MS:
            flush()
            out.append({"do": "sleep", "seconds": action.gap_ms / 1000})
        if action.kind not in PACKED:
            flush()
            out.append(action_step(action))
            continue
        subs = _sub_steps(action)
        if run and (len(run) + len(subs) > SEQUENCE_MAX_STEPS or _total_ms(run) + _total_ms(subs) > SCRIPT_MAX_MS):
            flush()
        run.extend(subs)
    flush()
    return out


def _step_text(step: dict[str, Any]) -> str:
    return "[[step]]\n" + "".join(f"{key} = {_literal(value)}\n" for key, value in step.items())


def _check_step(kind: str) -> list[dict[str, Any]]:
    if kind == "hang":
        return [{"do": "hang", **HANG_CHECK}]
    return [{"do": "crash_check"}] if kind in CHECKED else []


def _title(finding: Finding) -> str:
    tag = " (unconfirmed)" if finding.unconfirmed else ""
    return printable(f"explore {finding.kind} {finding.function}".strip(), TITLE_MAX - len(tag)) + tag


def render(name: str, manifest: Any, finding: Finding, steps: Sequence[dict[str, Any]]) -> str:
    """The recipe text. Every value goes through ``quote``, so a hostile function name stays inside its string or comment."""
    head = [
        *(["# UNCONFIRMED: the failure was seen once and never replayed"] if finding.unconfirmed else []),
        f"# explore finding {finding.n}, expected signature: {printable(finding.signature, COMMENT_MAX)}",
        "format = 1",
        f"name = {quote(name)}",
        "revision = 1",
        f"title = {quote(_title(finding), TITLE_MAX)}",
        f"app = {quote(manifest.name)}",
        f"title_id = {quote(str(manifest.title_id).upper())}",
        "catch = true",
        "",
        "[build]",
        'expect = "none"',
        "",
    ]
    return "\n".join(head) + "".join(_step_text(s) for s in steps) + "[[finally]]\ndo = \"catch_end\"\n"


def _save(root: Path, app: str, name: str, text: str) -> Path:
    folder = root / "recipes" / app
    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
    if folder.is_symlink():
        raise OSError(f"{folder.name!r} is a link")
    path = folder / f"{name}.toml"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="ascii", newline="\n") as handle:
        handle.write(text)
    return path


def write_recipe(
    log: ExploreLog,
    finding: Finding,
    manifest: Any,
    root: Path,
    *,
    check: Callable[[Recipe], object],
    now: datetime | None = None,
) -> RecipeOut:
    """Save ``log`` (the finding's minimal log) as a recipe under ``root`` (the state dir) and say where.

    ``check`` is the caller's plan self-check: it takes the parsed recipe, plans it against the manifest and the registered tools,
    and raises ``RecipeError`` when it does not plan. Nothing is written unless the text parsed and ``check`` passed. The result
    never raises for a recipe that cannot be saved: ``recipe`` is None and ``note`` says why."""
    root = Path(root)
    if _inside_git_tree(root.resolve()):
        return RecipeOut(None, None, "not saved: the state folder is inside a git work tree")
    steps = [{"do": "processes"}, {"do": "launch", "catch": True}, *pack([s.action for s in log.sent]), *_check_step(finding.kind)]
    if len(steps) > MAX_STEPS or MAX_FINALLY < 1:
        return RecipeOut(None, None, f"too long for a recipe: {len(steps)} steps", len(steps))
    stamp = (now or datetime.now()).strftime("%y%m%d%H%M%S")
    for attempt in range(NAME_TRIES):
        name = f"x{stamp}-{int(finding.n)}-{secrets.token_hex(2)}"
        try:
            text = render(name, manifest, finding, steps)
            recipe = parse_recipe(name, text.encode("ascii"))
            check(recipe)
        except (RecipeError, TypeError, ValueError) as exc:
            return RecipeOut(None, None, f"not saved, the recipe does not plan: {printable(exc, 300)}", len(steps))
        try:
            path = _save(root, manifest.name, name, text)
            break
        except FileExistsError:
            continue  # O_EXCL kept the other recipe; draw another name
        except OSError as exc:
            return RecipeOut(None, None, f"not saved: {printable(exc, 200)}", len(steps))
    else:
        return RecipeOut(None, None, f"not saved: {NAME_TRIES} names in a row already exist", len(steps))
    note = None if finding.kind in CHECKED else f"saved with no check step: a {finding.kind} finding has nothing a check can prove"
    return RecipeOut(f"{manifest.name}/{name}", path, note, len(steps))
