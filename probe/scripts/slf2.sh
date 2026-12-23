#!/bin/sh
# slf2.sh <row> [try]   one launch probe row of the S-FIT + S-LF2 sitting, with the long command filled in.
#   sh probe/scripts/slf2.sh R2          run the row
#   sh probe/scripts/slf2.sh R2b 1       the same, as try 1 (writes p04c_r2b_try1.json)
#   sh probe/scripts/slf2.sh --dry-run R2   print the command and run nothing
# The run folder is kept in <state>/runs/slf2-current, so every row of one sitting lands together.  The console's address
# comes from the probe's own config path (console.toml); nothing console-specific is in this file.
#   sh probe/scripts/slf2.sh PRE start   preflight before the sitting (HOME in front, no app); PRE 8b: before row 8b (test app in front)
#   SLF2_CLOSE_BUILD=<n> sh probe/scripts/slf2.sh CREF   sitting row C1 (the module's refusal of APP_CLOSE): <n> is the build number of
#   the LAUNCH build the console runs now (it changes with every build, so the caller gives it; there is no constant here).
#   Only the launch build has the launch frames: the release build has no launch and answers UNSUPPORTED, so the row would fail there.
#   PRE shows the guard bind as information only; the row's own probe still needs `b` + `y` in the guard window.
# Overrides: PY (python), SLF2_ELF (the ELF of the installed test app; needed by R2, R2b, R4, R5, R6, R8, R9, R10, no default), SLF2_RUN (the run folder), THREEDS_MCP_STATE_DIR.
set -eu

dry=0
if [ "${1:-}" = "--dry-run" ]; then
    dry=1
    shift
fi
[ $# -ge 1 ] && [ $# -le 2 ] || { echo "usage: sh probe/scripts/slf2.sh [--dry-run] <row> [try]" >&2; exit 2; }
row=$1
try=${2:-}
case "$row" in
    R0|R1|R2|R2b|R3a|R3b|R3c|R3route|R4|R5|R6|R7|R8|R9|R10|T0|T1|T2|T3|T4|DBGFAIL|CREF|PRE) ;;
    *) echo "slf2.sh: unknown row '$row'" >&2; exit 2 ;;
esac
if [ "$row" = "PRE" ]; then
    case "$try" in
        start|8b) ;;
        *) echo "slf2.sh: PRE needs a mode: start or 8b" >&2; exit 2 ;;
    esac
else
    case "$try" in
        ""|[0-9]|[0-9][0-9]) ;;
        *) echo "slf2.sh: try must be a number" >&2; exit 2 ;;
    esac
fi

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
# The venv python: $PY, else the nearest .venv above this checkout (any worktree depth), else python3.
if [ -z "${PY:-}" ]; then
    PY=python3
    dir=$ROOT
    while [ "$dir" != "/" ]; do
        if [ -x "$dir/.venv/bin/python" ]; then
            PY="$dir/.venv/bin/python"
            break
        fi
        dir=$(dirname "$dir")
    done
fi
if [ "$row" = "PRE" ]; then
    if [ "$dry" -eq 1 ]; then
        echo "cd $ROOT && $PY -m probe.scripts.slf2_pre $try"
        exit 0
    fi
    cd "$ROOT"
    exec "$PY" -m probe.scripts.slf2_pre "$try"
fi
# No default symbol file: a wrong default gives the address of another app, which is worse than none.
ELF=${SLF2_ELF:-}
case "$row" in
    R2|R2b|R4|R5|R6|R8|R9|R10)
        if [ -z "$ELF" ]; then
            echo "slf2.sh: $row needs SLF2_ELF=<the ELF of the test app that is installed on the console>" >&2
            exit 2
        fi
        ;;
esac
STATE=${THREEDS_MCP_STATE_DIR:-"$HOME/.local/state/3ds-mcp"}

if [ -n "${SLF2_RUN:-}" ]; then
    RUN=$SLF2_RUN
elif [ -s "$STATE/runs/slf2-current" ]; then
    RUN=$(cat "$STATE/runs/slf2-current")
else
    RUN="$STATE/runs/slf2-$(date -u +%Y%m%dT%H%M%SZ)"
    if [ "$dry" -eq 0 ]; then
        mkdir -p "$STATE/runs"
        printf '%s\n' "$RUN" > "$STATE/runs/slf2-current"
    fi
fi

# The rows that need no console symbol, and the rows that need R4's winning flags.
set -- --row "$row" --run-dir "$RUN"
case "$row" in
    R2|R2b|R4|R5|R6|R8|R9|R10)
        if [ -f "$ELF" ]; then
            frame=$(arm-none-eabi-nm "$ELF" | awk '$3 == "g_frame" { print "0x" $1 }')
            [ -n "$frame" ] || { echo "slf2.sh: g_frame not in $ELF" >&2; exit 1; }
            set -- "$@" --sym "g_frame=$frame"
        elif [ "$dry" -eq 0 ]; then
            echo "slf2.sh: the test app's ELF is not at $ELF (set SLF2_ELF)" >&2
            exit 1
        else
            set -- "$@" --sym "g_frame=<from $ELF>"
        fi
        ;;
esac
case "$row" in
    R5|R6|R8|R9)
        if [ -s "$RUN/ns_flags.txt" ]; then
            set -- "$@" --ns-flags "$(cat "$RUN/ns_flags.txt")"
        elif [ "$dry" -eq 0 ]; then
            echo "slf2.sh: $row needs R4 first: $RUN/ns_flags.txt is missing" >&2
            exit 1
        else
            set -- "$@" --ns-flags "<from R4>"
        fi
        ;;
esac
if [ "$row" = "CREF" ]; then
    case "${SLF2_CLOSE_BUILD:-}" in
        ""|*[!0-9]*) echo "slf2.sh: CREF needs SLF2_CLOSE_BUILD=<n>, the build number of the launch build the console runs (digits only)" >&2; exit 2 ;;
    esac
    set -- "$@" --close-refuse-build "$SLF2_CLOSE_BUILD"
fi
[ -z "$try" ] || set -- "$@" --try "$try"

if [ "$dry" -eq 1 ]; then
    echo "cd $ROOT && $PY -m probe.scripts.p04c_launch $*"
    exit 0
fi
cd "$ROOT"
exec "$PY" -m probe.scripts.p04c_launch "$@"
