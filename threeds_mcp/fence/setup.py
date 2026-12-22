"""``3ds-mcp setup --claude-code``: print and (on the user's ``y``) write the user-scope hook entry.

The entry (hooks reference, 2026-10-20): ``hooks.PreToolUse`` -> a matcher group
``mcp__.*__n3ds_.*`` (unanchored JS regex because it holds ``.`` and ``*``) -> a ``command`` handler
whose command is the absolute path of the current Python plus ``-P -m threeds_mcp hook pretooluse`` (``-P``: the hook's cwd must not shadow the package),
with ``onFailure: "block"`` (needs Claude Code >= 2.1.295; older versions ignore it, so setup
refuses on them). Stdlib only.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

MIN_CLAUDE = (2, 1, 295)
MATCHER = "mcp__.*__n3ds_.*"
SETTINGS_REL = Path(".claude") / "settings.json"
COMMAND_TAIL = "-P -m threeds_mcp hook pretooluse"
OLD_COMMAND_TAIL = "-m threeds_mcp hook pretooluse"  # entries written before -P; a re-run replaces them
HOOK_TIMEOUT_S = 10  # hooks reference: `timeout` is in seconds (default 600)
VERSION_TIMEOUT_S = 10.0


def hook_command(python: str | None = None) -> str:
    """The hook command line: the absolute Python path (no PATH lookup) plus the module call."""
    return f"{shlex.quote(python or sys.executable)} {COMMAND_TAIL}"


def hook_block(python: str | None = None) -> dict[str, Any]:
    """The exact JSON block to merge into the user settings."""
    handler = {"type": "command", "command": hook_command(python), "timeout": HOOK_TIMEOUT_S,
               "onFailure": "block"}
    return {"hooks": {"PreToolUse": [{"matcher": MATCHER, "hooks": [handler]}]}}


def _is_ours(handler: Any) -> bool:
    return isinstance(handler, dict) and str(handler.get("command", "")).endswith((COMMAND_TAIL, OLD_COMMAND_TAIL))


def hook_entry_present(settings_path: Path) -> bool:
    """True when ``settings_path`` holds one of our hook handlers (False when the file is missing).

    Raises ``ValueError`` on unparsable JSON and ``OSError`` on read errors.
    """
    try:
        data = json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return False
    groups = data.get("hooks", {}).get("PreToolUse", []) if isinstance(data, dict) else []
    return any(
        _is_ours(handler)
        for group in groups if isinstance(group, dict)
        for handler in group.get("hooks", []) if isinstance(handler, dict)
    )


def _load(settings_path: Path) -> Any:
    try:
        return json.loads(settings_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}


def hooks_disabled(settings_path: Path) -> bool:
    """True when the user settings set ``disableAllHooks`` to true."""
    data = _load(settings_path)
    return isinstance(data, dict) and data.get("disableAllHooks") is True


def missing_interpreter(settings_path: Path) -> str:
    """The interpreter path of our hook entry when it no longer exists or is not executable, else ''."""
    data = _load(settings_path)
    groups = data.get("hooks", {}).get("PreToolUse", []) if isinstance(data, dict) else []
    for group in groups:
        for handler in group.get("hooks", []) if isinstance(group, dict) else []:
            if not _is_ours(handler):
                continue
            try:
                first = shlex.split(str(handler.get("command", "")))[0]
            except (ValueError, IndexError):
                return "unparsable command"
            if not (os.path.isfile(first) and os.access(first, os.X_OK)):
                return first
    return ""


def merge_settings(existing: dict[str, Any], python: str | None = None) -> dict[str, Any]:
    """Return ``existing`` plus our hook group; other hooks and keys stay; an old copy of ours is replaced."""
    merged = json.loads(json.dumps(existing))
    hooks = merged.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        raise ValueError("settings 'hooks' is not an object")
    groups = hooks.setdefault("PreToolUse", [])
    if not isinstance(groups, list):
        raise ValueError("settings 'hooks.PreToolUse' is not a list")
    kept = []
    for group in groups:
        if isinstance(group, dict) and isinstance(group.get("hooks"), list):
            rest = [h for h in group["hooks"] if not _is_ours(h)]
            if not rest and len(rest) != len(group["hooks"]):
                continue  # a group that only held our old handler
            group = {**group, "hooks": rest}
        kept.append(group)
    kept.extend(hook_block(python)["hooks"]["PreToolUse"])
    hooks["PreToolUse"] = kept
    return merged


_VERSION_LINE = re.compile(r"^\s*(\d+)\.(\d+)\.(\d+)\s+\(Claude Code\)")
_BARE_VERSION = re.compile(r"^\s*(\d+)\.(\d+)\.(\d+)\s*$")


def parse_version(text: str) -> tuple[int, ...] | None:
    """Parse ``claude --version`` output strictly: the ``X.Y.Z (Claude Code)`` line, else a bare-version line.

    Any other line (an "Update available: 2.1.300" banner, say) is ignored.
    """
    lines = text.splitlines()
    for pattern in (_VERSION_LINE, _BARE_VERSION):
        for line in lines:
            found = pattern.match(line)
            if found:
                return tuple(int(part) for part in found.groups())
    return None


def claude_path() -> str | None:
    """The ``claude`` binary found on PATH, or None."""
    return shutil.which("claude")


def claude_version() -> tuple[int, ...] | None:
    """Return ``claude --version`` as a tuple, or None when ``claude`` is missing or unreadable."""
    exe = claude_path()
    if exe is None:
        return None
    try:
        done = subprocess.run(
            [exe, "--version"], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=VERSION_TIMEOUT_S, check=False, text=True,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    return parse_version(done.stdout)


def _backup_name(path: Path) -> Path:
    """``<name>.bak`` when none exists yet, else ``<name>.bak.<UTC timestamp>`` (never an existing file)."""
    first = path.with_name(path.name + ".bak")
    if not first.exists():
        return first
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    candidate = path.with_name(f"{path.name}.bak.{stamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak.{stamp}-{counter}")
        counter += 1
    return candidate


def _write_settings(link: Path, merged: dict[str, Any]) -> Path:
    """Write ``merged`` to ``link``'s real target (a symlink stays a symlink, the mode is kept)."""
    target = link.resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(target.name + ".tmp")
    tmp.write_text(json.dumps(merged, indent=2) + "\n", encoding="utf-8")
    if target.exists():
        shutil.copymode(target, tmp)
    os.replace(tmp, target)
    return target


def run_setup(
    *,
    home: Path,
    out: TextIO,
    is_tty: bool,
    ask: Callable[[str], str],
    version: Callable[[], tuple[int, ...] | None] | None = None,
    python: str | None = None,
    which_claude: Callable[[], str | None] = claude_path,
) -> int:
    """Run ``setup --claude-code``; return the exit code (0 printed or written, 1 refused, 2 bad settings)."""
    block = hook_block(python)
    found = (version or claude_version)()  # looked up at call time, so a test's monkeypatch of claude_version holds
    print(f"checked claude binary: {which_claude() or 'none on PATH'} "
          "(the VS Code extension may run another one; check its version too)", file=out)
    print(json.dumps(block, indent=2), file=out)
    path = home / SETTINGS_REL
    print(f"\nMerge target (user scope): {path}", file=out)
    if found is None:
        print("not written: the `claude` version could not be read, so it cannot be checked "
              f"as >= {'.'.join(map(str, MIN_CLAUDE))}. Merge the block above by hand.", file=out)
        return 1
    if found < MIN_CLAUDE:
        want = ".".join(map(str, MIN_CLAUDE))
        print(f"refused: claude {'.'.join(map(str, found))} is older than {want}; it ignores onFailure, "
              "so a crashed hook would let sub-agent calls through. Update Claude Code first.", file=out)
        return 1
    if not is_tty:
        print("not a terminal: nothing written. Run this command in a terminal to apply it.", file=out)
        return 0
    try:
        existing: dict[str, Any] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        if not isinstance(existing, dict):
            raise ValueError("settings.json is not a JSON object")
        merged = merge_settings(existing, python)
    except (ValueError, OSError) as exc:
        print(f"refused: cannot merge into {path}: {exc}", file=out)
        return 2
    if ask(f"Write this into {path} (a .bak is kept)? Type y to confirm: ").strip().lower() != "y":
        print("nothing written.", file=out)
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        shutil.copy2(path, _backup_name(path))
    written = _write_settings(path, merged)
    print(f"wrote {written}", file=out)
    return 0
