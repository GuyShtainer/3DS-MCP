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
# Flags: --stock (no patches, no src/)   --debug (exports MCP_DEFINES=-DMCP_DEBUG; read by patch P1)
#        --drill S (implies --stock: the file is out/rosalina-drill.cxi, S bytes rounded up to 0x200, magic NCCX)
# Mode = drill (--drill), else stock (--stock), else debug (--debug), else release. Outputs in out/, named by mode:
#   rosalina-<mode>.cxi   MANIFEST-<mode>.json   stack-<mode>.txt (release and debug only)
# The build step deletes this mode's outputs first, so a failed build leaves no stale file. The drill manifest records
# the drill file's size S and SHA-256 (drill_size, drill_sha256); its own sha256/size are the stock file it was cut from.
# After a good PC run the Mac copies rosalina-<mode>.cxi and MANIFEST-<mode>.json to out/rosalina.cxi and
# out/MANIFEST.json (the pair `3ds-mcp rosalina install` reads; a drill run makes no pair) and deletes the old pair first.
set -eu
ROOT=$(cd "$(dirname "$0")/.." && pwd)
RM="$ROOT/rosalina-mcp"
UP="$RM/.upstream"
OUT="$RM/out"
# shellcheck disable=SC1091
. "$RM/pins.env"
SIZE_CAP=${SIZE_CAP_OVERRIDE:-$SIZE_CAP}

die() { printf 'build.sh: FAIL: %s\n' "$*" >&2; exit 1; }

STEP=all; STOCK=0; DEBUG=0; DRILL=0
case "${1:-}" in fetch|build|number|lib) STEP=$1; shift ;; esac
while [ $# -gt 0 ]; do
    case "$1" in
        --stock) STOCK=1 ;;
        --debug) DEBUG=1 ;;
        --drill) [ $# -ge 2 ] || die "--drill needs a size"; DRILL=$2; STOCK=1; shift ;;
        *) die "unknown flag $1" ;;
    esac
    shift
done
MODE=patched; [ "$STOCK" = 1 ] && MODE=stock
if [ "$DRILL" != 0 ]; then NAME=drill
elif [ "$STOCK" = 1 ]; then NAME=stock
elif [ "$DEBUG" = 1 ]; then NAME=debug
else NAME=release; fi
# PLAN 3.5: until sitting H0 has measured the cap, the probe (debug) build is judged against the first drill size
# (stock + 96 KB), not the stock size. SIZE_CAP_OVERRIDE still wins.
if [ "$MODE" = patched ] && [ "$DEBUG" = 1 ] && [ -z "${SIZE_CAP_OVERRIDE:-}" ]; then SIZE_CAP=$PROBE_CAP; fi

# PLAN 3.5: one build number per patched fetch, from one counter file per Mac user (same rule as config.state_dir():
# THREEDS_MCP_STATE_DIR when set and not empty, else ~/.local/state/3ds-mcp). The file holds the last number given out;
# the first one given is 2 (session.h keeps 1 for host builds). A mkdir lock guards read, add one, write. Prints the number.
# It is a subshell on purpose: its traps die with it, so `build.sh all` (fetch, then the PC build, one shell) never fires
# the release again later. A missing counter continues after the highest valid build_number of out/MANIFEST.json, MANIFEST-release.json and
# MANIFEST-debug.json (PLAN 3.5 "Which manifests").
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
print(best)' "$OUT/MANIFEST.json" "$OUT/MANIFEST-release.json" "$OUT/MANIFEST-debug.json") || seen=""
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
    printf 'STAMP_COMMIT=%s\nSTAMP_MODE=%s\nSTAMP_DEBUG=%s\n' "$LUMA_COMMIT" "$MODE" "$DEBUG" > "$OUT/fetch-stamp.env"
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

# Delete this mode's outputs (M0 SF-10), so a failed build cannot leave a stale file behind.
clear_outputs() {
    rm -f "$OUT/rosalina-$NAME.cxi" "$OUT/MANIFEST-$NAME.json" "$OUT/stack-$NAME.txt"
}

# PLAN 3.5: a patched build must carry its own STAMP_BUILD. The core keeps the string `MCP-BUILD <n>u`; if MCP_DEFINES
# stopped reaching the compile, the module would report build 1 and every headroom lookup would say "not known".
check_build_marker() { # $1 = the linked ELF, $2 = STAMP_BUILD
    [ -f "$1" ] || die "$1 does not exist; cannot look for the build marker"
    # grep -c exits 1 for a count of 0 and 2 for an error, so read the count and judge it
    hits=$(grep -c -a "MCP-BUILD $2u" "$1" || true)
    case "$hits" in ''|0|*[!0-9]*) die "the module does not carry build $2: MCP_DEFINES did not reach the compile (P1)" ;; esac
}

do_build() {
    unset STAMP_BUILD # an environment value must not stand in for a missing line of the stamp
    # shellcheck disable=SC1091
    . "$OUT/fetch-stamp.env"
    [ "$STAMP_MODE" = "$MODE" ] && [ "$STAMP_DEBUG" = "$DEBUG" ] || die "fetch stamp ($STAMP_MODE, debug $STAMP_DEBUG) does not match the flags; run fetch again"
    # a patched build needs the stamp's number; tested with ${..:-} because set -u names no cause (before any toolchain check)
    if [ "$MODE" = patched ]; then
        [ -n "${STAMP_BUILD:-}" ] || die "fetch stamp has no STAMP_BUILD; run fetch again"
        case "$STAMP_BUILD" in ''|*[!0-9]*|0*) die "STAMP_BUILD '$STAMP_BUILD' is not a decimal number without a leading zero (C reads 010u as octal); run fetch again" ;; esac
        [ "$STAMP_BUILD" -ge 2 ] && [ "$STAMP_BUILD" -le 65535 ] || die "STAMP_BUILD $STAMP_BUILD is outside 2..65535; run fetch again"
    fi
    [ "$SIZE_CAP" -gt 0 ] || die "SIZE_CAP is 0: set it in pins.env (first build: SIZE_CAP_OVERRIDE=99999999)"
    [ "$DRILL" = 0 ] || [ "$STOCK" = 1 ] || die "--drill needs a stock build"
    unset MCP_DEFINES # patch P1 reads it: a stray value in the job's environment must not turn a release build into a debug build
    [ "$DEBUG" = 0 ] || export MCP_DEFINES="-DMCP_DEBUG -DMCP_SELFTEST" # SELFTEST is the core's test hook; a debug build compiles it in (M2-2, SELFTEST wireless_off)
    [ "$MODE" != patched ] || export MCP_DEFINES="${MCP_DEFINES:+$MCP_DEFINES }-DMCP_BUILD_NUMBER=${STAMP_BUILD}u"
    PYTHONPATH="$ROOT"; export PYTHONPATH
    SM="$UP/sysmodules"
    arm-none-eabi-gcc --version > /dev/null || die "no arm-none-eabi-gcc on PATH"
    check_toolchain
    got=$(sha256sum "$RM/tools-win/makerom.exe" | cut -d' ' -f1)
    [ "$got" = "$MAKEROM_SHA256" ] || die "makerom.exe sha256 $got is not the pinned $MAKEROM_SHA256"
    PATH="$RM/tools-win:$PATH"; export PATH
    clear_outputs
    # legacy names of the old script: the persistent PC staging tree must never hand them back to the Mac
    rm -f "$OUT/rosalina.cxi" "$OUT/MANIFEST.json" "$OUT/stack-report.txt"
    BASE="$SM/rosalina/rosalina.cxi"
    make -C "$SM/rosalina" clean
    make -j2 -C "$SM/rosalina" all
    if [ "$STOCK" = 0 ] && [ "$DEBUG" = 0 ]; then
        # a release build carries no probe code: #ifdef and the unset above are the means, this is the proof (M1s-2 review nit 9).
        # Not piped: the nm status must show. A symbol list that cannot be read fails the build too.
        arm-none-eabi-nm "$SM/rosalina/rosalina.elf" > "$OUT/nm-release.txt" || die "nm could not read rosalina.elf"
        [ -s "$OUT/nm-release.txt" ] || die "nm gave no symbols for rosalina.elf"
        if grep -q 'McpProbe_' "$OUT/nm-release.txt"; then die "release build carries McpProbe_ symbols"; fi
        rm -f "$OUT/nm-release.txt"
    fi
    if [ "$STOCK" = 0 ]; then
        # stack check (PLAN 12, glue rule): worst path per thread entry from the call-graph files patch P1 asks GCC for
        mode=release; [ "$DEBUG" = 0 ] || mode=debug
        rm -rf "$OUT/ci"; mkdir -p "$OUT/ci"
        cp "$SM"/rosalina/build/*.ci "$OUT/ci/"
        # not piped to tee: a pipe would hide the check's exit status
        if python3 "$RM/tools/stack_sum.py" --ci-dir "$OUT/ci" --entries "$RM/stack-entries.txt" --mode "$mode" > "$OUT/stack-$NAME.txt"; then
            cat "$OUT/stack-$NAME.txt"
        else
            cat "$OUT/stack-$NAME.txt"; die "stack check failed"
        fi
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
    make -C "$RM/host" test CC="$HOST_CC"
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
    # shellcheck disable=SC2086 # $drillfields and $numfields are flag lists on purpose (no spaces inside a value)
    python3 -m threeds_mcp.rosalina.cxi manifest "$BASE" --cap "$SIZE_CAP" --out "$OUT/MANIFEST-$NAME.json" \
        --field "luma_tag=$LUMA_TAG" --field "luma_commit=$STAMP_COMMIT" --field "mode=$NAME" --field "debug=$DEBUG" \
        --field "build_name=$([ "$STOCK" = 1 ] && echo "stock-$LUMA_TAG" || echo "$BUILD_NAME")" \
        --json-field "toolchain=$tools" --json-field "elf_size=$elfsize" --json-field "stock_modules=$modules" $drillfields $numfields
}

do_pc() {
    PCB=${BUILD_PC:-$ROOT/../../tools/pc/build-pc}
    LIST="$OUT/pc.list"
    printf '%s\n' rosalina-mcp/build.sh rosalina-mcp/pins.env rosalina-mcp/patches rosalina-mcp/host rosalina-mcp/tools-win \
        rosalina-mcp/out/fetch-stamp.env rosalina-mcp/tools rosalina-mcp/stack-entries.txt tests/link/vectors rosalina-mcp/.upstream threeds_mcp/__init__.py threeds_mcp/rosalina \
        '!*__pycache__*' '!*/.upstream/**/build/*' > "$LIST"
    [ ! -d "$RM/src" ] || echo rosalina-mcp/src >> "$LIST"
    flags=""; [ "$STOCK" = 0 ] || flags="$flags --stock"; [ "$DEBUG" = 0 ] || flags="$flags --debug"
    [ "$DRILL" = 0 ] || flags="$flags --drill $DRILL"
    clear_outputs
    [ "$DRILL" != 0 ] || rm -f "$OUT/rosalina.cxi" "$OUT/MANIFEST.json"
    rm -rf "$OUT/pc"
    # shellcheck disable=SC2086 # $flags is a flag list on purpose
    python3 "$PCB" --owner rosalina-mcp --tree "$ROOT" --list "$LIST" --id "rosalina-$(date +%s)" --deadline 3600 --jobs 2 \
        --into "$OUT/pc" --devkitpro "${DEVKITPRO_PC_OVERRIDE:-$DEVKITPRO_PC}" --env "SIZE_CAP_OVERRIDE=$SIZE_CAP" \
        --pull 'rosalina-mcp/out/**' -- "sh rosalina-mcp/build.sh build$flags" || return $?
    # only this mode's files: the PC tree persists and holds other modes' and legacy files
    for f in "rosalina-$NAME.cxi" "MANIFEST-$NAME.json" "stack-$NAME.txt"; do
        [ ! -f "$OUT/pc/rosalina-mcp/out/$f" ] || cp "$OUT/pc/rosalina-mcp/out/$f" "$OUT/$f"
    done
    [ -f "$OUT/rosalina-$NAME.cxi" ] && [ -f "$OUT/MANIFEST-$NAME.json" ] || die "the PC run did not give rosalina-$NAME.cxi and MANIFEST-$NAME.json"
    if [ "$DRILL" = 0 ]; then
        PYTHONPATH="$ROOT" python3 -m threeds_mcp.rosalina.cxi check "$OUT/rosalina-$NAME.cxi" --cap "$SIZE_CAP"
        cp "$OUT/rosalina-$NAME.cxi" "$OUT/rosalina.cxi"
        cp "$OUT/MANIFEST-$NAME.json" "$OUT/MANIFEST.json"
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
    all) do_fetch; do_pc ;;
esac
