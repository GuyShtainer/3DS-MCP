#!/usr/bin/env python3
"""Helper of tools/public_check.sh (R14b g): list files that carry a save or extdata container magic or the kit manifest magic.

Usage: r14_magics.py MODE LIST      MODE is tree (LIST lines: "<path> TAB <path>", read from disk) or anything else
                                    (LIST lines: "<path> TAB <blob sha>", read with git cat-file --batch).
Prints "<path> TAB <ref> TAB <kind>" for each hit and never any file content. Checks: DISA or DIFF at byte 0 or at byte 0x100 (a 3DS save
or extdata container starts with a 0x100-byte CMAC area), and a first line starting with the kit manifest magic.
"""

import subprocess
import sys

CONTAINER = (b"DISA", b"DIFF")
KIT_MAGIC = b"3ds-mcp-kit-manifest 1"
HEAD = 0x104


def kinds(head: bytes) -> list[str]:
    out = []
    if head[:4] in CONTAINER:
        out.append("container magic at byte 0")
    if head[0x100:0x104] in CONTAINER:
        out.append("container magic at byte 0x100")
    if head.startswith(KIT_MAGIC):
        out.append("kit manifest magic")
    return out


def main() -> int:
    mode, listing = sys.argv[1], sys.argv[2]
    rows = [line.rstrip("\n").split("\t") for line in open(listing, encoding="utf-8", errors="surrogateescape") if line.strip()]
    batch = None
    if mode != "tree":
        batch = subprocess.Popen(["git", "cat-file", "--batch"], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    for path, ref in rows:
        if batch is None:
            try:
                with open(path, "rb") as fh:
                    head = fh.read(HEAD)
            except OSError:
                continue
        else:
            batch.stdin.write(ref.encode() + b"\n")
            batch.stdin.flush()
            fields = batch.stdout.readline().split()
            if len(fields) != 3 or fields[1] != b"blob":
                continue
            size = int(fields[2])
            body = batch.stdout.read(size)
            batch.stdout.read(1)
            head = body[:HEAD]
        for kind in kinds(head):
            print(f"{path}\t{ref}\t{kind}")
    if batch is not None:
        batch.stdin.close()
        batch.wait()
    return 0


if __name__ == "__main__":
    sys.exit(main())
