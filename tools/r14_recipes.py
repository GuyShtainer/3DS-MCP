#!/usr/bin/env python3
"""R14 (d) and (f) of tools/public_check.sh: game data in tracked TOML files.

Usage (stdlib only, run with `python3 -I`):
  r14_recipes.py --symbols <own ids file> <list file>
  r14_recipes.py --recipes <kinds file> <own ids file> <list file>

<list file>: one "<repo path><TAB><content file>" per line; the shell builds it from the files git sees
(tracked, or untracked and not ignored), so ignored files are never listed and tracked ones always are.
<own ids file>: one 16-hex title id per line. <kinds file>: one rev3 step kind per line ("#" comments, a trailing
"*" is a prefix such as "mem_*"). An empty kinds file fails closed: --recipes then reports one line and exits 1
(public_check.sh itself skips (f) until the file lists a kind).

--symbols (d): a *.toml whose parsed top level has a "symbol" key (dotted keys, a quoted key and an inline table all
parse to it) is a memory map; it needs a title_id, and every title_id in it must be in the own ids file.
--recipes (f): a recipes/**/*.toml in which any "do", "kind" or "op" value anywhere in the document (any table or
array, so [[step]], [[finally]], [step.x] and nesting are all walked) names a listed kind is a rev3 recipe. It needs
a header "app" whose tracked manifest recipes/<app>/app.toml has an own title_id, a header "title_id" (when present)
that is own, and every "app" string anywhere resolving to an owned manifest. An unknown shape fails, never passes.
Prints "<path>: <reason>" per failure (never a file's content); exit 0 = fine, 1 = failures, 2 = usage.
"""
import re
import sys

ID = re.compile(r"[0-9A-Fa-f]{16}")
SYM_FALLBACK = re.compile(r"""^\s*\[*\s*["']?symbol["']?\s*[\].=]""", re.M)
TID_FALLBACK = re.compile(r"""^\s*title_id\s*=\s*["']([0-9A-Fa-f]{16})["']""", re.M)
STEP_KEYS = ("do", "kind", "op")

try:
    import tomllib
except ImportError:  # Python before 3.11
    tomllib = None


def read_lines(p):
    try:
        text = open(p, encoding="utf-8", errors="replace").read()
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        line = line.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def own_ids(p):
    return {m.group(0).upper() for m in (ID.match(x) for x in read_lines(p)) if m}


def read_list(p):
    entries = []
    for line in open(p, encoding="utf-8", errors="surrogateescape").read().split("\n"):
        if "\t" in line:
            path, content = line.split("\t", 1)
            entries.append((path, content))
    return entries


def parse(content):
    """(data, text); data is None when the file does not parse (or tomllib is missing)."""
    try:
        text = open(content, encoding="utf-8", errors="replace").read()
    except OSError:
        return None, ""
    if tomllib is None:
        return None, text
    try:
        return tomllib.loads(text), text
    except tomllib.TOMLDecodeError:
        return None, text


def check_symbols(own, entries):
    bad = []
    for path, content in entries:
        if not path.endswith(".toml"):
            continue
        data, text = parse(content)
        if data is None:  # unparsable or no tomllib: the old line patterns
            if not SYM_FALLBACK.search(text):
                continue
            ids = [m.upper() for m in TID_FALLBACK.findall(text)]
        else:
            if "symbol" not in data:
                continue
            tid = data.get("title_id")
            ids = [tid.upper()] if isinstance(tid, str) else []
            for sub in data.values():  # a title_id inside a table counts too
                if isinstance(sub, dict) and isinstance(sub.get("title_id"), str):
                    ids.append(sub["title_id"].upper())
        if not ids or any(i not in own for i in ids):
            bad.append(f"{path}: a manifest with symbols for a title not in tools/own_title_ids.txt (a game's memory map)")
    return bad


def is_rev3(kind, kinds):
    return any(kind.startswith(k[:-1]) if k.endswith("*") else kind == k for k in kinds)


def walk(node, kinds_seen, apps, problems, tids):
    if isinstance(node, dict):
        for key, val in node.items():
            if key in STEP_KEYS:
                vals = val if isinstance(val, list) else [val]
                for v in vals:
                    if isinstance(v, str):
                        kinds_seen.append(v)
                    else:
                        problems.append(f"a {key!r} value that is not a string")
            elif key == "app":
                if isinstance(val, str):
                    apps.append(val)
                else:
                    problems.append("an 'app' value that is not a string")
            elif key == "title_id":
                tids.append(val)
            if isinstance(val, (dict, list)):
                walk(val, kinds_seen, apps, problems, tids)
    elif isinstance(node, list):
        for item in node:
            walk(item, kinds_seen, apps, problems, tids)


def owned_manifest(app, manifests, own):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", app):
        return False
    content = manifests.get(f"recipes/{app}/app.toml")
    if content is None:
        return False
    data, _ = parse(content)
    tid = data.get("title_id") if isinstance(data, dict) else None
    return isinstance(tid, str) and tid.upper() in own


NO_KINDS = "R14 f: the kinds file lists no rev3 kind, so no recipe can be checked (fail closed)"


def check_recipes(kinds, own, entries):
    if not kinds:
        return [NO_KINDS]
    if tomllib is None:
        return ["R14 f needs Python 3.11 or newer (tomllib) to read recipes"]
    manifests = {p: c for p, c in entries}
    bad = []
    for path, content in entries:
        if not (path.startswith("recipes/") and path.endswith(".toml")):
            continue
        data, _ = parse(content)
        if data is None:
            bad.append(f"{path}: not parseable, so its steps cannot be checked")
            continue
        seen, apps, problems, tids = [], [], [], []
        walk(data, seen, apps, problems, tids)
        if problems:
            bad.append(f"{path}: unknown shape ({problems[0]})")
            continue
        if not any(is_rev3(k, kinds) for k in seen):
            continue
        why = None
        header = data.get("app")
        tid = data.get("title_id")
        if not isinstance(header, str) or not owned_manifest(header, manifests, own):
            why = "its header app has no tracked manifest of an owned title"
        elif tid is not None and not (isinstance(tid, str) and tid.upper() in own):
            why = "its header title_id is not in tools/own_title_ids.txt"
        elif any(not (isinstance(t, str) and t.upper() in own) for t in tids):
            why = "a title_id in it (a step's too) is not in tools/own_title_ids.txt"
        elif any(not owned_manifest(a, manifests, own) for a in apps):
            why = "an app named in it has no tracked manifest of an owned title"
        if why:
            bad.append(f"{path}: a rev3 step, but {why} (keep it in recipes/local/)")
    return bad


def main(argv):
    bad = None
    if len(argv) == 4 and argv[1] == "--symbols":
        bad = check_symbols(own_ids(argv[2]), read_list(argv[3]))
    elif len(argv) == 5 and argv[1] == "--recipes":
        bad = check_recipes(read_lines(argv[2]), own_ids(argv[3]), read_list(argv[4]))
    if bad is None:
        print(__doc__.split("\n\n")[0], file=sys.stderr)
        return 2
    for line in bad:
        print(line)
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
