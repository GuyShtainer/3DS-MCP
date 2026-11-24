"""tools/public_check.sh section 9 (R14b): the IP consult's checks (g) to (m) and the new banned words.

Each test builds a throwaway git repo in tmp_path and runs the script with bash, in every mode that can see the case (a commit
message is only seen by --history). Ids, addresses and magics are made up and built at run time, so this file holds none.
"""

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "tools" / "public_check.sh"
GOOD = "Guy Shtainer"
GOOD_MAIL = "293649481+GuyShtainer@users.noreply.github.com"
OWN = "000400000F3DE700"
FILE_MODES = ("--staged", "--tree", "--history")
# Built at run time: this file never holds an id-shaped or address-shaped token itself.
FOREIGN = "0004" + "0000" + "1122" + "3344"
FOREIGN_UP = FOREIGN.upper()
FAKE = "0004" + "0002" + "AABB" + "CCDD"
PUBLIC = "0004" + "000E" + "0102" + "0304"
ADDR8 = "0x" + "08123456"
ADDR6 = "0x" + "100000"
LISTED = "0x" + "FFFF" + "FFFF"
HIRAGANA = "あり"
KANJI = "漢字"
CODE_LIST_HOST = "https://example.invalid/" + "cheat" + "s/list"


def git(repo, *args):
    env = {"GIT_AUTHOR_NAME": GOOD, "GIT_AUTHOR_EMAIL": GOOD_MAIL, "GIT_COMMITTER_NAME": GOOD,
           "GIT_COMMITTER_EMAIL": GOOD_MAIL, "HOME": str(repo), "PATH": "/usr/bin:/bin:/usr/local/bin:/opt/homebrew/bin"}
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env).stdout


@pytest.fixture
def repo(tmp_path):
    r = tmp_path / "r"
    r.mkdir()
    git(r, "init", "-q", "-b", "main")
    git(r, "config", "user.name", GOOD)
    git(r, "config", "user.email", GOOD_MAIL)
    for f in ("README.md", "STATUS.md", "LICENSE"):
        (r / f).write_text("ok\n")
    (r / "tools").mkdir()
    (r / "tools" / "own_title_ids.txt").write_text(f"# ours\n{OWN}  # the test app\n")
    (r / "tools" / "r14_msg_constants.txt").write_text(f"# listed\n{LISTED}   # a sentinel\n")
    (r / "deny.txt").write_text("literal:zz-no-such-private-value-zz\n")
    (r / ".git" / "info" / "exclude").write_text("deny.txt\n")
    return r


def put(repo, rel, data):
    p = repo / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data if isinstance(data, bytes) else data.encode())


def commit(repo, msg="c"):
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", msg)


def run(repo, mode):
    env = {"PATH": os.environ["PATH"], "THREEDS_MCP_DENYLIST": str(repo / "deny.txt"), "HOME": str(repo)}
    p = subprocess.run(["bash", str(SCRIPT), mode], cwd=repo, capture_output=True, text=True, env=env)
    return p.returncode, p.stdout + p.stderr


def fails(repo, mode, tag, secret=None):
    rc, out = run(repo, mode)
    assert rc == 1 and f"R14b {tag}" in out, (mode, out)
    if secret:
        assert secret.lower() not in out.lower(), "a hit must be listed by file:line, never by value"
    return out


def passes(repo, mode):
    rc, out = run(repo, mode)
    assert rc == 0, (mode, out)


def container(at):
    data = bytearray(b"\x00" * (at + 16))
    data[at:at + 4] = b"DISA"
    return bytes(data)


# ---- (g) saves ----
@pytest.mark.parametrize("mode", FILE_MODES)
def test_g_renamed_save_with_container_magic_at_byte_0_fails(repo, mode):
    put(repo, "docs/notes.dat", container(0))
    commit(repo)
    assert "docs/notes.dat" in fails(repo, mode, "g")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_g_diff_magic_at_byte_0x100_fails(repo, mode):
    data = bytearray(container(0x100))
    data[0x100:0x104] = b"DIFF"
    put(repo, "x/readme.txt", bytes(data))
    commit(repo)
    assert "x/readme.txt" in fails(repo, mode, "g")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_g_kit_manifest_first_line_fails(repo, mode):
    put(repo, "docs/m.txt", "3ds-mcp-kit-manifest 1\nfile a\n")
    commit(repo)
    assert "docs/m.txt" in fails(repo, mode, "g")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_g_pulled_copy_path_fails(repo, mode):
    put(repo, "saves/" + "0123456789abcdef" + "/3/data.txt", "x\n")
    commit(repo)
    assert "saves/" in fails(repo, mode, "g")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_g_a_magic_not_at_those_places_passes(repo, mode):
    put(repo, "docs/ok.txt", b"xDISA" + b"\x00" * 300 + b"DISA")  # at 1 and 305, not 0 or 0x100
    put(repo, "docs/second.txt", "a line\n3ds-mcp-kit-manifest 1\n")  # not the first line
    put(repo, "saves/readme.txt", "no folder shape\n")
    commit(repo)
    passes(repo, mode)


@pytest.mark.parametrize("mode", FILE_MODES)
def test_g_an_allow_line_excuses_the_blob(repo, mode):
    put(repo, "docs/notes.dat", container(0))
    sha = git(repo, "hash-object", "docs/notes.dat").strip()
    put(repo, "tools/public_allow.txt", f"docs/notes.dat {sha}\n")
    commit(repo)
    passes(repo, mode)


# ---- (h) 0x addresses in messages and word files ----
def test_h_unlisted_address_in_a_message_fails(repo):
    commit(repo, f"fix: the table starts at {ADDR8}")
    fails(repo, "--history", "h", ADDR8)


def test_h_six_digit_address_in_a_message_fails(repo):
    commit(repo, f"note {ADDR6} is the base")
    fails(repo, "--history", "h", ADDR6)


@pytest.mark.parametrize("mode", FILE_MODES)
def test_h_address_in_readme_fails(repo, mode):
    put(repo, "README.md", f"The code sits at {ADDR8}.\n")
    commit(repo)
    assert "README.md:1" in fails(repo, mode, "h", ADDR8)


@pytest.mark.parametrize("mode", FILE_MODES)
def test_h_listed_constant_passes_but_a_longer_token_does_not(repo, mode):
    put(repo, "README.md", f"Returns {LISTED} for none, and (case-blind) {LISTED.lower().replace('0x', '0X')}.\n")
    commit(repo, f"a message naming {LISTED}")
    passes(repo, mode)
    put(repo, "STATUS.md", f"the id {LISTED}00000000\n")
    commit(repo)
    fails(repo, mode, "h")


def test_h_a_short_value_and_a_non_word_file_pass(repo):
    put(repo, "README.md", "flag 0x1F and 0x12345 here\n")
    put(repo, "docs/design.md", f"an address {ADDR8} in a design doc is R14 (a) and (e)'s business, not (h)'s\n")
    commit(repo, "a message with 0x1234 only")
    for mode in FILE_MODES:
        passes(repo, mode)


# ---- (j) title ids ----
@pytest.mark.parametrize("mode", FILE_MODES)
@pytest.mark.parametrize("form", ["plain", "0x", "upper"])
def test_j_foreign_shaped_id_fails(repo, mode, form):
    token = {"plain": FOREIGN, "0x": "0x" + FOREIGN, "upper": FOREIGN_UP.replace("0X", "0x").upper()}[form]
    put(repo, "docs/notes.md", f"the title {token} is used\n")
    commit(repo)
    assert "docs/notes.md" in fails(repo, mode, "j", FOREIGN)


def test_j_foreign_id_in_a_message_fails(repo):
    commit(repo, f"a recipe for {FOREIGN}")
    fails(repo, "--history", "j", FOREIGN)


@pytest.mark.parametrize("mode", FILE_MODES)
def test_j_fake_public_and_own_ids_pass(repo, mode):
    put(repo, "tools/r14_fake_ids.txt",
        f"# kinds\nfake {FAKE}   # tests/x.py\npublic 0x{PUBLIC} a public homebrew app, its release page\n")
    put(repo, "docs/notes.md", f"{FAKE} 0x{FAKE.lower()} {PUBLIC.lower()} {OWN}\n")
    commit(repo, f"a message about {FAKE}")
    passes(repo, mode)


@pytest.mark.parametrize("mode", FILE_MODES)
def test_j_a_malformed_list_line_fails(repo, mode):
    put(repo, "tools/r14_fake_ids.txt", f"public {PUBLIC}\n")  # no source
    commit(repo)
    fails(repo, mode, "j")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_j_other_title_classes_and_short_numbers_pass(repo, mode):
    put(repo, "docs/notes.md", "00040010" + "11223344 and 0005" + "0000" + "11223344 and 0004" + "0000" + "1122\n")
    commit(repo)
    passes(repo, mode)


# ---- (k) code-list URLs ----
@pytest.mark.parametrize("mode", FILE_MODES)
def test_k_code_list_url_fails(repo, mode):
    put(repo, "docs/links.md", f"see {CODE_LIST_HOST} for lists\n")
    commit(repo)
    assert "docs/links.md:1" in fails(repo, mode, "k")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_k_the_marker_does_not_excuse_it(repo, mode):
    put(repo, "docs/links.md", f"see {CODE_LIST_HOST} public-check: allow\n")
    commit(repo)
    fails(repo, mode, "k")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_k_an_ordinary_url_passes(repo, mode):
    put(repo, "docs/links.md", "see https://example.invalid/docs/readme and www.example.invalid/cheats-free\n")
    commit(repo)
    passes(repo, mode)


# ---- (l) commerce ----
@pytest.mark.parametrize("mode", FILE_MODES)
@pytest.mark.parametrize("where", ["FUNDING.yml", ".github/FUNDING.yml"])
def test_l_funding_file_fails(repo, mode, where):
    put(repo, where, "github: someone\n")
    commit(repo)
    assert where in fails(repo, mode, "l")


@pytest.mark.parametrize("mode", FILE_MODES)
@pytest.mark.parametrize("word", ["donate", "Donation", "sponsor", "Patreon", "ko-fi", "PayPal", "buy me a coffee"])
def test_l_commerce_word_in_readme_fails(repo, mode, word):
    put(repo, "README.md", f"Please {word} today.\n")
    commit(repo)
    fails(repo, mode, "l")


# ---- (m) kana and CJK ----
@pytest.mark.parametrize("mode", FILE_MODES)
@pytest.mark.parametrize("text", [HIRAGANA, KANJI, "カタ"])
def test_m_kana_or_kanji_in_readme_fails(repo, mode, text):
    put(repo, "README.md", f"A line with {text} in it\n")
    commit(repo)
    assert "README.md:1" in fails(repo, mode, "m")


@pytest.mark.parametrize("mode", FILE_MODES)
def test_m_accents_arrows_and_dashes_pass(repo, mode):
    put(repo, "README.md", "café → next — done ✓\n")
    put(repo, "docs/x.md", f"{KANJI} outside the word files is not (m)'s business\n")
    commit(repo)
    passes(repo, mode)


# ---- the new banned words ----
NEW_WORDS = ["save editor", "save editors", "mod your games", "unlock", "unlocks", "unlocked", "unlocking", "infinite", "infinitely",
             "god mode", "god modes", "max out", "maxes out", "maxed out", "maxing out", "hack", "hacks", "hacked", "hacking"]


@pytest.mark.parametrize("mode", FILE_MODES)
@pytest.mark.parametrize("word", NEW_WORDS)
def test_new_banned_word_in_readme_fails(repo, mode, word):
    put(repo, "README.md", f"It will {word} everything.\n")
    commit(repo)
    rc, out = run(repo, mode)
    assert rc == 1 and "banned word" in out and "README.md:1" in out, (mode, out)


@pytest.mark.parametrize("mode", FILE_MODES)
def test_words_inside_other_words_pass(repo, mode):
    put(repo, "README.md", "A hackathon, an unlockable door and a maxim: none of these.\n")
    put(repo, "docs/x.md", "we hack and unlock in a design doc, which is not a word file\n")
    commit(repo)
    passes(repo, mode)


@pytest.mark.parametrize("mode", FILE_MODES)
def test_a_clean_repo_passes(repo, mode):
    commit(repo)
    passes(repo, mode)
