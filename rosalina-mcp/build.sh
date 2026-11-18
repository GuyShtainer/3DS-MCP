#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Rosalina-MCP build (PLAN 3.1, 3.3, 3.5). Two steps, because nothing that compiles runs on the Mac and the PC has no git:
#   build.sh fetch [flags]   Mac: clone Luma3DS into .upstream/, check out and verify LUMA_COMMIT, apply patches/series
#                            (git apply --check first), copy src/; writes out/fetch-stamp.env
#   build.sh build [flags]   PC (run by build-pc): build sysmodules/rosalina, run the checks, write out/rosalina.cxi
#                            and out/MANIFEST.json
#   build.sh [flags]         both, in order; the build step goes to the PC through tools/pc/build-pc (exit 77 = not run)
# Flags: --stock (no patches, no src/)   --debug (exports MCP_DEFINES=-DMCP_DEBUG; read by patch P1)
#        --drill S (implies --stock: also write out/rosalina-drill-<S>.cxi, S bytes rounded up to 0x200, magic NCCX)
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
case "${1:-}" in fetch|build) STEP=$1; shift ;; esac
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
# PLAN 3.5: until sitting H0 has measured the cap, the probe (debug) build is judged against the first drill size
# (stock + 96 KB), not the stock size. SIZE_CAP_OVERRIDE still wins.
if [ "$MODE" = patched ] && [ "$DEBUG" = 1 ] && [ -z "${SIZE_CAP_OVERRIDE:-}" ]; then SIZE_CAP=$PROBE_CAP; fi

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
    printf 'STAMP_COMMIT=%s\nSTAMP_MODE=%s\nSTAMP_DEBUG=%s\n' "$LUMA_COMMIT" "$MODE" "$DEBUG" > "$OUT/fetch-stamp.env"
    echo "fetch ok: $LUMA_TAG $LUMA_COMMIT ($MODE)"
}

do_build() {
    # shellcheck disable=SC1091
    . "$OUT/fetch-stamp.env"
    [ "$STAMP_MODE" = "$MODE" ] && [ "$STAMP_DEBUG" = "$DEBUG" ] || die "fetch stamp ($STAMP_MODE, debug $STAMP_DEBUG) does not match the flags; run fetch again"
    [ "$SIZE_CAP" -gt 0 ] || die "SIZE_CAP is 0: set it in pins.env (first build: SIZE_CAP_OVERRIDE=99999999)"
    [ "$DRILL" = 0 ] || [ "$STOCK" = 1 ] || die "--drill needs a stock build"
    [ "$DEBUG" = 0 ] || export MCP_DEFINES=-DMCP_DEBUG
    PYTHONPATH="$ROOT"; export PYTHONPATH
    SM="$UP/sysmodules"
    arm-none-eabi-gcc --version > /dev/null || die "no arm-none-eabi-gcc on PATH"
    got=$(sha256sum "$RM/tools-win/makerom.exe" | cut -d' ' -f1)
    [ "$got" = "$MAKEROM_SHA256" ] || die "makerom.exe sha256 $got is not the pinned $MAKEROM_SHA256"
    PATH="$RM/tools-win:$PATH"; export PATH
    rm -f "$OUT/rosalina.cxi" "$OUT/MANIFEST.json"
    make -C "$SM/rosalina" clean
    make -j2 -C "$SM/rosalina" all
    cp "$SM/rosalina/rosalina.cxi" "$OUT/rosalina.cxi"
    if [ "$STOCK" = 0 ]; then
        # stack check (PLAN 12, glue rule): worst path per thread entry from the call-graph files patch P1 asks GCC for
        mode=release; [ "$DEBUG" = 0 ] || mode=debug
        rm -rf "$OUT/ci"; mkdir -p "$OUT/ci"
        cp "$SM"/rosalina/build/*.ci "$OUT/ci/"
        # not piped to tee: a pipe would hide the check's exit status
        if python3 "$RM/tools/stack_sum.py" --ci-dir "$OUT/ci" --entries "$RM/stack-entries.txt" --mode "$mode" > "$OUT/stack-report.txt"; then
            cat "$OUT/stack-report.txt"
        else
            cat "$OUT/stack-report.txt"; die "stack check failed"
        fi
    fi
    python3 -m threeds_mcp.rosalina.cxi check "$OUT/rosalina.cxi" --cap "$SIZE_CAP"
    modules='{}'
    if [ "$STOCK" = 1 ]; then
        for m in loader sm pm pxi; do make -C "$SM/$m" clean; make -C "$SM/$m" all; done
        modules=$(for m in loader sm pm pxi rosalina; do printf '%s %s\n' "$m" "$(wc -c < "$SM/$m/$m.cxi")"; done |
            awk 'BEGIN{printf "{"} {printf "%s\"%s\":%s", (NR>1?",":""), $1, $2} END{printf "}"}')
    fi
    elfsize=$(arm-none-eabi-size "$SM/rosalina/rosalina.elf" | awk 'NR==2{printf "{\"text\":%s,\"data\":%s,\"bss\":%s}",$1,$2,$3}')
    tools=$(printf '{"gcc":"%s","pacman":"%s"}' "$(arm-none-eabi-gcc -dumpfullversion)" \
        "$(pacman -Q devkitARM libctru 2>/dev/null | tr '\n' ' ' | sed 's/ *$//')")
    python3 -m threeds_mcp.rosalina.cxi manifest "$OUT/rosalina.cxi" --cap "$SIZE_CAP" --out "$OUT/MANIFEST.json" \
        --field "luma_tag=$LUMA_TAG" --field "luma_commit=$STAMP_COMMIT" --field "mode=$MODE" --field "debug=$DEBUG" \
        --field "build_name=$([ "$STOCK" = 1 ] && echo "stock-$LUMA_TAG" || echo "$BUILD_NAME")" \
        --json-field "toolchain=$tools" --json-field "elf_size=$elfsize" --json-field "stock_modules=$modules"
    if [ "$DRILL" != 0 ]; then
        python3 -m threeds_mcp.rosalina.cxi drill "$OUT/rosalina.cxi" "$DRILL" "$OUT/rosalina-drill.cxi"
    fi
    [ -x "$HOST_CC" ] || [ -x "$HOST_CC.exe" ] || die "host C compiler $HOST_CC not found (B0-4 must not be skipped)"
    make -C "$RM/host" test CC="$HOST_CC"
}

do_pc() {
    PCB=${BUILD_PC:-$ROOT/../../tools/pc/build-pc}
    LIST="$OUT/pc.list"
    printf '%s\n' rosalina-mcp/build.sh rosalina-mcp/pins.env rosalina-mcp/patches rosalina-mcp/host rosalina-mcp/tools-win \
        rosalina-mcp/out/fetch-stamp.env rosalina-mcp/tools rosalina-mcp/stack-entries.txt rosalina-mcp/.upstream threeds_mcp/__init__.py threeds_mcp/rosalina \
        '!*__pycache__*' '!*/.upstream/**/build/*' > "$LIST"
    [ ! -d "$RM/src" ] || echo rosalina-mcp/src >> "$LIST"
    flags=""; [ "$STOCK" = 0 ] || flags="$flags --stock"; [ "$DEBUG" = 0 ] || flags="$flags --debug"
    [ "$DRILL" = 0 ] || flags="$flags --drill $DRILL"
    rm -rf "$OUT/pc"
    # shellcheck disable=SC2086 # $flags is a flag list on purpose
    python3 "$PCB" --owner rosalina-mcp --tree "$ROOT" --list "$LIST" --id "rosalina-$(date +%s)" --deadline 3600 --jobs 2 \
        --into "$OUT/pc" --devkitpro "${DEVKITPRO_PC_OVERRIDE:-$DEVKITPRO_PC}" --env "SIZE_CAP_OVERRIDE=$SIZE_CAP" \
        --pull 'rosalina-mcp/out/**' -- "sh rosalina-mcp/build.sh build$flags" || return $?
    cp -R "$OUT"/pc/rosalina-mcp/out/* "$OUT/"
    PYTHONPATH="$ROOT" python3 -m threeds_mcp.rosalina.cxi check "$OUT/rosalina.cxi" --cap "$SIZE_CAP"
    echo "sha256 $(shasum -a 256 "$OUT/rosalina.cxi" | cut -d' ' -f1)"
}

case "$STEP" in
    fetch) do_fetch ;;
    build) do_build ;;
    all) do_fetch; do_pc ;;
esac
