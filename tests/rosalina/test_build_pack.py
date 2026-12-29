"""PACK-1 step 4: the `--pack` option of rosalina-mcp/build.sh. No toolchain: `build.sh lib` reads the flags and defines names."""

import re
import subprocess
from pathlib import Path

import pytest

from tests.rosalina.test_build_number import env, make_tree, sh  # noqa: F401  (env is a fixture)

BUILD = Path(__file__).resolve().parents[2] / "rosalina-mcp" / "build.sh"


def names(env, tree, *flags):
    script = 'set -eu; set -- lib "$@"; . "$0"; printf "NAME=%s SET=%s PACK=%s\\n" "$NAME" "$SET" "$PACK"'
    done = subprocess.run(["sh", "-c", script, str(tree / "rosalina-mcp" / "build.sh"), *flags], cwd=env["work"], env=env["env"],
                          capture_output=True, text=True, timeout=60)
    return done


def test_without_the_option_the_build_is_named_release_and_pack_is_off(env, tmp_path):
    done = names(env, make_tree(tmp_path / "t"))
    assert done.returncode == 0 and "NAME=release SET=release PACK=0" in done.stdout, done.stderr


def test_the_option_names_the_build_release_pack_so_it_never_overwrites_the_install_pair(env, tmp_path):
    done = names(env, make_tree(tmp_path / "t"), "--pack")
    assert done.returncode == 0 and "NAME=release-pack SET=release PACK=1" in done.stdout, done.stderr
    text = BUILD.read_text(encoding="utf-8")
    assert 'if [ "$MEASURE" = 0 ] && [ "$PACK" = 0 ]; then\n            cp "$OUT/rosalina-$NAME.cxi" "$OUT/rosalina.cxi"' in text


@pytest.mark.parametrize("other", [["--debug"], ["--debug=h1c"], ["--stock"], ["--measure-launch"], ["--drill", "0x1000"]])
def test_the_option_is_for_a_plain_release_build_only(env, tmp_path, other):
    done = names(env, make_tree(tmp_path / "t"), "--pack", *other)
    assert done.returncode != 0 and "--pack is for a plain release build only" in done.stderr, done.stderr


def test_the_option_is_not_passed_on_to_the_pc_unless_given():
    text = BUILD.read_text(encoding="utf-8")
    assert '[ "$PACK" = 0 ] || flags="$flags --pack"' in text
    assert re.search(r"^STEP=all; .*PACK=0;", text, re.M)  # off unless the flag is read


def test_the_manifest_gets_the_pack_field_only_when_the_option_is_used():
    text = BUILD.read_text(encoding="utf-8")
    assert 'packfields=""' in text and text.index('packfields=""') < text.index('    if [ "$PACK" = 1 ]; then')
    assert text.count('--json-field pack=') == 1 and text.count("$drillfields $numfields $packfields") == 1
    # repack runs after the link (the cxi exists) and before the size check
    assert text.index("threeds_mcp.rosalina.repack") < text.index('python3 -m threeds_mcp.rosalina.cxi check "$BASE"')


def test_a_refused_repack_stops_the_build_and_leaves_the_linked_file_alone():
    text = BUILD.read_text(encoding="utf-8")
    line = next(l for l in text.splitlines() if "threeds_mcp.rosalina.repack" in l)
    assert '|| die "repack refused' in line
    assert text.index('|| die "repack refused') < text.index('mv "$OUT/pack-$NAME.cxi.tmp" "$BASE"')


# AU3a G2: the one debug set the option accepts is "auto"; it is named debug-auto-pack
def test_g2_pack_with_the_auto_debug_set_is_accepted_and_named_debug_auto_pack(env, tmp_path):
    done = names(env, make_tree(tmp_path / "t"), "--pack", "--debug=auto")
    assert done.returncode == 0 and "NAME=debug-auto-pack SET=auto PACK=1" in done.stdout, done.stderr
    plain = names(env, make_tree(tmp_path / "u"), "--debug=auto")
    assert plain.returncode == 0 and "NAME=debug-auto " in plain.stdout, plain.stderr


# MODULE-NEXT C1 (T6): the second set the option accepts is "launch-auto"; `launch` alone is refused
def test_t6_pack_with_the_launch_auto_set_is_accepted_and_named_debug_launch_auto_pack(env, tmp_path):
    done = names(env, make_tree(tmp_path / "t"), "--pack", "--debug=launch-auto")
    assert done.returncode == 0 and "NAME=debug-launch-auto-pack SET=launch-auto PACK=1" in done.stdout, done.stderr


@pytest.mark.parametrize("other", [["--debug=launch"], ["--debug=old"], ["--debug=full"], ["--debug=auto", "--stock"]])
def test_g2_pack_with_any_other_debug_set_is_still_refused(env, tmp_path, other):
    done = names(env, make_tree(tmp_path / "t"), "--pack", *other)
    assert done.returncode != 0 and "--pack is for a plain release build only" in done.stderr, done.stderr
