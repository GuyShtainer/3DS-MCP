"""SA-1: the scope rule of standing approval (PLAN 3.9 item 6 and the fact table, safety rules S3 and S9)."""

from __future__ import annotations

import copy
from dataclasses import replace

import pytest

from threeds_mcp.standing.scope import (
    ALLOWED_CLASSES,
    PinnedEntry,
    Standing,
    StandingBlock,
    allows,
)

FAKE_TID = "000400000F3DE7E0"  # listed in tools/r14_fake_ids.txt
OTHER_TID = "0004000000AABBCC"  # listed in tools/r14_fake_ids.txt
DIGEST = "ab" * 32
OTHER_DIGEST = "cd" * 32
SAVE = "/3ds/fake/save.bin"
TOKEN = "client-token-1"
UNTIL = 1000.0


def make_standing(**changes) -> Standing:
    entry = PinnedEntry(digest=DIGEST, title_id=FAKE_TID, saves=(SAVE,))
    base = Standing(
        id="1a2b3c4d",
        client_token=TOKEN,
        classes=frozenset({"install_own", "save_own"}),
        pinned=(entry,),
        until=UNTIL,
    )
    return replace(base, **changes)


def install_obj() -> dict:
    return {
        "class": "install_own",
        "manifest_digest": DIGEST,
        "title_id": FAKE_TID,
        "facts": {
            "cia_title_id": FAKE_TID,
            "slot": "owned",
            "save_size": 0,
            "nocrypto": True,
            "seed": False,
            "vet": "clean",
            "c10_hits": 0,
        },
    }


def save_obj() -> dict:
    return {
        "class": "save_own",
        "manifest_digest": DIGEST,
        "title_id": FAKE_TID,
        "facts": {"paths": [SAVE], "owned": True, "running": False},
    }


def ask(obj: dict, standing: Standing | None = None, **kw) -> str | None:
    block = StandingBlock.parse(obj)
    assert block is not None
    args = {"now": 10.0, "latched": False, "client_token": TOKEN}
    args.update(kw)
    return allows(standing or make_standing(), block, **args)


def test_allowed_classes_are_exactly_two() -> None:
    assert ALLOWED_CLASSES == frozenset({"install_own", "save_own"})  # S9


def test_both_good_blocks_are_auto_yes() -> None:
    assert ask(install_obj()) is None
    assert ask(save_obj()) is None


def test_slot_absent_is_allowed() -> None:
    obj = install_obj()
    obj["facts"]["slot"] = "absent"
    assert ask(obj) is None


# ---- parse ----

def test_parse_returns_a_block() -> None:
    block = StandingBlock.parse(install_obj())
    assert block is not None
    assert block.klass == "install_own"
    assert block.manifest_digest == DIGEST
    assert block.title_id == FAKE_TID


@pytest.mark.parametrize("bad", [None, [], "x", 3, ()])
def test_parse_rejects_non_objects(bad) -> None:
    assert StandingBlock.parse(bad) is None


@pytest.mark.parametrize("key", ["class", "manifest_digest", "title_id", "facts"])
def test_parse_rejects_a_missing_top_field(key) -> None:
    obj = install_obj()
    del obj[key]
    assert StandingBlock.parse(obj) is None


def test_parse_rejects_an_extra_top_field() -> None:
    obj = install_obj()
    obj["extra"] = 1
    assert StandingBlock.parse(obj) is None


@pytest.mark.parametrize("name", ["delete_title", "", "Install_Own", "launch", "system_data", 5, None])
def test_parse_rejects_other_classes(name) -> None:
    obj = install_obj()
    obj["class"] = name
    assert StandingBlock.parse(obj) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("manifest_digest", 5),
        ("manifest_digest", ""),
        ("manifest_digest", "zz" * 32),
        ("manifest_digest", "ab" * 31),
        ("title_id", 5),
        ("title_id", "123"),
        ("title_id", "zz" * 8),
        ("facts", []),
        ("facts", "x"),
    ],
)
def test_parse_rejects_wrong_top_types(key, value) -> None:
    obj = install_obj()
    obj[key] = value
    assert StandingBlock.parse(obj) is None


@pytest.mark.parametrize("key", ["cia_title_id", "slot", "save_size", "nocrypto", "seed", "vet", "c10_hits"])
def test_parse_rejects_a_missing_install_fact(key) -> None:
    obj = install_obj()
    del obj["facts"][key]
    assert StandingBlock.parse(obj) is None


@pytest.mark.parametrize("key", ["paths", "owned", "running"])
def test_parse_rejects_a_missing_save_fact(key) -> None:
    obj = save_obj()
    del obj["facts"][key]
    assert StandingBlock.parse(obj) is None


def test_parse_rejects_an_extra_fact() -> None:
    obj = install_obj()
    obj["facts"]["more"] = 1
    assert StandingBlock.parse(obj) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("save_size", True),
        ("save_size", "0"),
        ("save_size", 0.0),
        ("nocrypto", 1),
        ("nocrypto", "true"),
        ("seed", 0),
        ("slot", 3),
        ("vet", None),
        ("c10_hits", False),
        ("c10_hits", "0"),
        ("cia_title_id", 7),
    ],
)
def test_parse_rejects_wrong_install_fact_types(key, value) -> None:
    obj = install_obj()
    obj["facts"][key] = value
    assert StandingBlock.parse(obj) is None


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("paths", SAVE),
        ("paths", [5]),
        ("paths", None),
        ("owned", 1),
        ("owned", "yes"),
        ("running", 0),
        ("running", None),
    ],
)
def test_parse_rejects_wrong_save_fact_types(key, value) -> None:
    obj = save_obj()
    obj["facts"][key] = value
    assert StandingBlock.parse(obj) is None


def test_parse_does_not_change_its_input() -> None:
    obj = save_obj()
    before = copy.deepcopy(obj)
    StandingBlock.parse(obj)
    assert obj == before


# ---- allows: one test per condition (S3) ----

def test_latched_asks() -> None:
    assert ask(install_obj(), latched=True) == "latched"  # S10


def test_expiry_edges() -> None:
    assert ask(install_obj(), now=UNTIL - 0.001) is None  # S5
    assert ask(install_obj(), now=UNTIL) == "expired"
    assert ask(install_obj(), now=UNTIL + 5) == "expired"


def test_a_nan_on_either_side_of_the_expiry_asks() -> None:  # as-built MIN-5
    nan = float("nan")
    assert ask(install_obj(), now=nan) == "expired"
    assert ask(install_obj(), make_standing(until=nan)) == "expired"


def test_other_client_asks() -> None:
    assert ask(install_obj(), client_token="someone-else") == "wrong_client"  # S7
    assert ask(install_obj(), client_token="") == "wrong_client"


def test_empty_grant_token_never_matches() -> None:
    assert ask(install_obj(), make_standing(client_token=""), client_token="") == "wrong_client"


def test_class_not_granted() -> None:
    standing = make_standing(classes=frozenset({"save_own"}))
    assert ask(install_obj(), standing) == "class_not_granted"
    assert ask(save_obj(), standing) is None


def test_class_not_allowed_even_when_granted() -> None:
    # S9: a hand-built block of a one-way class, with the class put in the grant, is still a question.
    block = StandingBlock(
        klass="delete_title",
        manifest_digest=DIGEST,
        title_id=FAKE_TID,
        facts={},
    )
    standing = make_standing(classes=frozenset({"install_own", "save_own", "delete_title"}))
    reason = allows(standing, block, now=10.0, latched=False, client_token=TOKEN)
    assert reason == "class_not_allowed"


def test_digest_not_pinned() -> None:
    obj = install_obj()
    obj["manifest_digest"] = OTHER_DIGEST
    assert ask(obj) == "digest_not_pinned"


def test_title_id_mismatch_with_the_pinned_entry() -> None:
    obj = install_obj()
    obj["title_id"] = OTHER_TID
    obj["facts"]["cia_title_id"] = OTHER_TID
    assert ask(obj) == "title_id_mismatch"


def test_no_pinned_entries_asks() -> None:
    assert ask(install_obj(), make_standing(pinned=())) == "digest_not_pinned"


def test_digest_match_is_case_insensitive_free() -> None:
    obj = install_obj()
    obj["manifest_digest"] = DIGEST.upper()
    assert ask(obj) == "digest_not_pinned"


def test_cia_title_id_mismatch() -> None:
    obj = install_obj()
    obj["facts"]["cia_title_id"] = OTHER_TID
    assert ask(obj) == "cia_title_mismatch"


def test_slot_other_asks() -> None:
    obj = install_obj()
    obj["facts"]["slot"] = "other"
    assert ask(obj) == "slot_not_ours"


def test_unknown_slot_word_asks() -> None:
    obj = install_obj()
    obj["facts"]["slot"] = "owned "
    assert ask(obj) == "slot_not_ours"


def test_save_size_nonzero_asks() -> None:
    obj = install_obj()
    obj["facts"]["save_size"] = 1
    assert ask(obj) == "save_size"


def test_crypto_asks() -> None:
    obj = install_obj()
    obj["facts"]["nocrypto"] = False
    assert ask(obj) == "crypto"


def test_seed_asks() -> None:
    obj = install_obj()
    obj["facts"]["seed"] = True
    assert ask(obj) == "seed"


@pytest.mark.parametrize("vet", ["dirty", "", "unknown", "CLEAN"])
def test_vet_not_clean_asks(vet) -> None:
    obj = install_obj()
    obj["facts"]["vet"] = vet
    assert ask(obj) == "vet_not_clean"


@pytest.mark.parametrize("hits", [1, 2, 99, -1])
def test_c10_hits_ask(hits) -> None:
    obj = install_obj()
    obj["facts"]["c10_hits"] = hits
    assert ask(obj) == "c10_hits"


def test_save_path_not_pinned() -> None:
    obj = save_obj()
    obj["facts"]["paths"] = [SAVE, "/3ds/fake/other.bin"]
    assert ask(obj) == "path_not_pinned"


def test_save_paths_empty_asks() -> None:
    obj = save_obj()
    obj["facts"]["paths"] = []
    assert ask(obj) == "path_not_pinned"


def test_save_path_of_another_pinned_entry_does_not_count() -> None:
    other_entry = PinnedEntry(digest=OTHER_DIGEST, title_id=OTHER_TID, saves=("/3ds/other/save.bin",))
    own_entry = PinnedEntry(digest=DIGEST, title_id=FAKE_TID, saves=(SAVE,))
    standing = make_standing(pinned=(own_entry, other_entry))
    obj = save_obj()
    obj["facts"]["paths"] = ["/3ds/other/save.bin"]
    assert ask(obj, standing) == "path_not_pinned"


def test_not_owned_asks() -> None:
    obj = save_obj()
    obj["facts"]["owned"] = False
    assert ask(obj) == "not_owned"


def test_running_asks() -> None:
    obj = save_obj()
    obj["facts"]["running"] = True
    assert ask(obj) == "running"


def test_wrong_typed_facts_in_a_hand_built_block_ask() -> None:
    # A block that skipped parse still cannot pass: allows re-checks the types.
    facts = dict(install_obj()["facts"])
    facts["nocrypto"] = 1
    block = StandingBlock(klass="install_own", manifest_digest=DIGEST, title_id=FAKE_TID, facts=facts)
    reason = allows(make_standing(), block, now=10.0, latched=False, client_token=TOKEN)
    assert reason == "bad_facts"


def test_every_reason_is_a_short_word() -> None:
    reasons = {
        ask(install_obj(), latched=True),
        ask(install_obj(), now=UNTIL),
        ask(install_obj(), client_token="x"),
    }
    assert all(isinstance(r, str) and r and " " not in r for r in reasons)
