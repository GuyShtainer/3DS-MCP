"""K10-2a (IP-e 4, K10-0 review N13): the kit app's exheader asks for nothing that ``kitapp/RSF-ALLOWED.txt`` does not name with an op.

The RSF is read by a small parser (no YAML library). The checker runs on planted RSFs (R13): each refused file-system bit, each refused
service, an svc of ``scan.py``'s ``SVC_NAMES``, an address mapping and each capability the test app turned on must fail it, so a checker that
passes everything cannot stay green. On a PC-built ``.cia`` (``kitapp/*.cia``, git-ignored, when present) the same list is checked against
the exheader's service list and file-system access bits, read through ``install/cia.py``."""

from __future__ import annotations

import re
import struct
from pathlib import Path

from tests.test_install_cia import build_cia
from threeds_mcp.install.cia import FS_ACCESS_AT, parse_cia
from threeds_mcp.install.scan import SVC_NAMES

ROOT = Path(__file__).resolve().parent.parent
RSF = ROOT / "kitapp" / "app.rsf"
ALLOWED = ROOT / "kitapp" / "RSF-ALLOWED.txt"
KINDS = ("service", "fsbit", "svc", "iomap", "memmap", "cap")
REFUSED_SERVICES = ("cfg:s", "cfg:i", "cfg:nor", "fs:LDR", "ps:ps", "am:net", "am:sys", "pxi:dev")  # R10.2's names (and scan.py's am:sys)
REFUSED_SERVICE_PREFIXES = ("pxi:", "ptm:")
REFUSED_FS_BITS = (  # IP revision 2, S10
    "CtrNandRo", "CtrNandRw", "CtrNandRoWrite", "TwlNandData", "TwlNandRo", "TwlNandRw", "Core", "CategorySystemSettings", "Debug",
)  # fmt: skip
CAPS = ("CanAccessCore2", "EnableL2Cache", "CanWriteSharedPage", "CanShareDeviceMemory", "SpecialMemoryArrange", "CanUsePrivilegedPriority", "EnableForceDebug")


def parse_rsf(text: str) -> dict[str, object]:
    """The parts the check reads: the three lists, the ``Name: id`` svc map and the scalar ``Key: value`` lines (comments stripped)."""
    out: dict[str, object] = {"lists": {}, "svcs": {}, "scalars": {}}
    lists, svcs, scalars = out["lists"], out["svcs"], out["scalars"]
    current, at = "", -1
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip())
        body = line.strip()
        if indent <= at:
            current, at = "", -1
        if body.startswith("- "):
            lists.setdefault(current, []).append(body[2:].strip().strip('"'))
        elif ":" in body:
            key, _, value = body.partition(":")
            key, value = key.strip(), value.strip().strip('"')
            if not value:
                current, at = key, indent
                lists.setdefault(key, [])
            elif current == "SystemCallAccess":
                svcs[key] = int(value, 0)
            else:
                scalars[key] = value
    return out


def parse_allowed(text: str) -> tuple[dict[str, set[str]], list[str]]:
    """``(kind -> values, problems)``: a line needs a known kind, a value and a reason after `` | ``."""
    items: dict[str, set[str]] = {k: set() for k in KINDS}
    bad = []
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        head, bar, reason = line.partition(" | ")
        parts = head.split(None, 1)
        if not bar or not reason.strip() or len(parts) != 2 or parts[0] not in KINDS:
            bad.append(f"RSF-ALLOWED line {number} has no kind, value or reason: {line[:60]}")
        else:
            items[parts[0]].add(parts[1].strip())
    return items, bad


def service_refused(name: str) -> bool:
    return name in REFUSED_SERVICES or name.startswith(REFUSED_SERVICE_PREFIXES)


def exheader_problems(services: list[str], fsbits: list[str], allowed: dict[str, set[str]]) -> list[str]:
    """Services and file-system bits against the list and the refused names (the refused names win over the list)."""
    out = [f"refused service {n}" for n in services if service_refused(n)]
    out += [f"refused file-system bit {b}" for b in fsbits if b in REFUSED_FS_BITS]
    out += [f"service {n} not in RSF-ALLOWED" for n in services if n not in allowed["service"] and not service_refused(n)]
    out += [f"file-system bit {b} not in RSF-ALLOWED" for b in fsbits if b not in allowed["fsbit"] and b not in REFUSED_FS_BITS]
    return out


def rsf_problems(rsf: str, allowed_text: str) -> list[str]:
    """Every capability of the RSF that the list does not name, plus every refused name, whatever the list says."""
    allowed, out = parse_allowed(allowed_text)
    parsed = parse_rsf(rsf)
    lists, svcs, scalars = parsed["lists"], parsed["svcs"], parsed["scalars"]
    out += exheader_problems(lists.get("ServiceAccessControl", []), lists.get("FileSystemAccess", []), allowed)
    for name, number in svcs.items():
        if number in SVC_NAMES or f"svc{name}" in SVC_NAMES.values():
            out.append(f"refused svc {name}:{number} ({SVC_NAMES.get(number, name)})")
        elif f"{name}:{number}" not in allowed["svc"]:
            out.append(f"svc {name}:{number} not in RSF-ALLOWED")
    for key, kind in (("IORegisterMapping", "iomap"), ("MemoryMapping", "memmap")):
        out += [f"{key} {item} not in RSF-ALLOWED" for item in lists.get(key, []) if item not in allowed[kind]]
    for cap in CAPS:
        if scalars.get(cap, "false").lower() == "true" and cap not in allowed["cap"]:
            out.append(f"capability {cap} is on and not in RSF-ALLOWED")
    if scalars.get("CpuSpeed", "268MHz") != "268MHz" and "CpuSpeed" not in allowed["cap"]:
        out.append("CpuSpeed is not 268MHz and not in RSF-ALLOWED")
    return out


def plant(rsf: str, after: str, line: str) -> str:
    assert after in rsf, after
    return rsf.replace(after, after + "\n" + line, 1)


def test_the_kit_rsf_asks_for_nothing_unlisted() -> None:
    rsf, allowed = RSF.read_text(encoding="utf-8"), ALLOWED.read_text(encoding="utf-8")
    assert rsf_problems(rsf, allowed) == []
    parsed = parse_rsf(rsf)
    assert parsed["lists"]["FileSystemAccess"] == ["DirectSdmc"]  # the SD card only
    assert "ir:rst" not in parsed["lists"]["ServiceAccessControl"]
    assert parsed["lists"].get("IORegisterMapping", []) == [] and parsed["lists"].get("MemoryMapping", []) == []  # no DSP IO, no VRAM
    assert parsed["scalars"]["CpuSpeed"] == "268MHz" and parsed["scalars"]["CanAccessCore2"] == "false"  # N13: three fields dropped
    for key in ("EnableL2Cache", "CanWriteSharedPage", "CanShareDeviceMemory", "SpecialMemoryArrange"):
        assert parsed["scalars"][key] == "false", key
    allowed_items, bad = parse_allowed(allowed)
    assert bad == []
    assert {"cfg:u", "am:u", "plg:ldr", "hb:ldr"} <= allowed_items["service"]  # each op's service has its line
    assert {"GetProcessList:101", "OpenProcess:51", "GetProcessInfo:43", "CloseHandle:35"} <= allowed_items["svc"]  # S5's four
    assert allowed_items["service"] == set(parsed["lists"]["ServiceAccessControl"])  # no list line the RSF does not use
    assert allowed_items["svc"] == {f"{k}:{v}" for k, v in parsed["svcs"].items()}


def test_the_checker_fails_planted_rsfs() -> None:
    rsf, allowed = RSF.read_text(encoding="utf-8"), ALLOWED.read_text(encoding="utf-8")
    for bit in REFUSED_FS_BITS:
        assert rsf_problems(plant(rsf, "   - DirectSdmc", f"   - {bit}"), allowed) != [], bit
        # the refused bit fails even when the list names it
        assert rsf_problems(plant(rsf, "   - DirectSdmc", f"   - {bit}"), allowed + f"fsbit {bit} | planted\n") != [], bit
    assert rsf_problems(plant(rsf, "   - DirectSdmc", "   - DirectSdmcWrite"), allowed) != []  # not listed
    for name in (*REFUSED_SERVICES, "pxi:ps9", "ptm:sysm", "ptm:s", "ac:u"):
        assert rsf_problems(plant(rsf, "   - hb:ldr", f"   - {name}"), allowed) != [], name
        assert rsf_problems(plant(rsf, "   - hb:ldr", f"   - {name}"), allowed + f"service {name} | planted\n") != [] or name == "ac:u", name
    for number, name in SVC_NAMES.items():
        assert rsf_problems(plant(rsf, "    Break: 60", f"    {name.removeprefix('svc')}: {number}"), allowed + f"svc {name}:{number} | planted\n") != [], name
    assert rsf_problems(plant(rsf, "    Break: 60", "    DebugActiveProcess: 96"), allowed) != []  # never svcDebugActiveProcess
    assert rsf_problems(plant(rsf, "    Break: 60", "    SomeNewSvc: 5"), allowed) != []
    mapped = rsf.replace("  # Virtual Address Mappings", "  IORegisterMapping:\n   - 1ff00000-1ff7ffff\n  MemoryMapping:\n   - 1f000000-1f5fffff:r\n  # Virtual Address Mappings", 1)
    assert len([p for p in rsf_problems(mapped, allowed) if "Mapping" in p]) == 2  # the DSP IO and VRAM mappings of the test app
    for cap in CAPS:
        flipped = re.sub(rf"({cap}\s*:\s*)false", r"\1true", rsf, count=1)
        assert (flipped != rsf or cap not in rsf) and (cap not in rsf or rsf_problems(flipped, allowed) != []), cap
    assert rsf_problems(rsf.replace("268MHz", "804MHz", 1), allowed) != []
    assert rsf_problems(rsf, allowed.replace(" | the console tag (IP-e 1) by srvGetServiceHandle, never cfguInit; no cfg:s or cfg:i", "")) != []  # a line with no reason
    assert rsf_problems(rsf, allowed.replace("service cfg:u |", "# gone |")) != []  # an RSF item with no list line
    assert rsf_problems(rsf, allowed.replace("service hb:ldr | ", "bogus hb:ldr | ")) != []  # unknown kind


def test_the_cia_parser_reads_the_fs_access_bits_and_the_checker_uses_them() -> None:
    allowed, _ = parse_allowed(ALLOWED.read_text(encoding="utf-8"))
    raw = bytearray(build_cia(services=("fs:USER", "cfg:u")))
    at = raw.index(b"NCCH") - 0x100 + 0x200 + FS_ACCESS_AT  # content 0 starts 0x100 before the NCCH magic; the exheader is 0x200 on
    assert parse_cia(bytes(raw)).fs_access == ()
    raw[at : at + 8] = struct.pack("<Q", 1 << 7 | 0xA1 << 56)  # DirectSdmc, and the "other attributes" byte, which is not a bit
    info = parse_cia(bytes(raw))
    assert info.fs_access == ("DirectSdmc",)
    assert exheader_problems(list(info.services), list(info.fs_access), allowed) == []
    bits = {"CtrNandRo": 9, "CtrNandRw": 10, "CtrNandRoWrite": 11, "TwlNandData": 5, "Core": 8, "CategorySystemSettings": 12, "Debug": 3}
    for name, bit in bits.items():
        raw[at : at + 8] = struct.pack("<Q", 1 << 7 | 1 << bit)
        info = parse_cia(bytes(raw))
        assert name in info.fs_access
        assert exheader_problems(list(info.services), list(info.fs_access), allowed) == [f"refused file-system bit {name}"], name
    raw[at : at + 8] = struct.pack("<Q", 1 << 60 | 1 << 40)  # no named bit: shown as bitN, and not in the list
    assert parse_cia(bytes(raw)).fs_access == ("bit40",)
    bad = parse_cia(build_cia(services=("fs:USER", "am:net", "pxi:dev", "cfg:s", "ps:ps")))
    assert len(exheader_problems(list(bad.services), [], allowed)) == 4


def test_a_built_kit_cia_matches_the_list_when_present() -> None:
    from tests import test_kitapp_elf  # noqa: PLC0415  (it imports this module: a top-level import would be circular)

    allowed, _ = parse_allowed(ALLOWED.read_text(encoding="utf-8"))
    for cia in test_kitapp_elf.built("*.cia"):  # built on the PC worker (K10-2b); skips without one, fails under MCP_REQUIRE_KIT_BUILD=1
        info = parse_cia(cia.read_bytes())
        assert exheader_problems(list(info.services), list(info.fs_access), allowed) == [], cia.name
