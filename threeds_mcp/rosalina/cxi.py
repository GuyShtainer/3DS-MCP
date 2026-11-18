"""Header checks for the Rosalina module file (`rosalina.cxi`), mirroring what Luma3DS's loader tests.

Pure Python, no console, standard library only (the build host runs it under Python 3.10).

The loader is Luma3DS v13.4 (commit b3282131), file `arm9/source/firm.c`. For each external module it reads the
file size, then tests (the line numbers are that file's):

  512      size = getFileSize("sysmodules/<name>.cxi"); 0 means "no file", the built-in module is used
  516      size > what is left of the 0x80000 budget  -> error "The external FIRM modules are too large."
  518      size <= sizeof(Cxi) + 0x200                 -> error "invalid or corrupted"
  519      the read is short                           -> same error
  520      magic at 0x100 is not "NCCH"                -> same error
  521-522  the 8 bytes of the exheader title differ from the module name -> same error

The loader does NOT test the file's size against its own header (`contentSize * 0x200`). A cut or padded file
passes all of the above and boots undefined (PLAN section 3.1), so this module adds that test.

`check` and `problems` report these ids:

  tiny    size <= TINY_LIMIT           mirrors firm.c:518 (first term)
  magic   magic is not b"NCCH"         mirrors firm.c:520
  title   title is not b"rosalina"     mirrors firm.c:521-522 (the full 8 bytes, as the loader compares them)
  cap     size > cap                   mirrors firm.c:516, with the cap a build constant instead of the left-over budget
  length  size != contentSize*0x200    NOT in the loader; the plan's own gate (PLAN section 3.1)

`firm.c:519` (short read) cannot happen for a file we read whole, so it has no id.

Command line (from the project root): `python3 -m threeds_mcp.rosalina.cxi check FILE --cap N` and
`python3 -m threeds_mcp.rosalina.cxi drill STOCK S OUT`, and `... manifest FILE --cap N --out PATH [--field K=V]...`.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

MEDIA_UNIT = 0x200  # NCCH sizes are counted in media units
NCCH_MAGIC_OFFSET = 0x100
CONTENT_SIZE_OFFSET = 0x104
TITLE_OFFSET = 0x200  # exheader (SystemControlInfo.appTitle) follows the 0x200-byte NCCH header
TITLE_LEN = 8
SIZEOF_CXI = 0xA00  # sizeof(Cxi) in arm9/source/3dsheaders.h: Ncch 0x200 + ExHeader 0x800
TINY_LIMIT = SIZEOF_CXI + 0x200  # firm.c:518: a file this size or smaller is refused
MODULE_TITLE = b"rosalina"
MAGIC_OK = b"NCCH"
MAGIC_DRILL = b"NCCX"
HEADER_BYTES = TITLE_OFFSET + TITLE_LEN


class CxiError(ValueError):
    """A file that cannot be read as a module header, or that failed a check. `.problems` names the failed ids."""

    def __init__(self, message: str, problems: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.problems = problems


@dataclass(frozen=True)
class CxiInfo:
    """What the loader reads from the head of the file."""

    magic: bytes
    content_size: int  # media units, as the header states it
    title: bytes  # the 8 raw bytes of the exheader title
    size: int  # bytes on disk


def parse_bytes(data: bytes) -> CxiInfo:
    """Read magic, contentSize and the exheader title from `data`. Raises CxiError when `data` is too short to hold them."""
    if len(data) < HEADER_BYTES:
        raise CxiError(f"file of {len(data)} bytes is shorter than the {HEADER_BYTES}-byte header it needs", ("tiny",))
    (content_size,) = struct.unpack_from("<I", data, CONTENT_SIZE_OFFSET)
    return CxiInfo(
        magic=bytes(data[NCCH_MAGIC_OFFSET : NCCH_MAGIC_OFFSET + 4]),
        content_size=content_size,
        title=bytes(data[TITLE_OFFSET : TITLE_OFFSET + TITLE_LEN]),
        size=len(data),
    )


def parse(path: str | Path) -> CxiInfo:
    """Read the header fields of the file at `path`. Raises CxiError when it is too short, OSError when unreadable."""
    data = Path(path).read_bytes()
    return parse_bytes(data)


def problems_bytes(data: bytes, cap: int) -> list[str]:
    """Return the ids of every failed check for the file content `data` (empty list = the file passes)."""
    if cap <= 0:
        raise ValueError("cap must be positive")
    found: list[str] = []
    if len(data) <= TINY_LIMIT:
        found.append("tiny")
    try:
        info = parse_bytes(data)
    except CxiError:
        return found
    if info.magic != MAGIC_OK:
        found.append("magic")
    if info.title != MODULE_TITLE:
        found.append("title")
    if info.size > cap:
        found.append("cap")
    if info.size != info.content_size * MEDIA_UNIT:
        found.append("length")
    return found


def problems(path: str | Path, cap: int) -> list[str]:
    """Like `problems_bytes` for the file at `path`."""
    return problems_bytes(Path(path).read_bytes(), cap)


def check(path: str | Path, cap: int) -> CxiInfo:
    """Return the parsed header when the file at `path` passes every check; raise CxiError naming each failure otherwise."""
    data = Path(path).read_bytes()
    found = problems_bytes(data, cap)
    if found:
        raise CxiError(f"{path}: failed {', '.join(found)} (size {len(data)}, cap {cap})", tuple(found))
    return parse_bytes(data)


def make_drill(stock: str | Path, size: int, out: str | Path | None = None) -> bytes:
    """Build the E4 drill file of PLAN section 3.3 and return its bytes; also write them to `out` when given.

    The stock module, zero-padded to exactly `size` bytes, with the magic changed from NCCH to NCCX. The header's
    contentSize is set to size/0x200 so that the only check the file fails is the magic (it is never meant to boot).
    `size` must be a multiple of 0x200 and not below the stock size. The stock file must itself pass `check`.
    """
    stock_data = Path(stock).read_bytes()
    stock_problems = problems_bytes(stock_data, max(size, len(stock_data)))
    if stock_problems:
        raise CxiError(f"stock file {stock} fails {', '.join(stock_problems)}", tuple(stock_problems))
    if size % MEDIA_UNIT != 0:
        raise ValueError(f"drill size {size:#x} is not a multiple of {MEDIA_UNIT:#x}")
    if size < len(stock_data):
        raise ValueError(f"drill size {size} is below the stock size {len(stock_data)}")
    drill = bytearray(stock_data) + bytearray(size - len(stock_data))
    drill[NCCH_MAGIC_OFFSET : NCCH_MAGIC_OFFSET + 4] = MAGIC_DRILL
    struct.pack_into("<I", drill, CONTENT_SIZE_OFFSET, size // MEDIA_UNIT)
    result = bytes(drill)
    if out is not None:
        Path(out).write_bytes(result)
    return result


def round_up_media(size: int) -> int:
    """Round `size` up to a whole number of media units (0x200 bytes)."""
    return -(-size // MEDIA_UNIT) * MEDIA_UNIT


DEFAULT_PINS_FILE = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "pins.env"


def read_pin_values(path: str | Path) -> dict[str, str]:
    """The KEY=VALUE lines of `pins.env` (a value may be single-quoted; a trailing comment is dropped). Raises OSError."""
    values: dict[str, str] = {}
    for line in Path(path).read_text(encoding="utf-8").splitlines():
        match = re.match(r"^([A-Z][A-Z0-9_]*)=(?:'([^']*)'|(\S*))", line)
        if match:
            values[match.group(1)] = match.group(2) if match.group(2) is not None else match.group(3)
    return values


def pinned_cap(path: str | Path = DEFAULT_PINS_FILE) -> int | None:
    """`SIZE_CAP` from `pins.env`, or None when the file or the value cannot be read."""
    try:
        return int(read_pin_values(path)["SIZE_CAP"], 0)
    except (OSError, KeyError, ValueError):
        return None


def manifest(path: str | Path, cap: int, fields: dict[str, object], pins_cap: int | None = None) -> dict[str, object]:
    """Return the MANIFEST.json content for the module at `path`: `fields` plus sha256, size, contentSize, title, cap.

    `size_cap_source` says where `cap` came from: "pins" when it equals `pins_cap` (`SIZE_CAP` in pins.env), "override"
    when `pins_cap` is known and differs (a `SIZE_CAP_OVERRIDE` build), "unknown" when `pins_cap` is None.

    Runs `check` first, so a manifest is never made for a file that fails. Keys are fixed by this function; a key in
    `fields` that collides with one of them raises ValueError.
    """
    info = check(path, cap)
    own = {
        "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest(),
        "size": info.size,
        "content_size_units": info.content_size,
        "title": info.title.decode("ascii"),
        "size_cap": cap,
        "size_cap_source": "unknown" if pins_cap is None else ("pins" if pins_cap == cap else "override"),
    }
    clash = sorted(set(own) & set(fields))
    if clash:
        raise ValueError(f"manifest fields collide with computed keys: {', '.join(clash)}")
    return {**fields, **own}


def _main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="cxi", description=__doc__.split("\n")[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_check = sub.add_parser("check", help="run the loader's checks on a rosalina.cxi")
    p_check.add_argument("file")
    p_check.add_argument("--cap", type=lambda v: int(v, 0), required=True)
    p_drill = sub.add_parser("drill", help="write the NCCX drill file of exactly S bytes (rounded up to 0x200)")
    p_drill.add_argument("stock")
    p_drill.add_argument("size", type=lambda v: int(v, 0))
    p_drill.add_argument("out")
    p_manifest = sub.add_parser("manifest", help="check a rosalina.cxi, then write its MANIFEST.json")
    p_manifest.add_argument("file")
    p_manifest.add_argument("--cap", type=lambda v: int(v, 0), required=True)
    p_manifest.add_argument("--out", required=True)
    p_manifest.add_argument("--pins", default=str(DEFAULT_PINS_FILE), metavar="FILE", help="pins.env to take SIZE_CAP from")
    p_manifest.add_argument("--field", action="append", default=[], metavar="KEY=VALUE", help="a text field to record")
    p_manifest.add_argument("--json-field", action="append", default=[], metavar="KEY=JSON", help="a JSON field to record")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "check":
            info = check(args.file, args.cap)
            print(f"OK {args.file}: size {info.size} contentSize {info.content_size} title {info.title.decode()}")
        elif args.cmd == "manifest":
            fields: dict[str, object] = {}
            for item in args.field:
                key, _, value = item.partition("=")
                fields[key] = value
            for item in args.json_field:
                key, _, value = item.partition("=")
                fields[key] = json.loads(value)
            content = manifest(args.file, args.cap, fields, pinned_cap(args.pins))
            Path(args.out).write_text(json.dumps(content, indent=2, sort_keys=True) + "\n", encoding="utf-8")
            print(f"manifest {args.out}: sha256 {content['sha256']} size {content['size']}")
        else:
            data = make_drill(args.stock, round_up_media(args.size), args.out)
            print(f"drill {args.out}: {len(data)} bytes, magic NCCX")
    except (CxiError, ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"FAIL {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
