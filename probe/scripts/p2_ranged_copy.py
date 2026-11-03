"""E17 (Phase 2 errata, before E10): ranged-read probe.  Two chunked copies of the local-only app's saves and
backup files (vFile pread at offsets, one transfer per chunk, the app not running).  Pass = the two SHA-1s are
equal AND the length equals the stat size.  The first copy is the rule-9 copy: it stays in the run folder under
indexed names with its SHA-1s recorded; no path or file name is written to the result.
Usage: ``python -m probe.scripts.p2_ranged_copy --manifest NAME`` (a local manifest in the state folder).
"""
from __future__ import annotations

import hashlib

from probe import runenv
from probe.rsp import FileTooLarge
from probe.scripts import _common as c

CHUNK_A = 4096
SIZE_CAP = 8 * 1024 * 1024          # a bigger file is not copied here (it would also take size/1000 round trips)
CHUNK_B = 1000          # a different chunk size and a descending order: the second copy shares no offset pattern
COPIES_DIR = "copies"


def copy_ascending(vfile, path: str, size: int) -> bytes:
    fd = vfile.open(path)
    try:
        out, offset = bytearray(), 0
        while offset < size:
            piece = vfile.pread(fd, min(CHUNK_A, size - offset), offset)
            if not piece:
                break
            out += piece
            offset += len(piece)
        return bytes(out)
    finally:
        vfile.close(fd)


def copy_descending(vfile, path: str, size: int) -> bytes:
    fd = vfile.open(path)
    try:
        pieces: dict[int, bytes] = {}
        for offset in reversed(range(0, size, CHUNK_B)):
            want = min(CHUNK_B, size - offset)
            piece = vfile.pread(fd, want, offset)
            while 0 < len(piece) < want:                    # a capped reply: read the rest of this chunk
                more = vfile.pread(fd, want - len(piece), offset + len(piece))
                if not more:
                    break
                piece += more
            pieces[offset] = piece
        return b"".join(pieces[o] for o in sorted(pieces))
    finally:
        vfile.close(fd)


def run(probe: c.Probe) -> None:
    try:
        manifest = runenv.load_local_manifest(probe.args.manifest)
    except runenv.ConfigError as error:
        raise c.StopProbe(str(error)) from error
    paths = [*manifest.get("saves", []), *manifest.get("backup", [])]
    if not paths:
        raise c.StopProbe("the local manifest lists no saves or backup files")
    client = probe.rsp()
    client.q_supported()
    client.start_no_ack()
    client.enable_extended()
    name = manifest.get("process_name")
    if not name:
        raise c.StopProbe("the local manifest names no process_name: cannot check that the app is closed")
    if any(n == name for _, n in client.processes()):
        raise c.StopProbe("the local-only app is running: close it first (a copy of an open file proves nothing)")
    probe.release(client)
    vclient = probe.vfile_client()
    vfile = vclient.vfile
    target = probe.run_dir / COPIES_DIR
    target.mkdir(parents=True, exist_ok=True)
    rows = []
    for index, path in enumerate(paths, start=1):
        found = vfile.stat(path)
        optional = path in manifest.get("optional_saves", [])
        if not found.exists:
            rows.append({"file": index, "present": False, "optional": optional})
            if not optional:
                probe.note("files", rows)
                raise c.StopProbe(f"file {index} is missing and not optional (SAVE_MISSING)")
            continue
        try:
            size = vfile.file_size(path, limit=SIZE_CAP + 1)  # Luma's stat has no size: a read probe
        except FileTooLarge:  # only a size answer; a transport error propagates to the stop rule
            size = SIZE_CAP + 1
        if size > SIZE_CAP:
            probe.note("files", rows)
            raise c.StopProbe(f"file {index} is larger than the {SIZE_CAP} byte cap; not copied")
        first = copy_ascending(vfile, path, size)
        second = copy_descending(vfile, path, size)
        row = {"file": index, "present": True, "probe_size": size, "len_a": len(first), "len_b": len(second),
               "sha1_a": hashlib.sha1(first).hexdigest(), "sha1_b": hashlib.sha1(second).hexdigest()}
        row["pass"] = row["sha1_a"] == row["sha1_b"] and len(first) == size == len(second)
        (target / f"file-{index:02d}.bin").write_bytes(first)
        rows.append(row)
    probe.note("manifest", probe.args.manifest)
    probe.note("files", rows)
    probe.note("all_pass", all(r.get("pass") for r in rows if r["present"]))
    if not probe.results["all_pass"]:
        raise c.StopProbe("a ranged copy disagrees with itself or with the stat size; E10 does not run")


def _add_args(parser) -> None:
    parser.add_argument("--manifest", required=True, help="name of the local manifest in the state folder")


def main(argv: list[str] | None = None, deps: c.Deps | None = None) -> int:
    return c.run_probe("p2_ranged_copy", run, argv, deps, __doc__.splitlines()[0], _add_args)


if __name__ == "__main__":
    raise SystemExit(main())
