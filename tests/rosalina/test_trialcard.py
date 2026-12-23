"""AU4a2: the update-trial record read on the Mac and the advice for the card (AUTO-UPDATE-PLAN 4.4, 4.9).

Card trees are folders in a temp dir; records are made by hand (the layout is written out here, with its own FNV-1a, so
the reader is not tested against itself); files are small and have known hashes."""

import hashlib
import re
import struct

import pytest

from threeds_mcp.rosalina import install, trialcard

OLD = b"the old module " * 4
NEW = b"the new module " * 4
OTHER = b"some other file " * 4
SHA = {name: hashlib.sha256(data).hexdigest() for name, data in (("old", OLD), ("new", NEW), ("other", OTHER))}
RECORD = "3ds-mcp/link/update-trial"
FILES = {"cxi": "rosalina.cxi", "bak": "rosalina.cxi.bak", "new": "rosalina.cxi.new", "bad": "rosalina.cxi.bad"}
APPLIED, PENDING, ROLLED_BACK, STUCK, APPLYING = 1, 2, 4, 5, 7


def fnv1a(data):
    value = 2166136261
    for byte in data:
        value = ((value ^ byte) * 16777619) & 0xFFFFFFFF
    return value


def make_record(state, *, bak=OLD, new=NEW, verdict=0, boots=1):
    body = b"UPT1" + bytes([state, verdict, boots, 0]) + struct.pack("<II", 22, 21)
    body += hashlib.sha256(new).digest() + hashlib.sha256(bak).digest()
    assert len(body) == 80
    return body + struct.pack("<I", fnv1a(body))


def card(tmp_path, files=None, record=None, tmp_record=None):
    """A card folder holding `files` ({"cxi": bytes, ...} by `FILES` key) and a record, and its target."""
    root = tmp_path / "card"
    (root / "luma" / "sysmodules").mkdir(parents=True)
    (root / "3ds-mcp" / "link").mkdir(parents=True)
    for key, data in (files or {}).items():
        (root / "luma" / "sysmodules" / FILES[key]).write_bytes(data)
    if record is not None:
        (root / RECORD).write_bytes(record)
    if tmp_record is not None:
        (root / (RECORD + ".tmp")).write_bytes(tmp_record)
    return root, install.FolderTarget(root)


def advice_of(target):
    found = trialcard.read_record(target)
    shas, hidden = trialcard.card_shas(target)
    return trialcard.advice(found, shas, hidden)


# (id, record state, files on the card, what the line must say, whether the advice is a rename sequence to follow)
ROWS = [
    ("1", STUCK, {"cxi": OLD}, "the old module is in place; delete /3ds-mcp/link/update-trial and nothing else"),
    ("2a", PENDING, {"cxi": OLD}, "nothing to do on the card"),
    ("2b", PENDING, {"cxi": NEW, "bak": OLD}, "nothing to do on the card"),
    ("2c", PENDING, {"cxi": NEW, "new": OLD}, "nothing to do on the card"),
    ("3", APPLIED, {"bak": OLD}, "rename rosalina.cxi.bak to rosalina.cxi (the old module), then delete"),
    ("4", STUCK, {"cxi": NEW, "bak": OLD}, "rename rosalina.cxi to rosalina.cxi.bad (if that name is taken, rename the old one "
                                           "to rosalina.cxi.bad2 first), then rename rosalina.cxi.bak to rosalina.cxi, then delete"),
    ("5", STUCK, {"new": OLD}, "rename rosalina.cxi.new to rosalina.cxi, then delete /3ds-mcp/link/update-trial; "
                               "never run the install: that file is the only good module"),
    ("6", STUCK, {"cxi": NEW, "new": OLD}, "rename rosalina.cxi to rosalina.cxi.bad (if that name is taken, rename the old one "
                                           "to rosalina.cxi.bad2 first), then rename rosalina.cxi.new to rosalina.cxi, then delete "
                                           "/3ds-mcp/link/update-trial; never run the install: it would delete that file"),
    ("7", STUCK, {"bad": OLD}, "rename rosalina.cxi.bad to rosalina.cxi, then delete"),
    ("8", STUCK, {"cxi": NEW, "bad": OLD}, "rename rosalina.cxi to rosalina.cxi.bad2, then rosalina.cxi.bad to rosalina.cxi, "
                                           "then delete"),
]


@pytest.mark.parametrize("name,state,files,line", ROWS, ids=[row[0] for row in ROWS])
def test_the_advice_row(tmp_path, name, state, files, line):
    _, target = card(tmp_path, files, make_record(state))
    assert line in advice_of(target)


def test_row_9_when_no_file_is_provably_the_old_module(tmp_path):
    for files in ({}, {"cxi": NEW, "bak": OTHER}):
        _, target = card(tmp_path / str(len(files)), files, make_record(STUCK))
        text = advice_of(target)
        assert text.startswith("no file here is provably the old module")
        assert "Copy /luma/sysmodules and /3ds-mcp/link to the Mac first; then delete the record and run the install" in text


def test_row_9_for_a_damaged_record_and_it_is_never_none(tmp_path):
    good = make_record(STUCK)
    cut_checksum = good[:-1] + bytes([good[-1] ^ 1])
    for bad in (cut_checksum, good[:50], b"junk"):
        _, target = card(tmp_path / str(len(bad)), {"cxi": OLD}, bad)
        found = trialcard.read_record(target)
        assert found.kind == "damaged"
        assert advice_of(target).startswith("the record is damaged")


def test_no_record_is_none_and_the_tmp_is_read_when_it_is_alone(tmp_path):
    _, target = card(tmp_path / "a", {"cxi": OLD})
    assert trialcard.read_record(target).kind == "none"
    _, target = card(tmp_path / "b", {"bak": OLD}, tmp_record=make_record(APPLYING))
    found = trialcard.read_record(target)
    assert found.kind == "record" and found.tmp and found.record.state == APPLYING
    assert found.record.bak_sha == SHA["old"] and found.record.new_sha == SHA["new"] and found.record.new_build == 22
    assert "delete /3ds-mcp/link/update-trial.tmp" in advice_of(target)


def test_the_record_wins_over_the_tmp(tmp_path):
    _, target = card(tmp_path, {"cxi": OLD}, make_record(PENDING), make_record(STUCK))
    found = trialcard.read_record(target)
    assert found.record.state == PENDING and found.both


class Unreadable(install.FolderTarget):
    def __init__(self, root, names):
        super().__init__(root)
        self.names = names

    def read(self, path):
        if path.rsplit("/", 1)[-1] in self.names:
            raise install.TargetError("cannot read: I/O error")
        return super().read(path)


def test_a_hash_that_cannot_be_read_is_unknown_not_other(tmp_path):
    root, _ = card(tmp_path, {"cxi": NEW, "bak": OLD, "new": NEW}, make_record(STUCK))
    target = Unreadable(root, {"rosalina.cxi.new"})
    assert "rename rosalina.cxi.bak to rosalina.cxi" in advice_of(target)  # another file is proven: row 4 still wins
    root, _ = card(tmp_path / "b", {"cxi": NEW, "new": OLD}, make_record(STUCK))
    text = advice_of(Unreadable(root, {"rosalina.cxi.new"}))  # the only candidate cannot be read
    assert text.startswith("no file here is provably the old module (could not be read: rosalina.cxi.new)")
    root, _ = card(tmp_path / "c", {"cxi": OLD}, make_record(STUCK))
    assert "could not be read: rosalina.cxi)" in advice_of(Unreadable(root, {"rosalina.cxi"}))


def follow(root, text):
    """Do the renames and the delete the advice prints, in order, on the card folder. A rename onto a taken name fails,
    except that the printed 'if that name is taken' sentence renames the old `.bad` to `.bad2` first."""
    modules = root / "luma" / "sysmodules"
    text = re.sub(r"\(if that name is taken[^)]*\)", "(MOVE)", text)
    for source, dest in re.findall(r"(?:rename|then) (rosalina\.cxi[a-z.0-9]*) to (rosalina\.cxi[a-z.0-9]*)", text):
        if (modules / dest).exists():
            assert dest == "rosalina.cxi.bad" and "(MOVE)" in text, f"{text!r}: a rename onto the taken name {dest}"
            (modules / dest).rename(modules / "rosalina.cxi.bad2")
        (modules / source).rename(modules / dest)
    if "delete /3ds-mcp/link/update-trial" in text:
        (root / RECORD).unlink()


def hashes(root):
    return sorted(hashlib.sha256(p.read_bytes()).hexdigest() for p in (root / "luma" / "sysmodules").iterdir())


@pytest.mark.parametrize("name,state,files,_line", [row for row in ROWS if row[0] in ("1", "3", "4", "5", "6", "7", "8")],
                         ids=lambda value: value if isinstance(value, str) and len(value) < 3 else None)
@pytest.mark.parametrize("stale_bad", [False, True])
def test_following_the_advice_leaves_the_old_module_in_place_and_deletes_no_module(tmp_path, name, state, files, _line, stale_bad):
    files = dict(files)
    if stale_bad and "bad" not in files:
        files["bad"] = OTHER  # the name the MOVE wants is taken
    root, target = card(tmp_path, files, make_record(state))
    before = hashes(root)
    follow(root, advice_of(target))
    assert (root / "luma" / "sysmodules" / "rosalina.cxi").read_bytes() == OLD
    assert not (root / RECORD).exists()
    after = hashes(root)
    assert all(after.count(digest) >= before.count(digest) for digest in set(before)), "a module file was lost"


def test_no_advice_text_deletes_a_module(tmp_path):
    for _, state, files, _ in ROWS:
        _, target = card(tmp_path / f"{state}{len(files)}{sorted(files)}".replace("'", ""), files, make_record(state))
        assert not re.search(r"delete (/luma|rosalina)", advice_of(target))


# AU4FIX m8: a cut `.tmp` that stands alone is "no record" (the module drops it), with a note; one that cannot be read stays damaged
def test_a_cut_tmp_alone_is_none_with_a_note_and_the_install_is_not_refused(tmp_path):
    _, target = card(tmp_path, {"cxi": OLD}, tmp_record=make_record(APPLYING)[:40])
    found = trialcard.read_record(target)
    assert found.kind == "none" and "cut" in found.note and ".tmp" in found.note
    install.refuse_open_trial(target)  # does not raise


def test_a_tmp_that_cannot_be_read_stays_damaged(tmp_path):
    root, _ = card(tmp_path, {"cxi": OLD}, tmp_record=make_record(APPLYING))

    class Mute(install.FolderTarget):
        def read(self, path):
            if path.endswith(".tmp"):
                raise install.TargetError("I/O error")
            return super().read(path)

    target = Mute(root)
    assert trialcard.read_record(target).kind == "damaged"
    with pytest.raises(install.InstallError):
        install.refuse_open_trial(target)


def test_a_whole_tmp_alone_is_still_a_record_and_a_damaged_record_beside_a_cut_tmp_is_still_damaged(tmp_path):
    _, target = card(tmp_path / "a", {"cxi": OLD}, tmp_record=make_record(APPLYING))
    assert trialcard.read_record(target).kind == "record"
    _, target = card(tmp_path / "b", {"cxi": OLD}, record=b"junk", tmp_record=make_record(APPLYING)[:40])
    assert trialcard.read_record(target).kind == "damaged"
