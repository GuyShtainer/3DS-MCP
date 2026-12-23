"""AU4d step 3 (rows d9 and the guard check): the proof fields of a build manifest, made by the Mac around the PC build.

Every case runs in a scratch git repo with its own ``main``; the real checkout is never read. The patched upstream tree is a
scratch folder with the same shape (``sysmodules/...``)."""

import json
import re
import subprocess
from pathlib import Path

import pytest

from threeds_mcp.rosalina import provenance as pv
from threeds_mcp.rosalina.guards import check_build

RM = Path(__file__).resolve().parents[2] / "rosalina-mcp"
GIT = ["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
KEY = "11223344556677889900aabbccddeeff00112233445566778899aabbccddeeff"
BASE = {"debug_switches": ["MCP_AUTO_UPDATE"], "pack": {"saved": 1}, "host_tests": "ran", "frozen_missing": [], "frozen_key": KEY,
        "build_number": 267, "sha256": "ab" * 32}


def git(repo, *args):
    return subprocess.run([*GIT, *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


class Scene:
    """A scratch checkout on main, its patched upstream tree, a fetch stamp and a manifest."""

    def __init__(self, root: Path):
        self.repo, self.up, self.out = root / "repo", root / "up", root / "out"
        for folder in ("rosalina-mcp/src", "threeds_mcp", "tests/link", "rosalina-mcp/out"):
            (self.repo / folder).mkdir(parents=True)
        (self.repo / "rosalina-mcp/src/core.c").write_text("int a;\n")
        (self.repo / "threeds_mcp/m.py").write_text("x = 1\n")
        (self.repo / "tests/link/t.py").write_text("y = 1\n")
        (self.repo / ".gitignore").write_text("rosalina-mcp/out/\n")
        git(self.repo, "init", "-q", "-b", "main")
        git(self.repo, "add", ".")
        git(self.repo, "commit", "-q", "-m", "c1")
        (self.up / "sysmodules/rosalina/source").mkdir(parents=True)
        (self.up / "sysmodules/rosalina/source/a.c").write_bytes(b"int a;\n")
        (self.up / "sysmodules/rosalina/build").mkdir()
        (self.up / "sysmodules/rosalina/build/a.o").write_bytes(b"obj1")  # build output: never part of the fingerprint
        self.out.mkdir()
        self.manifest = self.out / "MANIFEST-x.json"
        self.manifest.write_text(json.dumps(BASE, indent=2, sort_keys=True) + "\n")
        self.before_file = self.out / "before.json"
        self.stamp_file = self.out / "fetch-stamp.env"

    def fetch(self) -> None:
        """What `build.sh fetch` writes: the check before the copy, the fingerprint after it."""
        snap = pv.snapshot(self.repo)
        self.write_stamp(snap.head, "yes" if snap.sound() else "no", pv.fingerprint(self.up))

    def write_stamp(self, head: str, clean: str, tree: str | None) -> None:
        lines = ["STAMP_COMMIT=abc", "STAMP_MODE=patched"]
        if head is not None:
            lines += [f"STAMP_HEAD={head}", f"STAMP_CLEAN={clean}"]
        if tree is not None:
            lines.append(f"STAMP_TREE={tree}")
        self.stamp_file.write_text("\n".join(lines) + "\n")

    def before(self) -> None:
        assert pv.main(["before", str(self.before_file), "--repo", str(self.repo), "--upstream", str(self.up)]) == 0

    def stamp(self, link: str = "ran") -> dict:
        assert pv.main(["stamp", str(self.manifest), str(self.before_file), "--link-tests", link, "--repo", str(self.repo),
                        "--upstream", str(self.up), "--fetch-stamp", str(self.stamp_file)]) == 0
        return json.loads(self.manifest.read_text())

    def run(self, link: str = "ran") -> dict:
        self.fetch()
        self.before()
        return self.stamp(link)


@pytest.fixture
def scene(tmp_path):
    return Scene(tmp_path)


def other_fields_equal(got: dict) -> None:
    assert {k: v for k, v in got.items() if k not in ("source_commit", "tree_clean", "link_tests")} == BASE


def test_d9_a_clean_checkout_on_main_with_the_fetched_tree_is_yes_and_nothing_else_changes(scene):
    (scene.repo / "rosalina-mcp/out/junk.txt").write_text("ignored files do not count\n")
    got = scene.run()
    assert got["tree_clean"] == "yes" and got["source_commit"] == git(scene.repo, "rev-parse", "HEAD") and got["link_tests"] == "ran"
    other_fields_equal(got)
    assert sorted(p.name for p in scene.out.iterdir()) == ["MANIFEST-x.json", "before.json", "fetch-stamp.env"]  # no temp file left
    assert scene.run("skipped")["link_tests"] == "skipped"


def untracked_after(s):
    (s.repo / "rosalina-mcp/src/new.c").write_text("int b;\n")


def off_main(s):
    git(s.repo, "checkout", "-q", "-b", "feature")
    (s.repo / "threeds_mcp/m.py").write_text("x = 2\n")
    git(s.repo, "commit", "-q", "-am", "c2")


def head_moves(s):
    (s.repo / "threeds_mcp/m.py").write_text("x = 3\n")
    git(s.repo, "commit", "-q", "-am", "c3")  # still on main, a different HEAD


def one_byte_after_fetch(s):
    (s.up / "sysmodules/rosalina/source/a.c").write_bytes(b"int b;\n")


@pytest.mark.parametrize("name", ["untracked", "off_main", "head_moved", "stamp_head", "dirty_at_fetch", "upstream_byte_before",
                                  "upstream_byte_after", "stamp_without_lines"])
def test_d9_each_break_makes_tree_clean_no(scene, name):
    if name == "untracked":
        scene.fetch(); scene.before(); untracked_after(scene)
    elif name == "off_main":
        off_main(scene); scene.fetch(); scene.before()
    elif name == "head_moved":
        scene.fetch(); scene.before(); head_moves(scene)
    elif name == "stamp_head":
        scene.fetch(); scene.write_stamp("0" * 40, "yes", pv.fingerprint(scene.up)); scene.before()
    elif name == "dirty_at_fetch":  # dirty when fetch looked, clean again afterwards
        (scene.repo / "rosalina-mcp/src/core.c").write_text("int dirty;\n")
        scene.fetch()
        git(scene.repo, "checkout", "--", "rosalina-mcp/src/core.c")
        scene.before()
    elif name == "upstream_byte_before":
        scene.fetch(); one_byte_after_fetch(scene); scene.before()
    elif name == "upstream_byte_after":
        scene.fetch(); scene.before(); one_byte_after_fetch(scene)
    else:  # an old fetch: no STAMP_HEAD, STAMP_CLEAN or STAMP_TREE
        scene.write_stamp(None, "", None); scene.before()
    got = scene.stamp()
    assert got["tree_clean"] == "no" and got["link_tests"] == "ran"
    other_fields_equal(got)


def test_a_build_folder_of_the_upstream_tree_never_counts(scene):
    scene.fetch()
    (scene.up / "sysmodules/rosalina/build/a.o").write_bytes(b"obj2")
    scene.before()
    assert scene.stamp()["tree_clean"] == "yes"


def test_the_command_line_prints_the_fetch_lines_and_the_fingerprint(scene):
    run = lambda *a: subprocess.run(["python3", "-m", "threeds_mcp.rosalina.provenance", *a], cwd=RM.parent, capture_output=True, text=True)
    head = run("fetch-head", "--repo", str(scene.repo))
    assert head.returncode == 0 and head.stdout.split() == [f"STAMP_HEAD={git(scene.repo, 'rev-parse', 'HEAD')}", "STAMP_CLEAN=yes"]
    fp = run("fingerprint", str(scene.up))
    assert fp.returncode == 0 and fp.stdout.strip() == pv.fingerprint(scene.up)
    assert run("fingerprint", str(scene.up / "nope")).returncode == 2


def test_a_damaged_before_file_or_a_bad_link_value_is_refused_and_the_manifest_is_left_alone(scene):
    scene.fetch()
    scene.before_file.write_text("{broken")
    args = ["stamp", str(scene.manifest), str(scene.before_file), "--link-tests", "ran", "--repo", str(scene.repo), "--upstream", str(scene.up),
            "--fetch-stamp", str(scene.stamp_file)]
    before_text = scene.manifest.read_text()
    assert pv.main(args) == 2 and scene.manifest.read_text() == before_text


def test_a_stamped_manifest_passes_the_guards_build_check_and_each_missing_proof_is_refused(scene):
    got = scene.run()
    assert check_build(got, 267) is None
    assert pv.stamp_manifest(scene.manifest, scene.before_file, "skipped", scene.repo, scene.up, scene.stamp_file) is True
    refusal = check_build(json.loads(scene.manifest.read_text()), 267)
    assert refusal is not None and refusal.code == "link_tests"
    scene.fetch(); scene.before(); untracked_after(scene)
    scene.stamp()
    refusal = check_build(json.loads(scene.manifest.read_text()), 267)
    assert refusal is not None and refusal.code == "not_committed_source"


# ---- build.sh: the flag, the order of the steps, the manifest list --------------------------------------------------------------

TEXT = (RM / "build.sh").read_text(encoding="utf-8")


def test_build_sh_runs_the_link_tests_before_the_pc_and_stamps_before_the_copy_to_manifest_json():
    pc = TEXT[TEXT.index("do_pc() {"):]
    order = [pc.index(s) for s in ("provenance before", 'pytest -q tests/link', 'die "tests/link failed', 'python3 "$PCB"', "provenance stamp",
                                   'cp "$OUT/MANIFEST-$NAME.json" "$OUT/MANIFEST.json"')]
    assert order == sorted(order)
    assert "--link-tests" not in re.search(r'flags=""; .*', pc).group(0) and 'flags="$flags --link-tests"' not in pc  # not passed to the PC
    assert '--link-tests "$link"' in pc and "link=skipped" in pc and "link=ran" in pc


def test_build_sh_never_sends_the_macs_own_host_test_programs_to_the_pc():
    sent = TEXT[TEXT.index('LIST="$OUT/pc.list"'):TEXT.index('> "$LIST"')]
    assert "rosalina-mcp/host " in sent  # the folder goes whole, so its build outputs need their own lines
    assert "'!rosalina-mcp/host/build/*'" in sent and "'!rosalina-mcp/host/build-san/*'" in sent


def test_build_sh_fetch_writes_the_three_stamp_lines_and_the_flag_is_known():
    fetch = TEXT[TEXT.index("do_fetch() {"):TEXT.index("check_toolchain()")]
    assert "fetch-head" in fetch and "STAMP_TREE=" in fetch and fetch.index("fetch-head") < fetch.index('cp -R "$RM/src/."')
    assert fetch.index('cp -R "$RM/src/."') < fetch.index("fingerprint")
    done = subprocess.run(["sh", str(RM / "build.sh"), "number", "--link-tests", "--bogus"], capture_output=True, text=True, timeout=60)
    assert "unknown flag --bogus" in done.stderr  # --link-tests itself parsed without complaint
