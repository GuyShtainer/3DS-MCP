"""KIT-PLAN R10 (K4a-1): the build record, the tracked commit, the scan and the guard's yes. Fakes and fixtures only."""

from __future__ import annotations

import hashlib
import json
import struct
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from tests.fakes.elfgen import ARM_SVC_BACKDOOR, BUILD_ID, THUMB_SVC_BACKDOOR, elf
from threeds_mcp.install import scan
from threeds_mcp.manifests.elf import ElfError, parse_elf

COMMIT = "a" * 40


def git_ok(repo, *args):
    return subprocess.CompletedProcess(args, 0, b"* main\n", b"")


def git_unknown(repo, *args):
    return subprocess.CompletedProcess(args, 128, b"", b"")


def git_no_branch(repo, *args):
    return subprocess.CompletedProcess(args, 0, b"", b"")


def make_repo(tmp_path: Path, *, image: bytes | None = None, dirty: bool = False, build_id: str = BUILD_ID, sha: str | None = None):
    image = image if image is not None else elf()
    (tmp_path / "out").mkdir(exist_ok=True)
    (tmp_path / "out" / "app.elf").write_bytes(image)
    binary = tmp_path / "out" / "app.3dsx"
    binary.write_bytes(b"3dsx-bytes")
    record = {"commit": COMMIT, "dirty": dirty, "build_id": build_id, "sha256": sha or hashlib.sha256(binary.read_bytes()).hexdigest(),
              "elf": "out/app.elf"}
    (tmp_path / "build-record.json").write_text(json.dumps(record))
    return binary


def test_a_clean_tracked_build_passes_with_no_hits(tmp_path):
    binary = make_repo(tmp_path)
    vetted = scan.vet(binary, tmp_path, git=git_ok)
    assert vetted.hits == () and vetted.data == b"3dsx-bytes"


@pytest.mark.parametrize("what", ["no_record", "dirty", "bad_sha", "bad_id", "unknown_commit", "no_branch", "elf_outside"])
def test_every_untracked_way_is_refused(tmp_path, what):
    git = git_ok
    kwargs = {}
    if what == "dirty":
        kwargs["dirty"] = True
    if what == "bad_sha":
        kwargs["sha"] = "0" * 64
    if what == "bad_id":
        kwargs["build_id"] = "something-else"
    binary = make_repo(tmp_path, **kwargs)
    if what == "no_record":
        (tmp_path / "build-record.json").unlink()
    if what == "unknown_commit":
        git = git_unknown
    if what == "no_branch":
        git = git_no_branch
    if what == "elf_outside":
        doc = json.loads((tmp_path / "build-record.json").read_text())
        doc["elf"] = "../outside.elf"
        (tmp_path / "build-record.json").write_text(json.dumps(doc))
    with pytest.raises(scan.Untracked):
        scan.vet(binary, tmp_path, git=git)


def test_a_record_that_is_not_json_or_has_odd_fields_is_refused(tmp_path):
    (tmp_path / "build-record.json").write_text("not json")
    with pytest.raises(scan.Untracked):
        scan.load_record(tmp_path)
    (tmp_path / "build-record.json").write_text(json.dumps({"commit": "zz", "dirty": False, "build_id": "x", "sha256": "0" * 64, "elf": "a"}))
    with pytest.raises(scan.Untracked):
        scan.load_record(tmp_path)


def kinds(hits):
    return {(h.kind, h.name.split(" ")[0]) for h in hits}


def test_the_scan_finds_services_svcs_and_nand_ids():
    hits = scan.scan_elf(elf(services=("am:u", "pxi:dev", "hid:USER")))
    assert ("service", "am:u") in kinds(hits) and ("service", "pxi:dev") in kinds(hits)
    assert ("service", "hid:USER") not in kinds(hits)  # an ordinary service is not a hit
    assert ("svc", "svcBackdoor") in kinds(scan.scan_elf(elf(code=ARM_SVC_BACKDOOR)))
    assert ("svc", "svcBackdoor") in kinds(scan.scan_elf(elf(code=THUMB_SVC_BACKDOOR)))
    assert ("nand", "0x1234567d") in kinds(scan.scan_elf(elf(words=(0x1234567D,))))
    assert scan.scan_elf(elf()) == []


def test_the_scan_reads_names_only_at_a_string_start():
    assert scan.scan_elf(elf(services=("xam:u",))) == []


def test_a_file_that_is_not_an_elf_is_untracked_not_a_crash(tmp_path):
    binary = make_repo(tmp_path, image=b"not an elf at all" * 4, build_id="x")
    with pytest.raises(scan.Untracked):
        scan.vet(binary, tmp_path, git=git_ok)


class Guard:
    def __init__(self, yes=True, boom=False):
        self.yes, self.boom, self.asked = yes, boom, []

    async def confirm(self, question, tool):
        if self.boom:
            raise OSError("down")
        self.asked.append((question, tool))
        return SimpleNamespace(yes=self.yes, reason="")


class Log:
    def __init__(self, fail=False):
        self.rows, self.fail = [], fail

    def append(self, action, folder, words, result):
        if self.fail:
            raise OSError("disk")
        self.rows.append((action, folder, words, result))


HIT = scan.Hit("service", "am:u", "x")


@pytest.mark.anyio
async def test_no_hits_asks_nothing():
    guard = Guard()
    assert await scan.approve([], "a.3dsx", guard) and guard.asked == []


@pytest.mark.anyio
async def test_hits_need_the_guard_yes_and_it_is_logged():
    log = Log()
    guard = Guard(yes=True)
    assert await scan.approve([HIT], "a.3dsx", guard, log=log)
    assert "not a proof" in guard.asked[0][0] and log.rows[0][3] == "yes"
    assert not await scan.approve([HIT], "a.3dsx", Guard(yes=False), log=Log())
    assert not await scan.approve([HIT], "a.3dsx", None)
    assert not await scan.approve([HIT], "a.3dsx", Guard(boom=True))


@pytest.mark.anyio
async def test_a_log_that_cannot_be_written_turns_yes_into_no():
    assert not await scan.approve([HIT], "a.3dsx", Guard(yes=True), log=Log(fail=True))


def test_title_install_scan_is_off_by_default():
    assert scan.C10_ON_TITLE_INSTALL is False


def test_elf_sha256_is_optional_and_checked_when_present(tmp_path):
    """S2: the record may carry the ELF's own SHA-256 (the debugger's vetted view needs it); a malformed one is untracked."""
    make_repo(tmp_path)
    assert scan.load_record(tmp_path).elf_sha256 is None
    doc = json.loads((tmp_path / "build-record.json").read_text())
    doc["elf_sha256"] = hashlib.sha256(elf()).hexdigest()
    (tmp_path / "build-record.json").write_text(json.dumps(doc))
    assert scan.load_record(tmp_path).elf_sha256 == doc["elf_sha256"]
    doc["elf_sha256"] = "XYZ"
    (tmp_path / "build-record.json").write_text(json.dumps(doc))
    with pytest.raises(scan.Untracked):
        scan.load_record(tmp_path)


# ---- R10.2a: the secure-value ids (a hard list; no yes path). Words and names are written HERE, never read from the module's list. ----
SECURE_WORDS = {
    0x08650140: "FSUSER_SetSaveDataSecureValue",
    0x086600C0: "FSUSER_GetSaveDataSecureValue",
    0x086700C4: "FSUSER_ControlSecureSave",
    0x086E00C0: "SetThisSaveDataSecureValue",
    0x086F0040: "GetThisSaveDataSecureValue",
    0x08750180: "SetSaveDataSecureValue",
    0x087600C0: "GetSaveDataSecureValue",
}
SECURE_NAMES = ("FSUSER_SetSaveDataSecureValue", "FSUSER_ControlSecureSave", "MySecureValueHelper", "__wrap_FSUSER_ControlSecureSave",
                "FSUSER_ControlSecureSave.isra.0", "FSUSER_ControlSecureSave.constprop.0", "FSUSER_ControlSecureSave.part.0",
                "__FSUSER_ControlSecureSave_veneer", "__real_FSUSER_ControlSecureSave.lto_priv.3")
# a program's own names: a hit that needs the yes, not a refusal (mcp-357)
OWN_NAME = "BrRecord_SeqSecureSave"
OWN_NAMES = (OWN_NAME, "wrap_SecureSave_x", "FSUSER_ControlSecureSaveX", "MyFSUSER_ControlSecureSave", "_Z24FSUSER_ControlSecureSavev")


def secure_hits(hits):
    return [h for h in hits if h.kind == "secure_value"]


@pytest.mark.parametrize("word", sorted(SECURE_WORDS))
def test_each_secure_value_header_word_is_a_hard_hit_in_data_and_in_a_code_pool(word):
    for image in (elf(words=(word,)), elf(code=b"\x01\x02\x03\x04" + word.to_bytes(4, "little"))):
        hits = scan.scan_elf(image)
        found = secure_hits(hits)
        assert [h.name.split(" ")[0] for h in found] == [SECURE_WORDS[word]]
        assert scan.refusal(hits) == "c10_secure_value"


def test_an_unaligned_secure_word_is_no_hit():
    assert secure_hits(scan.scan_elf(elf(code=b"\x00" + (0x08650140).to_bytes(4, "little") + b"\x00\x00\x00"))) == []


@pytest.mark.parametrize("name", SECURE_NAMES)
def test_each_secure_value_symtab_name_is_a_hard_hit(name):
    hits = scan.scan_elf(elf(symbols=(name,)))
    assert [h.name for h in secure_hits(hits)] == [name]
    assert scan.refusal(hits) == "c10_secure_value"


@pytest.mark.parametrize("name, kind, shown", [("a" * 300 + "SecureValue", "secure_value", "a" * 300 + "SecureValue"),
                                               ("caf\u00e9_SecureSave", "secure_save_name", "caf??_SecureSave"),
                                               ("x" * 300, None, None)])
def test_n6_a_symtab_the_parser_rejects_is_searched_as_raw_bytes(name, kind, shown):
    image = elf(symbols=(name,))
    with pytest.raises(ElfError):
        parse_elf(image)  # the premise: the structured read fails on this table
    hits = scan.scan_elf(image)
    assert [(h.kind, h.name) for h in hits] == ([(kind, shown)] if kind else [])


def test_n6b_a_notype_label_in_a_parsable_elf_is_a_secure_hit():
    from tests.elf_synth import STT_NOTYPE, Sym, base_sections, make_elf

    image = make_elf(base_sections(), [Sym("my_SecureSave_label", ".text", 0x100000, type=STT_NOTYPE)])
    assert "SecureSave" not in "".join(parse_elf(image).symbols)  # the premise: the parsed read does not keep it
    hits = scan.scan_elf(image)
    assert [(h.kind, h.name) for h in hits] == [("secure_save_name", "my_SecureSave_label")]
    assert scan.refusal(hits) == "c10_scan_hit"
    assert scan.refusal(scan.scan_kit_elf(image)) == "c10_secure_value"


def test_n6b_a_name_found_in_the_symtab_is_not_added_twice():
    hits = secure_hits(scan.scan_elf(elf(symbols=("FSUSER_ControlSecureSave",))))
    assert [h.name for h in hits] == ["FSUSER_ControlSecureSave"]


def test_an_ordinary_symbol_is_no_secure_hit_and_the_clean_app_passes():
    assert secure_hits(scan.scan_elf(elf(symbols=("FSUSER_OpenFile", "valueSecureNot")))) == []
    assert scan.refusal(scan.scan_elf(elf())) is None


def test_secure_value_comes_first_and_beats_a_nand_hit():
    hits = scan.scan_elf(elf(words=(0x1234567D, 0x086E00C0), services=("am:u",)))
    assert hits[0].kind == "secure_value"
    assert {h.kind for h in hits} == {"secure_value", "nand", "service"}
    assert scan.refusal(hits) == "c10_secure_value"
    assert scan.refusal(scan.scan_elf(elf(words=(0x1234567D,)))) == "c10_scan_hit"


@pytest.mark.anyio
async def test_a_secure_value_hit_opens_no_yes_window_even_with_a_yes_guard():
    guard, log = Guard(yes=True), Log()
    hits = scan.scan_elf(elf(words=(0x087600C0,)))
    assert not await scan.approve(hits, "a.3dsx", guard, log=log)
    assert guard.asked == [] and log.rows[0][3] == "refused: c10_secure_value"
    mixed = scan.scan_elf(elf(words=(0x1234567D, 0x087600C0), services=("am:u",)))
    assert not await scan.approve(mixed, "a.3dsx", guard) and guard.asked == []


def test_the_kit_elf_scan_sees_secure_value_too():
    assert scan.refusal(scan.scan_kit_elf(elf(symbols=("FSUSER_ControlSecureSave",)))) == "c10_secure_value"
    assert scan.scan_kit_elf(elf()) == []


def test_vet_carries_secure_value_hits(tmp_path):
    binary = make_repo(tmp_path, image=elf(words=(0x08650140,)))
    assert scan.refusal(scan.vet(binary, tmp_path, git=git_ok).hits) == "c10_secure_value"


# ---- mcp-357: a program's own "SecureSave" name ----
@pytest.mark.parametrize("name", OWN_NAMES)
def test_a_programs_own_secure_save_name_is_a_hit_that_needs_the_yes(name):
    image = elf(symbols=(name,))
    hits = scan.scan_elf(image)
    assert [(h.kind, h.name, h.count) for h in hits] == [("secure_save_name", name, 1)]  # once, by its full name
    assert scan.refusal(hits) == "c10_scan_hit"
    assert scan.refusal(scan.scan_kit_elf(image)) == "c10_secure_value"  # the kit path keeps the refusal


@pytest.mark.parametrize("word", sorted(SECURE_WORDS))
def test_a_header_word_stays_a_refusal_beside_an_own_name(word):
    hits = scan.scan_elf(elf(words=(word,), symbols=(OWN_NAME,)))
    assert [h.kind for h in hits] == ["secure_value", "secure_save_name"]
    assert scan.refusal(hits) == "c10_secure_value"


@pytest.mark.anyio
async def test_an_own_name_is_asked_by_its_full_name_and_only_a_yes_passes():
    hits = scan.scan_elf(elf(symbols=(OWN_NAME,), services=("am:u",)))
    guard, log = Guard(yes=True), Log()
    assert await scan.approve(hits, "a.3dsx", guard, log=log)
    assert OWN_NAME in guard.asked[0][0] and log.rows[0][3] == "yes"
    assert not await scan.approve(hits, "a.3dsx", Guard(yes=False), log=Log())
    assert not await scan.approve(hits, "a.3dsx", None)


@pytest.mark.anyio
async def test_every_own_name_is_in_the_question_however_many_other_hits_come_first():
    others = [scan.Hit("service", f"pxi:{n}", ".rodata+0x0") for n in range(20)]
    own = [scan.Hit("secure_save_name", f"Own{n}SecureSave", "symtab") for n in range(14)]
    guard = Guard(yes=True)
    assert await scan.approve([*others, *own], "a.3dsx", guard, log=Log())
    assert all(h.name in guard.asked[0][0] for h in own) and len(guard.asked[0][0]) <= scan.QUESTION_CHARS


@pytest.mark.anyio
async def test_names_too_long_to_be_shown_are_never_asked_about():
    guard, log = Guard(yes=True), Log()
    hits = scan.scan_elf(elf(words=(0x1234567D,), symbols=("x" * 900 + "SecureSave",)))
    assert not await scan.approve(hits, "a.3dsx", guard, log=log)
    assert guard.asked == [] and log.rows[0][3].startswith("no:")


def test_the_question_length_is_the_guards():
    from threeds_mcp import guard

    assert scan.QUESTION_CHARS == guard.MAX_QUESTION


def test_a_name_that_shares_the_end_of_a_longer_one_is_read_from_where_its_symbol_starts():
    from tests.elf_synth import STT_NOTYPE, Sym, base_sections, make_elf

    long = "xxFSUSER_ControlSecureSave"
    image = bytearray(make_elf(base_sections(), [Sym(long, ".text", 0x100000, type=STT_NOTYPE), Sym("zz", ".text", 0x100000, type=STT_NOTYPE)]))
    shoff, shnum = struct.unpack_from("<I", image, 32)[0], struct.unpack_from("<H", image, 48)[0]
    table = next(shoff + i * 40 for i in range(shnum) if struct.unpack_from("<I", image, shoff + i * 40 + 4)[0] == 2)
    sym_off, sym_size = struct.unpack_from("<II", image, table + 16)
    first, second = [at for at in range(sym_off, sym_off + sym_size, 16) if struct.unpack_from("<I", image, at)[0]]
    struct.pack_into("<I", image, second, struct.unpack_from("<I", image, first)[0] + 2)  # as a linker merges string tails
    hits = scan.scan_elf(bytes(image))
    assert {(h.kind, h.name) for h in hits} == {("secure_save_name", long), ("secure_value", "FSUSER_ControlSecureSave")}


def test_an_unattended_install_never_passes_an_own_name():
    from threeds_mcp.unattended.installs import InstallRefused, _judge_finds

    hits = scan.scan_elf(elf(symbols=(OWN_NAME,)))
    title = SimpleNamespace(scan_ok=(f"secure_save_name {OWN_NAME}",))  # even a list that somehow held it
    for full_control in (False, True):
        with pytest.raises(InstallRefused) as refused:
            _judge_finds(title, hits, any_service=lambda: full_control)
        assert refused.value.reason == "c10_scan_hit" and OWN_NAME in str(refused.value)
