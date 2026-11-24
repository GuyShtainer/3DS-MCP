#!/usr/bin/env python3
"""R14 (f): a tracked recipe with a step of a rev3 kind must name an owned title.

Usage: python3 -I tools/r14_recipes.py <repo root> <kinds file>

<kinds file> holds one step kind per line ("#" comments; a trailing "*" is a prefix, e.g. "mem_*").
While it is empty every recipe passes. A recipe (recipes/**/*.toml, never recipes/local/) with a step
whose kind is listed resolves its app through the tracked manifest recipes/<app>/app.toml; the manifest's
title_id must be in <repo root>/tools/own_title_ids.txt, else the recipe fails (no manifest fails too).
Prints "<path>: <reason>" per failure (never a file's content); exit 0 = all fine, 1 = failures, 2 = usage.
"""
import re
import sys
import tomllib
from pathlib import Path

ID = re.compile(r"[0-9A-Fa-f]{16}")


def read_lines(p):
    try:
        text = Path(p).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def own_ids(root):
    ids = set()
    for line in read_lines(root / "tools" / "own_title_ids.txt"):
        m = ID.match(line)
        if m:
            ids.add(m.group(0).upper())
    return ids


def is_rev3(kind, kinds):
    for k in kinds:
        if k.endswith("*") and kind.startswith(k[:-1]) or kind == k:
            return True
    return False


def check(root, kinds_file):
    kinds = read_lines(kinds_file)
    if not kinds:
        return []
    own = own_ids(root)
    bad = []
    for path in sorted((root / "recipes").rglob("*.toml")) if (root / "recipes").is_dir() else []:
        rel = path.relative_to(root).as_posix()
        if rel.startswith("recipes/local/"):
            continue
        try:
            data = tomllib.loads(path.read_text(encoding="utf-8", errors="replace"))
        except (tomllib.TOMLDecodeError, OSError):
            bad.append(f"{rel}: not parseable, so its steps cannot be checked")
            continue
        steps = data.get("step") or data.get("steps") or []
        if not isinstance(steps, list):
            continue
        kind_steps = [s for s in steps if isinstance(s, dict)
                      and isinstance(s.get("kind", s.get("op")), str) and is_rev3(s.get("kind", s.get("op")), kinds)]
        if not kind_steps:
            continue
        app = data.get("app") or next((s["app"] for s in kind_steps if isinstance(s.get("app"), str)), None)
        if not isinstance(app, str) or not re.fullmatch(r"[A-Za-z0-9_.-]+", app):
            bad.append(f"{rel}: a rev3 step but no usable app name (keep it in recipes/local/)")
            continue
        manifest = root / "recipes" / app / "app.toml"
        try:
            tid = tomllib.loads(manifest.read_text(encoding="utf-8", errors="replace")).get("title_id", "")
        except (tomllib.TOMLDecodeError, OSError):
            bad.append(f"{rel}: its app has no tracked manifest (keep it in recipes/local/)")
            continue
        if not (isinstance(tid, str) and tid.upper() in own):
            bad.append(f"{rel}: a rev3 step for a title not in tools/own_title_ids.txt (keep it in recipes/local/)")
    return bad


def main(argv):
    if len(argv) != 3:
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    bad = check(Path(argv[1]).resolve(), argv[2])
    for line in bad:
        print(line)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
