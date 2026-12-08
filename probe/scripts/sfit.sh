#!/bin/sh
# sfit.sh <row> <label> [try]    one S-FIT row (FIT-PLAN section 4), with the long command filled in.
#   sh probe/scripts/sfit.sh A h1b-prefit          row A on the installed image named h1b-prefit
#   sh probe/scripts/sfit.sh A h1b-prefit 1        the same as try 1 (a file is never overwritten)
#   sh probe/scripts/sfit.sh A-judge sfit_a_h1b-prefit sfit_a_h1b-fit1 sfit_a_h1b-prefit_try1   judge from the stored runs
#   sh probe/scripts/sfit.sh --dry-run B h1b-fit1  print the command and run nothing
# Rows: A B C D (a label each), A-judge C-judge (three run stems), B-judge (two).  Labels: h1b-prefit, h1b-fit1, release-prefit,
# release-fit1; their sha256 comes from <sets>/<label>/MANIFEST-*.json.  The run folder is kept in <state>/runs/sfit-current.
# Overrides: PY (python), SFIT_SETS (the sets folder), SFIT_RUN (the run folder), THREEDS_MCP_STATE_DIR.
set -eu

dry=0
if [ "${1:-}" = "--dry-run" ]; then
    dry=1
    shift
fi
[ $# -ge 1 ] || { echo "usage: sh probe/scripts/sfit.sh [--dry-run] <row> <label|stems...> [try]" >&2; exit 2; }
row=$1
shift
case "$row" in
    A|B|C|D)
        [ $# -ge 1 ] && [ $# -le 2 ] || { echo "sfit.sh: $row takes a label and an optional try number" >&2; exit 2; }
        case "$1" in
            *[!a-z0-9-]*|"") echo "sfit.sh: label '$1' is not lowercase letters, digits and dashes" >&2; exit 2 ;;
        esac
        case "${2:-}" in
            ""|[0-9]|[0-9][0-9]) ;;
            *) echo "sfit.sh: try must be a number" >&2; exit 2 ;;
        esac
        ;;
    A-judge|C-judge) [ $# -eq 3 ] || { echo "sfit.sh: $row takes 3 run stems" >&2; exit 2; } ;;
    B-judge) [ $# -eq 2 ] || { echo "sfit.sh: B-judge takes 2 run stems" >&2; exit 2; } ;;
    *) echo "sfit.sh: unknown row '$row'" >&2; exit 2 ;;
esac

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
# The sets folder: from the main checkout, or from a sibling lane worktree.
if [ -n "${SFIT_SETS:-}" ]; then
    SETS=$SFIT_SETS
elif [ -d "$ROOT/.claude/worktrees/fit2/.lane-saved/sets" ]; then
    SETS="$ROOT/.claude/worktrees/fit2/.lane-saved/sets"
else
    SETS="$ROOT/../fit2/.lane-saved/sets"
fi
STATE=${THREEDS_MCP_STATE_DIR:-"$HOME/.local/state/3ds-mcp"}

if [ -n "${SFIT_RUN:-}" ]; then
    RUN=$SFIT_RUN
elif [ -s "$STATE/runs/sfit-current" ]; then
    RUN=$(cat "$STATE/runs/sfit-current")
else
    RUN="$STATE/runs/sfit-$(date -u +%Y%m%dT%H%M%SZ)"
    if [ "$dry" -eq 0 ]; then
        mkdir -p "$STATE/runs"
        printf '%s\n' "$RUN" > "$STATE/runs/sfit-current"
    fi
fi

# Rows: <row> <label> [--try N]; judges: <row> <stem>...
case "$row" in
    A|B|C|D)
        label=$1
        shift
        set -- "$row" "$label" --run-dir "$RUN" --manifest-dir "$SETS" ${1:+--try "$1"}
        ;;
    *) set -- "$row" "$@" --run-dir "$RUN" ;;
esac

if [ "$dry" -eq 1 ]; then
    echo "cd $ROOT && $PY -m probe.scripts.sfit $*"
    exit 0
fi
cd "$ROOT"
exec "$PY" -m probe.scripts.sfit "$@"
