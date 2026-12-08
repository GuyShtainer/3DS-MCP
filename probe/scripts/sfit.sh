#!/bin/sh
# sfit.sh <row> <label> [try]    one S-FIT row (FIT-PLAN section 4), with the long command filled in.
#   sh probe/scripts/sfit.sh A h1b-prefit          row A on the installed image named h1b-prefit
#   sh probe/scripts/sfit.sh A h1b-prefit 1        the same as try 1 (a file is never overwritten)
#   sh probe/scripts/sfit.sh A-judge h1b-prefit h1b-fit1   judge: BASE and FIT labels, the runs are picked by time (or give 3 run stems)
#   sh probe/scripts/sfit.sh new                   start a sitting: a new run folder sfit-<date>-<n> (the first line of every sitting)
#   sh probe/scripts/sfit.sh --dry-run B h1b-fit1  print the command and run nothing
# Rows: A B C D (a label each), A-judge C-judge (BASE FIT labels, or three run stems), B-judge (two labels or stems).  Labels:
# h1b-prefit, h1b-fit1, release-prefit, release-fit1; their sha256 comes from <sets>/<label>/MANIFEST-*.json.  The run folder of the
# sitting is kept in <state>/runs/sfit-current; `new` makes a fresh one, so an old sitting's runs and labels never meet a new one's.
# Overrides: PY (python), SFIT_SETS (the sets folder), SFIT_RUN (the run folder), THREEDS_MCP_STATE_DIR.
set -eu

dry=0
if [ "${1:-}" = "--dry-run" ]; then
    dry=1
    shift
fi
[ $# -ge 1 ] || { echo "usage: sh probe/scripts/sfit.sh [--dry-run] new | <row> <label|stems...> [try]" >&2; exit 2; }
row=$1
shift
case "$row" in
    new) [ $# -eq 0 ] || { echo "sfit.sh: new takes nothing" >&2; exit 2; } ;;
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
    A-judge|C-judge) [ $# -eq 2 ] || [ $# -eq 3 ] || { echo "sfit.sh: $row takes BASE FIT labels (or 3 run stems)" >&2; exit 2; } ;;
    B-judge) [ $# -eq 2 ] || { echo "sfit.sh: B-judge takes 2 labels (or 2 run stems)" >&2; exit 2; } ;;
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
# The sets folder: SFIT_SETS, else the fit2 lane's saved sets under this project (a worktree under .claude/worktrees/ reaches it by
# its project root).  A missing folder is refused by name below, never searched for in a sibling folder.
PROJECT=$ROOT
case "$ROOT" in */.claude/worktrees/*) PROJECT=${ROOT%%/.claude/worktrees/*} ;; esac
SETS=${SFIT_SETS:-"$PROJECT/.claude/worktrees/fit2/.lane-saved/sets"}
STATE=${THREEDS_MCP_STATE_DIR:-"$HOME/.local/state/3ds-mcp"}

# One run folder per sitting: `new` makes sfit-<date>-<n> (the next free n) and records it; every other line uses it.
if [ "$row" = "new" ]; then
    n=1
    while [ -e "$STATE/runs/sfit-$(date +%Y%m%d)-$n" ]; do n=$((n + 1)); done
    RUN="$STATE/runs/sfit-$(date +%Y%m%d)-$n"
    if [ "$dry" -eq 0 ]; then
        mkdir -p "$RUN"
        printf '%s\n' "$RUN" > "$STATE/runs/sfit-current"
    fi
    echo "new sitting folder: $RUN"
    exit 0
fi
if [ -n "${SFIT_RUN:-}" ]; then
    RUN=$SFIT_RUN
elif [ -s "$STATE/runs/sfit-current" ]; then
    RUN=$(cat "$STATE/runs/sfit-current")
else
    echo "sfit.sh: no sitting folder yet: run 'sh probe/scripts/sfit.sh new' first" >&2
    exit 2
fi
case "$row" in
    A|B|C|D)
        if [ "$dry" -eq 0 ] && [ ! -d "$SETS" ]; then
            echo "sfit.sh: the sets folder '$SETS' is missing (the saved images of the four labels): set SFIT_SETS to it" >&2
            exit 2
        fi ;;
esac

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
