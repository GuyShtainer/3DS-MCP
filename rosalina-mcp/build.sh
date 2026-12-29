#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Rosalina-MCP build (PLAN 3.1, 3.3, 3.5). Two steps, because nothing that compiles runs on the Mac and the PC has no git:
#   build.sh fetch [flags]   Mac: clone Luma3DS into .upstream/, check out and verify LUMA_COMMIT, apply patches/series
#                            (git apply --check first), copy src/; writes out/fetch-stamp.env
#   build.sh number          Mac: print the next build number (PLAN 3.5) from the counter file of the 3ds-mcp state folder;
#                            `fetch` and `fetch --debug` call it and write STAMP_BUILD into the stamp (stock and drill take none)
#   build.sh build [flags]   PC (run by build-pc): fail unless devkitARM, libctru and gcc equal pins.env, build
#                            sysmodules/rosalina, run the checks, write this mode's outputs (below)
#   build.sh lib             sourced by tests/rosalina/test_build_number.py (`set -- lib; . build.sh`): defines the functions, runs nothing
#   build.sh [flags]         both, in order; the build step goes to the PC through tools/pc/build-pc (exit 77 = not run)
#   build.sh sets            print the debug sets the merged gate builds (SETS), on one line
# Flags: --stock (no patches, no src/)   --debug[=SET] (a debug set of the table below; bare --debug is --debug=full; exports
#        MCP_DEFINES=-DMCP_DEBUG plus one -D per switch of the set; read by patch P1)
#        --drill S (implies --stock: the file is out/rosalina-drill.cxi, S bytes rounded up to 0x200, magic NCCX)
#        --measure-launch (size only: release + MCP_LAUNCH, named release-launch, never the install pair)
#        --pack (release, --debug=auto or --debug=launch-auto only, size only: the linked file's .code is repacked by the repack tool before the size
#               check; named release-pack, or debug-<set>-pack, never the install pair; OFF in every normal build until a console has booted it;
#               like --measure-launch it deletes an existing out/rosalina.cxi and MANIFEST.json and makes no new install pair)
#        --measure-nocheats (size only: release + MCP_NO_CHEATS, named release-nocheats, never the install pair)
#        --no-host-tests (skip the host tests; the manifest says host_tests=skipped)
#        --link-tests (Mac only, in the PC step: run tests/link before the PC is asked; a failure stops the build. The flag is not passed to
#               the PC. The manifest gets link_tests=ran, or skipped without the flag, plus source_commit and tree_clean: see provenance.py)
# Mode = drill (--drill), else stock (--stock), else debug (--debug), else release. Outputs in out/, named by mode (a debug
# set is named debug-<set>):
#   rosalina-<name>.cxi   MANIFEST-<name>.json   stack-<name>.txt   nm-<name>.txt (release and debug only for the last two)
# The build step deletes this mode's outputs first, so a failed build leaves no stale file. The drill manifest records
# the drill file's size S and SHA-256 (drill_size, drill_sha256); its own sha256/size are the stock file it was cut from.
# A patched build also writes `frozen_key` and `frozen_missing` into its manifest (AUTO-UPDATE-PLAN 4.2): the SHA-256 of the
# frozen set (frozen.list) preprocessed with this build's own flags, see tools/frozen_key.py. A rule it checks that fails
# stops the build before the compile.
# After a good PC run the Mac copies rosalina-<mode>.cxi and MANIFEST-<mode>.json to out/rosalina.cxi and
# out/MANIFEST.json (the pair `3ds-mcp rosalina install` reads; a drill run makes no pair) and deletes the old pair first.
# shellcheck disable=SC2034 # the SET_* variables are read by set_members through eval
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
RM="$ROOT/rosalina-mcp"
UP="$RM/.upstream"
OUT="$RM/out"
# shellcheck disable=SC1091
. "$RM/pins.env"
SIZE_CAP=${SIZE_CAP_OVERRIDE:-$SIZE_CAP}

# The debug sets (PLAN 3.5, SZ-1): one debug build per sitting, holding only that sitting's tools. A set name maps to its
# variable by '-' -> '_'. A switch is off when it is not defined; the guards are #ifdef.
SET_h1c="MCP_TOOL_PROBE MCP_PROBE_NETLEVERS MCP_TOOL_HOLD MCP_SELFTEST MCP_SELFTEST_TIMING"
SET_h1b="MCP_TOOL_PROBE MCP_SELFTEST MCP_SELFTEST_TIMING MCP_SELFTEST_RADIO MCP_SELFTEST_BOOT MCP_LOSSLESS MCP_TITLES MCP_ARM"
SET_h1b_sense="MCP_TOOL_PROBE MCP_PROBE_SENSE"
SET_h1b_setsense="MCP_TOOL_PROBE MCP_PROBE_SETSENSE"                          # NH-B1: does a written sense value stay (rows N5, N6)
SET_h1c_nonet="MCP_TOOL_PROBE MCP_TOOL_HOLD MCP_SELFTEST MCP_SELFTEST_TIMING"  # fallback: h1c without T3 (PLAN 3.5 cut (3))
SET_h1c_net="MCP_TOOL_PROBE MCP_PROBE_NETLEVERS"                               # fallback: H1c-12 after step 20
SET_full="MCP_TOOL_PROBE MCP_PROBE_NETCMDS MCP_PROBE_NETLEVERS MCP_TOOL_HOLD MCP_SELFTEST MCP_SELFTEST_TIMING MCP_SELFTEST_RADIO MCP_SELFTEST_BOOT MCP_PROBE_SENSE MCP_LOSSLESS MCP_SENSORS MCP_TITLES MCP_ARM MCP_RADIO"
SET_release="MCP_LOSSLESS MCP_TITLES MCP_ARM MCP_RADIO"                        # S2-1 (R1 takes it out if the size needs the room)
SET_launch="MCP_LOSSLESS MCP_TITLES MCP_ARM MCP_LAUNCH"                      # LF-2 (LAUNCH-FIX-PLAN 6, 10): the launch sitting's debug set = release - MCP_RADIO + MCP_LAUNCH
SET_launch_close="MCP_LOSSLESS MCP_TITLES MCP_ARM MCP_LAUNCH MCP_APP_CLOSE"                                 # CLOSE-SWITCH: the launch set + the old close, for a sitting that tries it (never a release, in no default set)
SET_auto="$SET_release MCP_AUTO_UPDATE MCP_NO_CHEATS"                  # AU3a: the auto-update sitting's debug set = release + both switches (never a release, never in RELEASE_OK)
SET_old="$SET_release MCP_OLD3DS_OK"                                   # the Old consoles set (MULTI-CONSOLE 5.1): never a release, never in RELEASE_OK
# MODULE-NEXT-PLAN 1, 7: the New consoles' set = `launch` less MCP_RADIO, plus auto-update and the cheat cut; packed only fits (never a release)
SET_launch_auto="MCP_LOSSLESS MCP_TITLES MCP_ARM MCP_LAUNCH MCP_AUTO_UPDATE MCP_NO_CHEATS"
RELEASE_OK="MCP_LOSSLESS MCP_SENSORS MCP_TITLES MCP_ARM MCP_RADIO"             # the only switches a release build may hold
# MCP_LAUNCH is in no release: RELEASE_OK stays as it is until Guy picks G1 (LAUNCH-FIX-PLAN 10). `--measure-launch` builds release + MCP_LAUNCH
# only to record its size (out/*-release-launch.*; never copied to the install pair). `--measure-nocheats` does the same for
# release + MCP_NO_CHEATS (CHEAT-OUT: patch P15 leaves Luma's cheat menu out). MCP_NO_CHEATS is in no release either, and a release
# holds it exactly when it holds MCP_AUTO_UPDATE (NEEDS both ways, check_release_members).
TAGGED="MCP_TOOL_PROBE MCP_PROBE_NETCMDS MCP_PROBE_NETLEVERS MCP_PROBE_SENSE MCP_PROBE_SETSENSE MCP_TOOL_HOLD MCP_SELFTEST MCP_SELFTEST_TIMING MCP_SELFTEST_RADIO MCP_SELFTEST_BOOT MCP_OLD3DS_OK"
KNOWN_SETS="h1c h1b h1b-sense h1b-setsense h1c-nonet h1c-net full old launch launch-close auto launch-auto"
SETS="h1c h1b full old"                                # what the merged gate builds; SN-1 adds h1b-sense (review 2 N8)
NEEDS="MCP_PROBE_NETCMDS:MCP_TOOL_PROBE MCP_PROBE_NETLEVERS:MCP_TOOL_PROBE MCP_TOOL_HOLD:MCP_TOOL_PROBE MCP_PROBE_SENSE:MCP_TOOL_PROBE MCP_PROBE_SETSENSE:MCP_TOOL_PROBE MCP_SELFTEST_TIMING:MCP_SELFTEST MCP_SELFTEST_RADIO:MCP_SELFTEST MCP_SELFTEST_BOOT:MCP_SELFTEST MCP_AUTO_UPDATE:MCP_NO_CHEATS MCP_APP_CLOSE:MCP_LAUNCH"

die() { printf 'build.sh: FAIL: %s\n' "$*" >&2; exit 1; }

# The switches of a set, one line (empty for release). $1 is a set name that passed check_set.
set_members() {
    var=$(printf '%s' "$1" | tr '-' '_')
    eval "printf '%s' \"\${SET_$var:-}\""
}

# A list of switches that holds a switch of NEEDS but not the one it needs fails. $1 = a name for the message, $2 = the switches.
check_needs() {
    for pair in $NEEDS; do
        have=${pair%%:*}; need=${pair##*:}
        case " $2 " in *" $have "*) case " $2 " in *" $need "*) ;; *) die "$1 holds $have but not $need" ;; esac ;; esac
    done
}

# Fails before any fetch on an unknown or empty set name, or a set whose switch lacks the one it needs.
check_set() { # $1 = set name
    case "$1" in ''|*[!a-z0-9-]*) die "debug set '$1' is not a name of [a-z0-9-]+ (known: $KNOWN_SETS)" ;; esac
    case " $KNOWN_SETS " in *" $1 "*) ;; *) die "unknown debug set '$1' (known: $KNOWN_SETS)" ;; esac
    check_needs "set $1" "$(set_members "$1")"
}

# A release build holds only what RELEASE_OK allows. MCP_NO_CHEATS and MCP_AUTO_UPDATE go in together (CHEAT-OUT decision 1):
# NEEDS covers auto-update without the cut; the second loop covers the cut without auto-update.
check_release_members() {
    for m in $SET_release; do
        case " $RELEASE_OK " in *" $m "*) ;; *) die "SET_release holds $m, which a release build may not (RELEASE_OK: $RELEASE_OK)" ;; esac
    done
    check_needs "SET_release" "$SET_release"
    case " $SET_release " in *" MCP_NO_CHEATS "*) case " $SET_release " in *" MCP_AUTO_UPDATE "*) ;; *) die "SET_release holds MCP_NO_CHEATS but not MCP_AUTO_UPDATE" ;; esac ;; esac
}

STEP=all; STOCK=0; DEBUG=0; MEASURE=0; PACK=0; DRILL=0; SETNAME=""; HOST_TESTS=1; LINK_TESTS=0
case "${1:-}" in fetch|build|number|lib|sets) STEP=$1; shift ;; esac
while [ $# -gt 0 ]; do
    case "$1" in
        --stock) STOCK=1 ;;
        --debug) DEBUG=1; SETNAME=full ;;
        --debug=*) DEBUG=1; SETNAME=${1#--debug=}; check_set "$SETNAME" ;;
        --measure-launch) [ "$MEASURE" = 0 ] || die "two --measure flags"; MEASURE=launch ;;
        --measure-nocheats) [ "$MEASURE" = 0 ] || die "two --measure flags"; MEASURE=nocheats ;;
        --pack) PACK=1 ;;
        --no-host-tests) HOST_TESTS=0 ;;
        --link-tests) LINK_TESTS=1 ;;
        --drill) [ $# -ge 2 ] || die "--drill needs a size"; DRILL=$2; STOCK=1; shift ;;
        *) die "unknown flag $1" ;;
    esac
    shift
done
MODE=patched; [ "$STOCK" = 1 ] && MODE=stock
# AU3a: --pack also goes with --debug=auto and launch-auto (they do not fit without it), never with another debug set
[ "$PACK" = 0 ] || { [ "$STOCK" = 0 ] && [ "$MEASURE" = 0 ] && [ "$DRILL" = 0 ] && { [ "$DEBUG" = 0 ] || [ "$SETNAME" = auto ] || [ "$SETNAME" = launch-auto ]; } || die "--pack is for a plain release build only (or --debug=auto or launch-auto)"; }
[ "$DEBUG" = 0 ] || check_set "$SETNAME"
# SET = what the stamp and the manifest call this build; MEMBERS = the -D switches it compiles with (patched builds only)
MEMBERS=""
if [ "$DRILL" != 0 ]; then NAME=drill; SET=drill
elif [ "$STOCK" = 1 ]; then NAME=stock; SET=stock
elif [ "$DEBUG" = 1 ]; then NAME="debug-$SETNAME"; [ "$PACK" = 0 ] || NAME="debug-$SETNAME-pack"; SET=$SETNAME; MEMBERS=$(set_members "$SETNAME")
elif [ "$PACK" = 1 ]; then NAME=release-pack; SET=release; MEMBERS=$SET_release; [ "$STEP" = lib ] || [ "$STEP" = sets ] || check_release_members
elif [ "$MEASURE" = launch ]; then NAME=release-launch; SET=release-launch; MEMBERS="$SET_release MCP_LAUNCH"
elif [ "$MEASURE" = nocheats ]; then NAME=release-nocheats; SET=release-nocheats; MEMBERS="$SET_release MCP_NO_CHEATS"
else NAME=release; SET=release; MEMBERS=$SET_release; [ "$STEP" = lib ] || [ "$STEP" = sets ] || check_release_members; fi
# shellcheck disable=SC2086 # $MEMBERS is a word list on purpose
SWITCHES_JSON=$(printf '%s\n' $MEMBERS | sort | python3 -I -c 'import json,sys; print(json.dumps([l.strip() for l in sys.stdin if l.strip()]))')
# PLAN 3.5: until sitting H0 has measured the cap, the probe (debug) build is judged against the first drill size
# (stock + 96 KB), not the stock size. SIZE_CAP_OVERRIDE still wins.
if [ "$MODE" = patched ] && [ "$DEBUG" = 1 ] && [ -z "${SIZE_CAP_OVERRIDE:-}" ]; then SIZE_CAP=$PROBE_CAP; fi

# PLAN 3.5: one build number per patched fetch, from one counter file per Mac user (same rule as config.state_dir():
# THREEDS_MCP_STATE_DIR when set and not empty, else ~/.local/state/3ds-mcp). The file holds the last number given out;
# the first one given is 2 (session.h keeps 1 for host builds). A mkdir lock guards read, add one, write. Prints the number.
# It is a subshell on purpose: its traps die with it, so `build.sh all` (fetch, then the PC build, one shell) never fires
# the release again later. A missing counter continues after the highest valid build_number of out/MANIFEST.json, MANIFEST-release.json and
# MANIFEST-debug.json and every MANIFEST-debug-<set>.json (PLAN 3.5 "Which manifests").
# BUILD_NUMBER_LOCK_WAIT is the seconds to wait for the lock (default 10; the tests shorten it).
do_number() (
    dir=${THREEDS_MCP_STATE_DIR:-}; [ -n "$dir" ] || dir=$HOME/.local/state/3ds-mcp
    counter=$dir/rosalina-build-number
    LOCK=$counter.lock
    # shellcheck disable=SC2174 # -m on the deepest folder only is meant: parents keep the default mode
    mkdir -p -m 700 "$dir" || die "cannot make $dir"
    waited=0; limit=${BUILD_NUMBER_LOCK_WAIT:-10}
    until mkdir "$LOCK" 2> /dev/null; do
        [ "$waited" -lt "$limit" ] || die "build counter locked: $LOCK; remove it if no fetch is running"
        sleep 1; waited=$((waited + 1))
    done
    trap 'rmdir "$LOCK"' EXIT
    trap 'exit 1' INT TERM HUP
    last=1
    if [ -f "$counter" ]; then
        last=$(cat "$counter")
        case "$last" in ''|*[!0-9]*|0*) die "$counter does not hold a number" ;; esac
    else
        # a wiped state folder must not repeat the last build's number: continue after the highest valid one of the three manifests
        seen=$(python3 -I -c 'import json,sys
best = ""
for path in sys.argv[1:]:
    try:
        n = json.load(open(path)).get("build_number")
    except Exception:
        continue
    if isinstance(n, int) and not isinstance(n, bool) and 2 <= n <= 65535 and (best == "" or n > best):
        best = n
print(best)' "$OUT/MANIFEST.json" "$OUT/MANIFEST-release.json" "$OUT/MANIFEST-debug.json" "$OUT/MANIFEST-release-pack.json" "$OUT"/MANIFEST-debug-*.json) || seen=""
        [ -z "$seen" ] || last=$seen
    fi
    [ "$last" -lt 65535 ] || die "build number counter is at 65535 (a u16); it never wraps: see PLAN 3.5"
    next=$((last + 1))
    printf '%s\n' "$next" > "$counter.tmp.$$" || die "cannot write $counter.tmp.$$"
    mv -f "$counter.tmp.$$" "$counter" || die "cannot replace $counter"
    printf '%s\n' "$next"
)

do_fetch() {
    [ -d "$UP/.git" ] || git clone -q "$LUMA_URL" "$UP"
    git -C "$UP" reset -q --hard
    git -C "$UP" clean -qfdx
    git -C "$UP" checkout -q --detach "$LUMA_COMMIT"
    # AU4d: what the Mac's checkout was before the copy (the PC has no .git); STAMP_TREE is taken after the copy, below
    stamp_head=$(PYTHONPATH="$ROOT" python3 -m threeds_mcp.rosalina.provenance fetch-head --repo "$ROOT") || die "provenance fetch-head failed"
    [ "$(git -C "$UP" rev-parse HEAD)" = "$LUMA_COMMIT" ] || die "HEAD is not $LUMA_COMMIT"
    [ "$(git -C "$UP" rev-parse "$LUMA_TAG^{commit}")" = "$LUMA_COMMIT" ] || die "tag $LUMA_TAG is not $LUMA_COMMIT"
    if [ "$STOCK" = 0 ]; then
        while read -r patch; do
            case "$patch" in ''|'#'*) continue ;; esac
            git -C "$UP" apply --check "$RM/patches/$patch" || die "patch $patch does not apply"
            git -C "$UP" apply "$RM/patches/$patch" || die "patch $patch failed"
        done < "$RM/patches/series"
        if [ -d "$RM/src" ]; then
            grep -q "\"Rosalina-MCP $BUILD_NAME (modified Luma3DS $LUMA_TAG)\"" "$RM/src/glue/mcp_page.c" ||
                die "menu title in src/glue/mcp_page.c does not match BUILD_NAME $BUILD_NAME and $LUMA_TAG"
            grep -q "\"Rosalina-MCP $BUILD_NAME (Old 3DS test" "$RM/src/glue/mcp_main.c" ||
                die "Old 3DS title in src/glue/mcp_main.c does not match BUILD_NAME $BUILD_NAME"
            mkdir -p "$UP/sysmodules/rosalina/source/mcp"
            cp -R "$RM/src/." "$UP/sysmodules/rosalina/source/mcp/"
        fi
    fi
    mkdir -p "$OUT"
    build_line=""
    if [ "$STOCK" = 0 ]; then # only a patched fetch takes a number (taken last, so a failed fetch burns none)
        number=$(do_number) || exit 1
        build_line="STAMP_BUILD=$number"
    fi
    stamp_tree=$(PYTHONPATH="$ROOT" python3 -m threeds_mcp.rosalina.provenance fingerprint "$UP") || die "provenance fingerprint failed"
    printf 'STAMP_COMMIT=%s\nSTAMP_MODE=%s\nSTAMP_DEBUG=%s\nSTAMP_SET=%s\n' "$LUMA_COMMIT" "$MODE" "$DEBUG" "$SET" > "$OUT/fetch-stamp.env"
    printf '%s\nSTAMP_TREE=%s\n' "$stamp_head" "$stamp_tree" >> "$OUT/fetch-stamp.env"
    [ -z "$build_line" ] || echo "$build_line" >> "$OUT/fetch-stamp.env"
    echo "fetch ok: $LUMA_TAG $LUMA_COMMIT ($MODE)"
}

# The toolchain must be the pinned one (M0 SF-9): another devkitARM, libctru or gcc changes the SHA-256 silently.
check_toolchain() {
    have_dkp=$(pacman -Q devkitARM 2>/dev/null || true)
    have_ctru=$(pacman -Q libctru 2>/dev/null || true)
    have_gcc=$(arm-none-eabi-gcc -dumpfullversion | tr -d '\r')
    [ "$have_dkp" = "devkitARM $DKP_RELEASE" ] || die "devkitARM is '$have_dkp', pins.env says 'devkitARM $DKP_RELEASE'"
    [ "$have_ctru" = "libctru $LIBCTRU_VERSION" ] || die "libctru is '$have_ctru', pins.env says 'libctru $LIBCTRU_VERSION'"
    [ "$have_gcc" = "$GCC_VERSION" ] || die "gcc is '$have_gcc', pins.env says '$GCC_VERSION'"
}

# The toolchain line the manifest records (gcc and the pacman versions), also an input of the frozen key. One line, no CR.
toolchain_line() {
    printf 'gcc %s;%s' "$(arm-none-eabi-gcc -dumpfullversion | tr -d '\r')" \
        "$(pacman -Q devkitARM libctru 2>/dev/null | tr -d '\r' | tr '\n' ' ' | sed 's/ *$//')"
}

# AUTO-UPDATE-PLAN 4.2: the frozen key of this build (patched builds only). Sets FROZEN_KEY and FROZEN_MISSING (compact JSON).
# The make probe prints CFLAGS (with the build's -D list, MCP_DEFINES included) and the include paths; the tool preprocesses
# every frozen file with them. A rule broken or a listed file missing (not 'pending') stops the build here.
compute_frozen_key() {
    vars="$OUT/frozen-vars-$NAME.txt"
    make --no-print-directory -s -C "$SM/rosalina" -f Makefile -f "$RM/tools/frozen_vars.mk" frozen-vars > "$vars" ||
        die "the make probe for the frozen key failed (does the Luma Makefile still have CFLAGS and INCLUDE?)"
    packflag=""; [ "$PACK" = 0 ] || packflag=1 # AU3a: a packed build's key also covers the packer's files
    fk=$(python3 "$RM/tools/frozen_key.py" key --rm "$RM" --src-root "$SM/rosalina/source/mcp" --make-vars "$vars" \
        --cc arm-none-eabi-gcc --toolchain-line "$(toolchain_line)" ${packflag:+--pack}) || die "frozen key failed (reason above)"
    FROZEN_KEY=$(printf '%s' "$fk" | python3 -I -c 'import json,sys; print(json.load(sys.stdin)["frozen_key"])') || die "frozen key output unreadable"
    FROZEN_MISSING=$(printf '%s' "$fk" | python3 -I -c 'import json,sys; print(json.dumps(json.load(sys.stdin)["missing"], separators=(",", ":")))') || die "frozen key output unreadable"
    echo "frozen key $FROZEN_KEY (missing: $FROZEN_MISSING)"
}

# AU3b: the early file stands in src/glue but its frozen.list line still says pending (half built: mcp_main.c, mcp_work.c, mcp_plat.c
# and mcp_mem.c do not use it yet). A pending file that exists is hashed as usual, so the key would look real: stop every set that
# holds MCP_AUTO_UPDATE until AU3b2 opens it. A set without the switch never reads the file.
check_early_lock() {
    case " $MEMBERS " in *" MCP_AUTO_UPDATE "*) ;; *) return 0 ;; esac
    [ -f "$RM/src/glue/mcp_early.c" ] || return 0
    if grep -Eq '^early[[:space:]]+glue/mcp_early\.c[[:space:]]+pending' "$RM/frozen.list"; then
        die "the early file is half built; AU3b2 opens it"
    fi
    return 0
}

# AU1b C4: the frozen key's first 8 bytes as two 32-bit defines for the module (no code reads them yet). Needs FROZEN_KEY and
# FROZEN_MISSING. A build with a frozen file still missing carries zeros: its key names a half-built set, so it must never match.
# Both names are stamps (frozen_key.py STAMP_DEFINES): they cannot enter the key they carry.
frozen_key_defines() {
    if [ "$FROZEN_MISSING" != "[]" ]; then printf '%s' "-DMCP_FROZEN_KEY_A=0x0u -DMCP_FROZEN_KEY_B=0x0u"; return 0; fi
    case "$FROZEN_KEY" in *[!0-9a-f]*|'') die "frozen key '$FROZEN_KEY' is not lower-case hex" ;; esac
    [ "${#FROZEN_KEY}" = 64 ] || die "frozen key '$FROZEN_KEY' is not 64 hex characters"
    printf '%s' "-DMCP_FROZEN_KEY_A=0x$(printf '%s' "$FROZEN_KEY" | cut -c1-8)u -DMCP_FROZEN_KEY_B=0x$(printf '%s' "$FROZEN_KEY" | cut -c9-16)u"
}

# Delete this mode's outputs (M0 SF-10), so a failed build cannot leave a stale file behind.
clear_outputs() {
    rm -f "$OUT/rosalina-$NAME.cxi" "$OUT/MANIFEST-$NAME.json" "$OUT/stack-$NAME.txt" "$OUT/nm-$NAME.txt" "$OUT/prepack-$NAME.cxi" "$OUT/pack-$NAME.json"
    rm -rf "$OUT/obj-$NAME"
}

# PLAN 3.5: a patched build must carry its own STAMP_BUILD. The core keeps the string `MCP-BUILD <n>u`; if MCP_DEFINES
# stopped reaching the compile, the module would report build 1 and every headroom lookup would say "not known".
check_build_marker() { # $1 = the linked ELF, $2 = STAMP_BUILD
    [ -f "$1" ] || die "$1 does not exist; cannot look for the build marker"
    # grep -c exits 1 for a count of 0 and 2 for an error, so read the count and judge it
    hits=$(grep -c -a "MCP-BUILD $2u" "$1" || true)
    case "$hits" in ''|0|*[!0-9]*) die "the module does not carry build $2: MCP_DEFINES did not reach the compile (P1)" ;; esac
}

# Review 2 S1: each tagged switch's tag (mcp_tag_<switch without MCP_, lower case>) is in the ELF exactly when the switch is
# in this build's set. $1 = the nm listing.
check_tags() {
    for sw in $TAGGED; do
        tag=mcp_tag_$(printf '%s' "${sw#MCP_}" | tr '[:upper:]' '[:lower:]')
        case " $MEMBERS " in *" $sw "*) want=1 ;; *) want=0 ;; esac
        if grep -q -E " $tag(\.lto_priv\.[0-9]+)?\$" "$1"; then have=1; else have=0; fi
        [ "$have" = "$want" ] || die "tag proof: $tag is $([ "$have" = 1 ] && echo present || echo absent) but $sw is $([ "$want" = 1 ] && echo in || echo not in) set $SET"
    done
    echo "tag proof ok: set $SET"
}

do_build() {
    unset STAMP_BUILD STAMP_SET # an environment value must not stand in for a missing line of the stamp
    # shellcheck disable=SC1091
    . "$OUT/fetch-stamp.env"
    [ "$STAMP_MODE" = "$MODE" ] && [ "$STAMP_DEBUG" = "$DEBUG" ] || die "fetch stamp ($STAMP_MODE, debug $STAMP_DEBUG) does not match the flags; run fetch again"
    if [ "$MODE" = patched ] && [ "$DEBUG" = 1 ]; then # S4: a debug stamp belongs to one set
        [ -n "${STAMP_SET:-}" ] || die "fetch stamp has no STAMP_SET; run fetch again"
        [ "$STAMP_SET" = "$SETNAME" ] || die "fetch stamp (set $STAMP_SET) does not match --debug=$SETNAME; run fetch again"
    fi
    # a patched build needs the stamp's number; tested with ${..:-} because set -u names no cause (before any toolchain check)
    if [ "$MODE" = patched ]; then
        [ -n "${STAMP_BUILD:-}" ] || die "fetch stamp has no STAMP_BUILD; run fetch again"
        case "$STAMP_BUILD" in ''|*[!0-9]*|0*) die "STAMP_BUILD '$STAMP_BUILD' is not a decimal number without a leading zero (C reads 010u as octal); run fetch again" ;; esac
        [ "$STAMP_BUILD" -ge 2 ] && [ "$STAMP_BUILD" -le 65535 ] || die "STAMP_BUILD $STAMP_BUILD is outside 2..65535; run fetch again"
    fi
    [ "$SIZE_CAP" -gt 0 ] || die "SIZE_CAP is 0: set it in pins.env (first build: SIZE_CAP_OVERRIDE=99999999)"
    [ "$DRILL" = 0 ] || [ "$STOCK" = 1 ] || die "--drill needs a stock build"
    unset MCP_DEFINES # patch P1 reads it: a stray value in the job's environment must not turn a release build into a debug build
    defs=""
    [ "$DEBUG" = 0 ] || defs="-DMCP_DEBUG"
    for m in $MEMBERS; do defs="${defs:+$defs }-D$m"; done # one -D per switch of the set, table order, never =1
    [ -z "$defs" ] || export MCP_DEFINES="$defs"
    [ "$MODE" != patched ] || export MCP_DEFINES="${MCP_DEFINES:+$MCP_DEFINES }-DMCP_BUILD_NUMBER=${STAMP_BUILD}u -DMCP_SIZE_CAP=${SIZE_CAP}u -DMCP_NO_AUTO_WORKER" # the console build has one worker thread, mcp_work
    PYTHONPATH="$ROOT"; export PYTHONPATH
    SM="$UP/sysmodules"
    arm-none-eabi-gcc --version > /dev/null || die "no arm-none-eabi-gcc on PATH"
    check_toolchain
    got=$(sha256sum "$RM/tools-win/makerom.exe" | cut -d' ' -f1)
    [ "$got" = "$MAKEROM_SHA256" ] || die "makerom.exe sha256 $got is not the pinned $MAKEROM_SHA256"
    PATH="$RM/tools-win:$PATH"; export PATH
    frozenfields=""
    if [ "$MODE" = patched ]; then
        check_early_lock
        compute_frozen_key
        export MCP_DEFINES="${MCP_DEFINES:+$MCP_DEFINES }$(frozen_key_defines)"
        frozenfields="--field frozen_key=$FROZEN_KEY --json-field frozen_missing=$FROZEN_MISSING"
    fi
    clear_outputs
    # legacy names of the old script: the persistent PC staging tree must never hand them back to the Mac
    rm -f "$OUT/rosalina.cxi" "$OUT/MANIFEST.json" "$OUT/stack-report.txt"
    BASE="$SM/rosalina/rosalina.cxi"
    # WO-2 bytes S3: the LTO link writes rosalina.elf.ltrans0.ltrans.{ci,su} next to the ELF; `make clean` does not remove them and
    # the PC tree persists, so a failed LTO link must not leave the last good file to pass the gate
    rm -f "$SM"/rosalina/rosalina.elf.ltrans*
    make -C "$SM/rosalina" clean
    make -j2 -C "$SM/rosalina" all
    if [ "$STOCK" = 0 ]; then # SZ-3, WO-2 bytes S2: every object, for tools/hot_ident.sh (the hot code is the same with and without LTO)
        mkdir -p "$OUT/obj-$NAME"
        cp "$SM"/rosalina/build/*.o "$OUT/obj-$NAME/"
        # AU1b C2: the calls of every frozen object, read from the object (a patched build only; stock has none)
        if [ "$MODE" = patched ]; then
            REQ_ALL=""; case " $MEMBERS " in *" MCP_AUTO_UPDATE "*) REQ_ALL=1 ;; esac # AU3b2: an auto build must have built every listed frozen file
            python3 "$RM/tools/frozen_key.py" objects --rm "$RM" --src-root "$SM/rosalina/source/mcp" --obj-dir "$OUT/obj-$NAME" \
                --nm arm-none-eabi-nm ${REQ_ALL:+--require-all} > /dev/null || die "a frozen object breaks the call rule (reason above)"
        fi
    fi
    if [ "$STOCK" = 0 ]; then
        # Not piped: the nm status must show. A symbol list that cannot be read fails the build too.
        arm-none-eabi-nm "$SM/rosalina/rosalina.elf" > "$OUT/nm-$NAME.txt" || die "nm could not read rosalina.elf"
        [ -s "$OUT/nm-$NAME.txt" ] || die "nm gave no symbols for rosalina.elf"
        # a release build carries no probe code: #ifdef and the unset above are the means, this is the proof (M1s-2 review nit 9)
        if [ "$DEBUG" = 0 ] && grep -q 'McpProbe_' "$OUT/nm-$NAME.txt"; then die "release build carries McpProbe_ symbols"; fi
        check_tags "$OUT/nm-$NAME.txt"
        # CHEAT-OUT: with MCP_NO_CHEATS no engine symbol may stay (the linker drops what nothing calls); without it the menu must be there
        case " $MEMBERS " in
            *" MCP_NO_CHEATS "*) if grep -q -E ' (Cheat_|RosalinaMenu_Cheats|cheatBuffer)' "$OUT/nm-$NAME.txt"; then die "MCP_NO_CHEATS build still carries cheat symbols"; fi ;;
            *) grep -q ' RosalinaMenu_Cheats' "$OUT/nm-$NAME.txt" || die "build without MCP_NO_CHEATS has lost RosalinaMenu_Cheats" ;;
        esac
    fi
    if [ "$STOCK" = 0 ]; then
        # stack check (PLAN 12, glue rule): worst path per thread entry from the call-graph files patch P1 asks GCC for
        mode=release; SWITCHES_ARG=1; [ "$DEBUG" = 0 ] || mode=debug # LF-6b: release passes its switches too (an entry tied to MCP_LAUNCH)
        rm -rf "$OUT/ci"; mkdir -p "$OUT/ci"
        cp "$SM"/rosalina/build/*.ci "$OUT/ci/"
        # WO-2 bytes S3: the cold files are LTO-built (patch P1, COLD_OBJS); their frames are in the one ltrans .ci next to the ELF.
        # It must exist and be newer than every object (it is written during the link, so a stale one cannot pass).
        ltci="$SM/rosalina/rosalina.elf.ltrans0.ltrans.ci"
        [ -f "$ltci" ] || die "no $ltci: the LTO link did not write its call graph (-flto -flto-partition=one -fcallgraph-info=su)"
        [ -z "$(find "$SM/rosalina/build" -name '*.o' -newer "$ltci")" ] || die "$ltci is older than an object: a stale LTO call graph"
        cp "$ltci" "$OUT/ci/"
        # not piped to tee: a pipe would hide the check's exit status
        if python3 "$RM/tools/stack_sum.py" --ci-dir "$OUT/ci" --entries "$RM/stack-entries.txt" --mode "$mode" ${SWITCHES_ARG:+--switches "$MEMBERS"} > "$OUT/stack-$NAME.txt"; then
            cat "$OUT/stack-$NAME.txt"
        else
            cat "$OUT/stack-$NAME.txt"; die "stack check failed"
        fi
    fi
    packfields=""
    if [ "$PACK" = 1 ]; then
        # PACK-1: repack only after the link, before the size check; the tool writes nothing unless two unpackers read the
        # new code back to the exact original. The pre-pack file stays beside the result as the proof's other half.
        cp "$BASE" "$OUT/prepack-$NAME.cxi"
        python3 -m threeds_mcp.rosalina.repack "$OUT/prepack-$NAME.cxi" "$OUT/pack-$NAME.cxi.tmp" --cap "$SIZE_CAP" --json "$OUT/pack-$NAME.json" || die "repack refused; nothing was packed"
        mv "$OUT/pack-$NAME.cxi.tmp" "$BASE"
        packfields="--json-field pack=$(python3 -I -c 'import json,sys; print(json.dumps(json.load(open(sys.argv[1])),sort_keys=True,separators=(",",":")))' "$OUT/pack-$NAME.json")"
    fi
    python3 -m threeds_mcp.rosalina.cxi check "$BASE" --cap "$SIZE_CAP"
    [ "$MODE" != patched ] || check_build_marker "$SM/rosalina/rosalina.elf" "$STAMP_BUILD"
    # M8a: what the JPEG writer costs (object size), and whether the linker kept it (nothing calls it before M8b)
    if [ "$STOCK" = 0 ] && [ -f "$SM/rosalina/build/jpeg.o" ]; then
        arm-none-eabi-size "$SM/rosalina/build/jpeg.o"
        if arm-none-eabi-nm "$SM/rosalina/rosalina.elf" | grep -q ' JPEGEncodeBegin$'; then echo "jpeg: linked into rosalina.elf"; else echo "jpeg: not linked (unreferenced, dropped by the linker)"; fi
    fi
    modules='{}'
    if [ "$STOCK" = 1 ]; then
        for m in loader sm pm pxi; do make -C "$SM/$m" clean; make -C "$SM/$m" all; done
        modules=$(for m in loader sm pm pxi rosalina; do printf '%s %s\n' "$m" "$(wc -c < "$SM/$m/$m.cxi")"; done |
            awk 'BEGIN{printf "{"} {printf "%s\"%s\":%s", (NR>1?",":""), $1, $2} END{printf "}"}')
    fi
    elfsize=$(arm-none-eabi-size "$SM/rosalina/rosalina.elf" | awk 'NR==2{printf "{\"text\":%s,\"data\":%s,\"bss\":%s}",$1,$2,$3}')
    tools=$(printf '{"gcc":"%s","pacman":"%s"}' "$(arm-none-eabi-gcc -dumpfullversion)" \
        "$(pacman -Q devkitARM libctru 2>/dev/null | tr '\n' ' ' | sed 's/ *$//')")
    [ -x "$HOST_CC" ] || [ -x "$HOST_CC.exe" ] || die "host C compiler $HOST_CC not found (B0-4 must not be skipped)"
    if [ "$HOST_TESTS" = 1 ]; then make -C "$RM/host" test CC="$HOST_CC"; fi
    # the file for this mode appears only after every check above and the host tests passed
    [ "$DRILL" != 0 ] || cp "$BASE" "$OUT/rosalina-$NAME.cxi"
    drillfields=""
    if [ "$DRILL" != 0 ]; then
        python3 -m threeds_mcp.rosalina.cxi drill "$BASE" "$DRILL" "$OUT/rosalina-drill.cxi"
        dsize=$(wc -c < "$OUT/rosalina-drill.cxi" | tr -d ' ')
        dsha=$(sha256sum "$OUT/rosalina-drill.cxi" | cut -d' ' -f1)
        drillfields="--json-field drill_size=$dsize --field drill_sha256=$dsha"
    fi
    numfields=""; [ "$MODE" != patched ] || numfields="--json-field build_number=$STAMP_BUILD"
    # shellcheck disable=SC2086 # $drillfields, $numfields, $frozenfields and $packfields are flag lists on purpose (no spaces inside a value)
    python3 -m threeds_mcp.rosalina.cxi manifest "$BASE" --cap "$SIZE_CAP" --out "$OUT/MANIFEST-$NAME.json" \
        --field "luma_tag=$LUMA_TAG" --field "luma_commit=$STAMP_COMMIT" --field "mode=$(case $NAME in debug-*) echo debug ;; *) echo "$NAME" ;; esac)" --field "debug=$DEBUG" \
        --field "host_tests=$([ "$HOST_TESTS" = 1 ] && echo ran || echo skipped)" --field "debug_set=$SET" --json-field "debug_switches=$SWITCHES_JSON" \
        --field "build_name=$([ "$STOCK" = 1 ] && echo "stock-$LUMA_TAG" || echo "$BUILD_NAME")" \
        --json-field "toolchain=$tools" --json-field "elf_size=$elfsize" --json-field "stock_modules=$modules" $drillfields $numfields $packfields $frozenfields
}

do_pc() {
    PCB=${BUILD_PC:-$ROOT/../../tools/pc/build-pc}
    LIST="$OUT/pc.list"
    # never the Mac's own host-test programs: make on the PC takes them for up to date and runs them ("Exec format error")
    printf '%s\n' rosalina-mcp/build.sh rosalina-mcp/pins.env rosalina-mcp/frozen.list rosalina-mcp/patches rosalina-mcp/host rosalina-mcp/tools-win \
        rosalina-mcp/out/fetch-stamp.env rosalina-mcp/tools rosalina-mcp/stack-entries.txt tests/link/vectors rosalina-mcp/.upstream threeds_mcp/__init__.py threeds_mcp/rosalina \
        '!*__pycache__*' '!*/.upstream/**/build/*' '!rosalina-mcp/host/build/*' '!rosalina-mcp/host/build-san/*' > "$LIST"
    [ ! -d "$RM/src" ] || echo rosalina-mcp/src >> "$LIST"
    flags=""; [ "$STOCK" = 0 ] || flags="$flags --stock"; [ "$DEBUG" = 0 ] || flags="$flags --debug=$SETNAME"; [ "$MEASURE" = 0 ] || flags="$flags --measure-$MEASURE"; [ "$PACK" = 0 ] || flags="$flags --pack"
    [ "$HOST_TESTS" = 1 ] || flags="$flags --no-host-tests"
    [ "$DRILL" = 0 ] || flags="$flags --drill $DRILL"
    # S2-1: the lossless host fixture is generated (git-ignored, 895 KB), here on the Mac, before the tree goes to the PC; the list
    # above ships rosalina-mcp/host whole, and build-pc ships working-tree files whatever .gitignore says
    python3 -I "$ROOT/tools/gen_lossless_vectors.py" || die "tools/gen_lossless_vectors.py failed (the lossless host test needs its fixture)"
    clear_outputs
    [ "$DRILL" != 0 ] || rm -f "$OUT/rosalina.cxi" "$OUT/MANIFEST.json"
    rm -rf "$OUT/pc"
    # AU4d: the proof fields. Snapshot first; with --link-tests the Mac's link tests run before the PC is asked
    PYTHONPATH="$ROOT" python3 -m threeds_mcp.rosalina.provenance before "$OUT/provenance-before.json" --repo "$ROOT" --upstream "$UP" ||
        die "provenance before failed"
    link=skipped
    if [ "$LINK_TESTS" = 1 ]; then
        (cd "$ROOT" && "${LINK_TESTS_PYTHON:-python3}" -m pytest -q tests/link) || die "tests/link failed: the PC was not asked"
        link=ran
    fi
    # shellcheck disable=SC2086 # $flags is a flag list on purpose
    python3 "$PCB" --owner rosalina-mcp --tree "$ROOT" --list "$LIST" --id "rosalina-$(date +%s)" --deadline 3600 --jobs 2 \
        --into "$OUT/pc" --devkitpro "${DEVKITPRO_PC_OVERRIDE:-$DEVKITPRO_PC}" --env "SIZE_CAP_OVERRIDE=$SIZE_CAP" \
        --pull 'rosalina-mcp/out/**' -- "sh rosalina-mcp/build.sh build$flags" || return $?
    # only this mode's files: the PC tree persists and holds other modes' and legacy files
    for f in "rosalina-$NAME.cxi" "MANIFEST-$NAME.json" "stack-$NAME.txt" "nm-$NAME.txt" "prepack-$NAME.cxi" "pack-$NAME.json"; do
        [ ! -f "$OUT/pc/rosalina-mcp/out/$f" ] || cp "$OUT/pc/rosalina-mcp/out/$f" "$OUT/$f"
    done
    # SZ-3: the objects too (clear_outputs above removed the old copy; out/pc is wiped on the next run)
    [ ! -d "$OUT/pc/rosalina-mcp/out/obj-$NAME" ] || cp -R "$OUT/pc/rosalina-mcp/out/obj-$NAME" "$OUT/obj-$NAME"
    [ -f "$OUT/rosalina-$NAME.cxi" ] && [ -f "$OUT/MANIFEST-$NAME.json" ] || die "the PC run did not give rosalina-$NAME.cxi and MANIFEST-$NAME.json"
    # before the copy to MANIFEST.json (a packed build makes no such copy: its own MANIFEST-$NAME.json is the one stamped)
    PYTHONPATH="$ROOT" python3 -m threeds_mcp.rosalina.provenance stamp "$OUT/MANIFEST-$NAME.json" "$OUT/provenance-before.json" --link-tests "$link" \
        --repo "$ROOT" --upstream "$UP" --fetch-stamp "$OUT/fetch-stamp.env" || die "provenance stamp failed"
    if [ "$DRILL" = 0 ]; then
        PYTHONPATH="$ROOT" python3 -m threeds_mcp.rosalina.cxi check "$OUT/rosalina-$NAME.cxi" --cap "$SIZE_CAP"
        if [ "$MEASURE" = 0 ] && [ "$PACK" = 0 ]; then
            cp "$OUT/rosalina-$NAME.cxi" "$OUT/rosalina.cxi"
            cp "$OUT/MANIFEST-$NAME.json" "$OUT/MANIFEST.json"
        fi
    else
        # the drill file fails the loader's magic check on purpose; compare it with the size and hash its manifest records
        python3 -I -c 'import hashlib,json,sys; m=json.load(open(sys.argv[2])); d=open(sys.argv[1],"rb").read(); sys.exit(0 if (len(d),hashlib.sha256(d).hexdigest())==(m["drill_size"],m["drill_sha256"]) else 1)' \
            "$OUT/rosalina-drill.cxi" "$OUT/MANIFEST-drill.json" || die "rosalina-drill.cxi does not match the drill size and hash in MANIFEST-drill.json"
    fi
    echo "sha256 $(shasum -a 256 "$OUT/rosalina-$NAME.cxi" | cut -d' ' -f1)"
}

# `lib` sources the functions only (tests/rosalina/test_build_number.py: `set -- lib; . build.sh`). A step argument, not an
# environment variable: a stray exported switch must never turn a real build into a silent success (M1c-1 as-built d1).
case "$STEP" in
    lib) ;;
    fetch) do_fetch ;;
    build) do_build ;;
    number) do_number ;;
    sets) printf '%s\n' "$SETS" ;;
    all) do_fetch; do_pc ;;
esac
