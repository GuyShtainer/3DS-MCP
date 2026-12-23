"""The proof fields of a build's manifest: ``source_commit``, ``tree_clean`` and ``link_tests`` (AUTO-UPDATE-PLAN 6.1, AU4d step 3).

The build itself runs on the PC, where no ``.git`` is shipped, so the Mac makes these fields: ``build.sh fetch`` writes the
``STAMP_HEAD``, ``STAMP_CLEAN`` and ``STAMP_TREE`` lines into the fetch stamp, and ``build.sh`` (the PC step) calls ``before`` and then
``stamp`` around the PC run. A manifest says ``tree_clean: yes`` only when the checkout was clean and on main before the fetch's copy
and before and after the PC run, HEAD never moved, and the patched upstream tree that is compiled is byte for byte the one the fetch
stamped (a clean working tree alone proves nothing: the fetch copies ``rosalina-mcp/src`` into ``.upstream`` and that copy is shipped).

Commands (``python -m threeds_mcp.rosalina.provenance``):
  fetch-head --repo DIR                    print ``STAMP_HEAD=`` and ``STAMP_CLEAN=`` lines (the check made before the copy)
  fingerprint UPSTREAM                     print the SHA-256 of the patched upstream tree (the ``STAMP_TREE`` value)
  before OUT --repo DIR --upstream UP      write HEAD, clean, on-main and the fingerprint into the JSON file OUT
  stamp MANIFEST BEFORE --link-tests ran|skipped --repo DIR --upstream UP --fetch-stamp FILE
                                           read it all again and add the three fields to MANIFEST; every other field stays

This is not ``cxi.py``, ``blz.py`` or ``repack.py``: those enter the frozen key of a packed build, and a change there would need a new first install.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

CHECKED = ("rosalina-mcp", "threeds_mcp", "tests/link")  # the folders whose files must all be committed
SKIPPED_DIRS = frozenset({"build", ".git"})  # not part of what is compiled: build output and git's own folder
LINK_TESTS = ("ran", "skipped")


@dataclass(frozen=True)
class Snapshot:
    """What one look at the checkout (and, when asked, the upstream tree) saw."""

    head: str  # "" when git could not say
    clean: bool  # nothing changed or untracked (ignored files do not count) under CHECKED
    on_main: bool  # HEAD is main or an ancestor of it
    tree: str  # fingerprint of the upstream tree, "" when none was asked for

    def sound(self) -> bool:
        """True when the checkout is committed, on main, and has a HEAD."""
        return bool(self.head) and self.clean and self.on_main


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], cwd=repo, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)


def fingerprint(upstream: Path) -> str:
    """SHA-256 over the sorted files (relative path, then content) of ``UPSTREAM/sysmodules``, without ``build`` and ``.git`` folders.

    Each path and each content is length-led, so no two different trees give the same byte stream. Raises ``FileNotFoundError``
    when the folder is missing: a build that cannot be fingerprinted must not be stamped clean.
    """
    base = upstream / "sysmodules"
    if not base.is_dir():
        raise FileNotFoundError(f"no {base}")
    files: list[Path] = []
    for folder, dirs, names in os.walk(base):
        dirs[:] = sorted(d for d in dirs if d not in SKIPPED_DIRS)
        files.extend(Path(folder, name) for name in names)
    digest = hashlib.sha256()
    for path in sorted(files, key=lambda p: p.relative_to(base).as_posix()):
        rel = path.relative_to(base).as_posix().encode()
        data = path.read_bytes()
        digest.update(f"{len(rel)}\0".encode() + rel + f"\0{len(data)}\0".encode() + data)
    return digest.hexdigest()


def snapshot(repo: Path, upstream: Path | None = None) -> Snapshot:
    """Read HEAD, the cleanliness of ``CHECKED``, the main test, and (with ``upstream``) the fingerprint."""
    head = _git(repo, "rev-parse", "HEAD")
    head_id = head.stdout.strip() if head.returncode == 0 else ""
    status = _git(repo, "status", "--porcelain", "--", *CHECKED)
    clean = status.returncode == 0 and status.stdout.strip() == ""
    on_main = bool(head_id) and _git(repo, "merge-base", "--is-ancestor", "HEAD", "main").returncode == 0
    return Snapshot(head_id, clean, on_main, fingerprint(upstream) if upstream is not None else "")


def read_stamp(path: Path) -> dict[str, str]:
    """The ``NAME=value`` lines of a fetch stamp; a missing file reads as empty."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    pairs = (line.partition("=") for line in text.splitlines())
    return {name: value for name, sep, value in pairs if sep}


def write_before(out: Path, repo: Path, upstream: Path) -> Snapshot:
    """Take a snapshot and write it to ``out`` (the file ``stamp`` reads back)."""
    snap = snapshot(repo, upstream)
    out.write_text(json.dumps({"head": snap.head, "clean": snap.clean, "on_main": snap.on_main, "tree": snap.tree}, sort_keys=True) + "\n",
                   encoding="utf-8")
    return snap


def read_before(path: Path) -> Snapshot:
    """The snapshot ``write_before`` wrote; a damaged or missing file raises (a build without it cannot be stamped)."""
    data = json.loads(path.read_text(encoding="utf-8"))
    return Snapshot(str(data["head"]), data["clean"] is True, data["on_main"] is True, str(data["tree"]))


def judge(before: Snapshot, after: Snapshot, stamp: dict[str, str]) -> bool:
    """True only when every look agrees: committed and on main twice, one HEAD, the fetch's three lines, one upstream tree."""
    head = before.head
    return (before.sound() and after.sound() and after.head == head and stamp.get("STAMP_HEAD") == head
            and stamp.get("STAMP_CLEAN") == "yes" and bool(before.tree) and before.tree == after.tree
            and stamp.get("STAMP_TREE") == before.tree)


def stamp_manifest(manifest: Path, before_file: Path, link_tests: str, repo: Path, upstream: Path, fetch_stamp: Path) -> bool:
    """Add ``source_commit``, ``tree_clean`` and ``link_tests`` to ``manifest`` (temp file, then ``os.replace``); True when clean.

    Reads HEAD, the checkout and the upstream tree again now. Any field already there is replaced; no other field changes.
    """
    if link_tests not in LINK_TESTS:
        raise ValueError(f"link_tests is {link_tests!r}, not one of {LINK_TESTS}")
    content = json.loads(manifest.read_text(encoding="utf-8"))
    before = read_before(before_file)
    after = snapshot(repo, upstream)
    clean = judge(before, after, read_stamp(fetch_stamp))
    content["source_commit"] = after.head
    content["tree_clean"] = "yes" if clean else "no"
    content["link_tests"] = link_tests
    fd, temp = tempfile.mkstemp(prefix=manifest.name + ".", suffix=".tmp", dir=manifest.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(content, indent=2, sort_keys=True) + "\n")
        os.replace(temp, manifest)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return clean


def main(argv: list[str] | None = None) -> int:
    """Command line; exit 0 on success, 2 on a missing or damaged input (never a quiet pass)."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    sub = ap.add_subparsers(dest="command", required=True)
    p_head = sub.add_parser("fetch-head", help="print STAMP_HEAD and STAMP_CLEAN lines")
    p_head.add_argument("--repo", type=Path, required=True)
    p_fp = sub.add_parser("fingerprint", help="print the upstream tree's fingerprint")
    p_fp.add_argument("upstream", type=Path)
    p_before = sub.add_parser("before", help="write the pre-build snapshot")
    p_before.add_argument("out", type=Path)
    p_stamp = sub.add_parser("stamp", help="add the proof fields to a manifest")
    p_stamp.add_argument("manifest", type=Path)
    p_stamp.add_argument("before", type=Path)
    p_stamp.add_argument("--link-tests", choices=LINK_TESTS, required=True)
    p_stamp.add_argument("--fetch-stamp", type=Path, required=True)
    for p in (p_before, p_stamp):
        p.add_argument("--repo", type=Path, required=True)
        p.add_argument("--upstream", type=Path, required=True)
    args = ap.parse_args(argv)
    try:
        if args.command == "fetch-head":
            snap = snapshot(args.repo)
            print(f"STAMP_HEAD={snap.head}\nSTAMP_CLEAN={'yes' if snap.sound() else 'no'}")
        elif args.command == "fingerprint":
            print(fingerprint(args.upstream))
        elif args.command == "before":
            write_before(args.out, args.repo, args.upstream)
        else:
            clean = stamp_manifest(args.manifest, args.before, args.link_tests, args.repo, args.upstream, args.fetch_stamp)
            print(f"provenance: tree_clean={'yes' if clean else 'no'}, link_tests={args.link_tests}")
    except (OSError, ValueError, KeyError) as exc:
        print(f"provenance: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
