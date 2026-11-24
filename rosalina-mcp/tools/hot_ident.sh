#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Proof that cold-file LTO left the hot code alone (WO-2 bytes, review S2).
#   hot_ident.sh BASE_OBJ_DIR LANE_OBJ_DIR [COLD_OBJS_FILE_OR_MAKEFILE]
# BASE_OBJ_DIR / LANE_OBJ_DIR hold every build/*.o of a base build and an LTO build (build.sh copies them to out/obj-<name>).
# The third argument is the Makefile that holds `COLD_OBJS :=` (default: the fetched upstream Makefile) or a text file of
# object names. Exit 0 and "hot_ident: OK" only when:
#   * the lane objects that carry `.gnu.lto_` sections are exactly COLD_OBJS;
#   * every other object exists in both dirs and its `.text*`, `.rodata*` and `.data*` sections have the same bytes and the
#     same relocations (offset, type, symbol name), and no such section appears or goes.
# Base and lane must be built with the same STAMP_BUILD (session.o holds the build number).
# Pure standard library (python3 reads the ELF32 files itself).
set -eu
[ $# -ge 2 ] || { echo "usage: hot_ident.sh BASE_OBJ_DIR LANE_OBJ_DIR [MAKEFILE_OR_LIST]" >&2; exit 2; }
here=$(cd "$(dirname "$0")/.." && pwd)
cold=${3:-$here/.upstream/sysmodules/rosalina/Makefile}
exec python3 -I - "$1" "$2" "$cold" <<'PY'
import os, re, struct, sys

base_dir, lane_dir, cold_src = sys.argv[1:4]


def cold_list(path):
    text = open(path, encoding="utf-8").read()
    match = re.search(r"^COLD_OBJS\s*:?=\s*((?:.*\\\n)*.*)$", text, re.M)
    if not match and path.endswith("Makefile"):
        raise SystemExit(f"hot_ident: FAIL: {path} ends in Makefile but has no COLD_OBJS := line")
    body = match.group(1).replace("\\\n", " ") if match else text
    return {w for w in body.split() if w.endswith(".o")}


def sections(path):
    """name -> (type, bytes, link, info, entsize) for an ELF32 LE object, plus the symbol table."""
    d = open(path, "rb").read()
    if d[:4] != b"\x7fELF" or d[4] != 1 or d[5] != 1:
        raise SystemExit(f"hot_ident: FAIL: {path} is not an ELF32 little-endian object")
    shoff, = struct.unpack_from("<I", d, 0x20)
    shentsize, shnum, shstrndx = struct.unpack_from("<HHH", d, 0x2E)
    raw = []
    for i in range(shnum):
        name, typ, flags, addr, off, size, link, info, align, ent = struct.unpack_from("<IIIIIIIIII", d, shoff + i * shentsize)
        raw.append((name, typ, off, size, link, info))
    stroff = raw[shstrndx][2]

    def cstr(base, off):
        end = d.index(b"\0", base + off)
        return d[base + off:end].decode("latin-1")

    out = []
    for name, typ, off, size, link, info in raw:
        out.append({"name": cstr(stroff, name), "type": typ, "data": b"" if typ == 8 else d[off:off + size], "size": size, "link": link, "info": info, "off": off})
    return d, out, cstr


def symname(d, secs, cstr, symtab_idx, index):
    sec = secs[symtab_idx]
    strtab = secs[sec["link"]]["off"]
    name_off = struct.unpack_from("<I", d, sec["off"] + index * 16)[0]
    return cstr(strtab, name_off)


def digest(path):
    """{section: (bytes, relocations)} for the sections that matter, and whether the object carries LTO bytecode."""
    d, secs, cstr = sections(path)
    lto = any(s["name"].startswith(".gnu.lto_") for s in secs)
    keep = {}
    for s in secs:
        if re.match(r"\.(text|rodata|data)(\.|$)", s["name"]) and s["type"] in (1, 8):
            keep[s["name"]] = [s["type"], s["size"], s["data"], []]
    for s in secs:
        if s["type"] in (9, 4) and secs[s["info"]]["name"] in keep:  # SHT_REL / SHT_RELA against a kept section
            step = 8 if s["type"] == 9 else 12
            rels = []
            for k in range(s["size"] // step):
                if s["type"] == 9:
                    off, info = struct.unpack_from("<II", d, s["off"] + k * step)
                    add = 0
                else:
                    off, info, add = struct.unpack_from("<IIi", d, s["off"] + k * step)
                rels.append((off, info & 0xFF, symname(d, secs, cstr, s["link"], info >> 8), add))
            keep[secs[s["info"]]["name"]][3] = sorted(rels)
    return {k: (v[0], v[1], v[2], v[3]) for k, v in keep.items()}, lto


def objs(directory):
    return {f for f in os.listdir(directory) if f.endswith(".o")}


cold = cold_list(cold_src)
base, lane = objs(base_dir), objs(lane_dir)
bad = []
if not cold:
    bad.append(f"no COLD_OBJS found in {cold_src}")
# a new cold file (WO-2 C2: numtext.o) is in the lane only; any other difference in the object sets is a failure
new_cold = (lane - base) & cold
if base - lane or (lane - base) - cold:
    bad.append(f"object sets differ: only in base {sorted(base - lane)}, only in lane {sorted(lane - base - cold)}")
lto_objs, hot_checked = set(), 0
for name in sorted(new_cold):
    if digest(os.path.join(lane_dir, name))[1]:
        lto_objs.add(name)
    else:
        bad.append(f"{name}: a new cold object holds no .gnu.lto_ section")
for name in sorted(lane & base):
    lane_secs, is_lto = digest(os.path.join(lane_dir, name))
    if is_lto:
        lto_objs.add(name)
        continue
    base_secs, base_lto = digest(os.path.join(base_dir, name))
    if base_lto:
        bad.append(f"{name}: the base object already holds LTO bytecode")
    hot_checked += 1
    if name in cold:
        bad.append(f"{name}: in COLD_OBJS but holds no .gnu.lto_ section")
        continue
    if set(base_secs) != set(lane_secs):
        bad.append(f"{name}: sections differ: only base {sorted(set(base_secs) - set(lane_secs))}, only lane {sorted(set(lane_secs) - set(base_secs))}")
        continue
    for sec in sorted(base_secs):
        if base_secs[sec][2] != lane_secs[sec][2] or base_secs[sec][1] != lane_secs[sec][1]:
            bad.append(f"{name}: {sec} bytes differ")
        elif base_secs[sec][3] != lane_secs[sec][3]:
            bad.append(f"{name}: {sec} relocations differ")
if lto_objs != cold:
    bad.append(f"objects with .gnu.lto_ sections {sorted(lto_objs)} are not exactly COLD_OBJS {sorted(cold)}")
if bad:
    print("\n".join("hot_ident: FAIL: " + b for b in bad))
    sys.exit(1)
print(f"hot_ident: OK: {hot_checked} hot objects identical (.text*, .rodata*, .data*, relocations); {len(lto_objs)} LTO objects = COLD_OBJS")
PY
