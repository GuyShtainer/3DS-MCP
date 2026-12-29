#!/usr/bin/env bash
# public_check.sh: fail if the repo is not publishable as it stands.
set +x   # never trace: the denylist values must not reach a log
#
# The project is public-ready at every commit: no personal data, no machine-local paths,
# no console addresses, no secrets, no game or console data, and the public docs present.
#
# Usage: tools/public_check.sh [--staged | --tree | --history | --message FILE]
#   (default) --staged  the index, plus the identity the next commit would use; the pre-commit hook
#   --tree              tracked + untracked-not-ignored files of the working tree
#   --message FILE      only the (h), (j) and (k) token checks on a commit message file; the commit-msg hook
#   --history           every commit (added lines in all merge diffs, messages, file names, blob sizes)
#                       and every author/committer/tagger identity; refs: --branches --tags --remotes
#                       locally (never refs/stash), --all when CI=true
#
# A line that must keep a flagged string (e.g. a doc quoting a pattern) carries the marker
# "public-check: allow". The marker never excuses a private-denylist match.
# Exceptions to the file-type and size gates: tools/public_allow.txt, one "<path> <blob sha1>" per
# line (sha from: git hash-object <file>); a changed file must be re-approved. "#" comments.
# A line "<path> <blob sha1> content" also excuses that exact blob from the content-pattern scan (sections 3
# and 4; only for vendored upstream files kept byte-identical, or a past blob that history keeps and cannot rewrite).
# A plain line never does: its bytes are still scanned.
# The excuse is per blob, the same rule in --staged, --tree and --history (history: the file's
# post-image blob in each commit's diff); a one-byte change loses it. Never from the private denylist.
# Private values: ~/.config/3ds-mcp/public-denylist.txt (override: THREEDS_MCP_DENYLIST),
#   "literal:<s>"  exact case-sensitive substring, fails anywhere and in --history
#   "app:<s>"      exact case-sensitive substring, fails only under threeds_mcp/ testapp/ probe/ tests/ recipes/
# A matched private value is never printed, only file:line and the denylist line number.
# Always refused: symlinks, submodules, .gitattributes with binary/-diff/-text, control characters in
# file names. Binary content is scanned as text. Portable: bash 3.2 and GNU; no mapfile, no grep -P.
set -u
export LC_ALL=C

mode=staged
msgfile=
case "${1:-}" in
  ""|--staged) mode=staged ;;
  --message) mode=message; msgfile=${2:-}; [ -n "$msgfile" ] || { echo "usage: $0 --message FILE" >&2; exit 2; }
             case "$msgfile" in /*) ;; *) msgfile=$PWD/$msgfile ;; esac ;;
  --tree) mode=tree ;;
  --history) mode=history ;;
  *) echo "usage: $0 [--staged|--tree|--history|--message FILE]" >&2; exit 2 ;;
esac

here=$(cd "$(dirname "$0")" && pwd) || exit 2   # before the cd: $0 may be relative
root=$(git rev-parse --show-toplevel) || exit 2
cd "$root" || exit 2
git() { command git -c core.quotepath=off "$@"; }

T=$(mktemp -d "${TMPDIR:-/tmp}/public_check.XXXXXX") || exit 2
trap 'rm -rf "$T"' EXIT

ci=0; [ "${CI:-}" = "true" ] && ci=1
fail=0
report() { printf 'public_check: %s\n' "$1"; fail=1; }
warn() { printf 'public_check: warning: %s\n' "$1"; }

MARK='public-check: allow'
CODE_DIRS='^(threeds_mcp|testapp|debugprobe|probe|tests|recipes)/'
WORD_FILES='^(README[.]md|STATUS[.]md|docs/progress[.]html|pyproject[.]toml|threeds_mcp/cli[.]py|(.*/)?RELEASE[^/]*[.]md|(.*/)?CHANGELOG[^/]*)$'
MAX_BYTES=524288
GOOD_ID='293649481+GuyShtainer@users.noreply.github.com'
if [ "$ci" -eq 1 ]; then REFS='--all'; else REFS='--branches --tags --remotes'; fi

# ---- content stream: $T/text (line text), $T/meta (path TAB loc TAB marker-flag) ----
: >"$T/text"; : >"$T/meta"
split_grep_output() {   # git grep -z -n output with NULs turned into \001
  awk -v TXT="$T/text" -v META="$T/meta" -v mk="$MARK" 'BEGIN { FS = "\001" }
    { p = $1; l = $2; if (l !~ /^[0-9]+$/) next
      t = substr($0, length(p) + length(l) + 3)
      print t >> TXT
      printf "%s\t%s:%s\t%d\n", p, p, l, (index(t, mk) > 0) >> META }'
}
case "$mode" in
  staged) git grep --cached -z -n -a -e '' -- . 2>/dev/null | tr '\0' '\001' | split_grep_output ;;
  tree)   git grep --untracked -z -n -a -e '' -- . 2>/dev/null | tr '\0' '\001' | split_grep_output ;;
  history)
    git log -p -m -U0 --full-index --text --no-textconv --no-ext-diff --no-renames --no-color $REFS \
        --format='%x03C %h%n%B%n%x03E' 2>/dev/null | tr '\0' '\002' | awk -v TXT="$T/text" -v META="$T/meta" -v mk="$MARK" '
      function unq(s) { sub(/\t$/, "", s); if (substr(s, 1, 1) == "\"") { s = substr(s, 2); sub(/"$/, "", s) }; return s }
      substr($0, 1, 2) == "\003C" { h = $2; state = "msg"; path = "(message)"; ln = 0; next }
      state == "msg" { if (substr($0, 1, 2) == "\003E") { state = "pre"; next }
        print $0 >> TXT; printf "%s\t%s:message\t%d\n", path, h, (index($0, mk) > 0) >> META; next }
      /^diff --git / { state = "hdr"; path = ""; blob = ""; next }
      state == "hdr" && /^index [0-9a-f]+[.][.][0-9a-f]+/ { split($2, ib, /[.][.]/); blob = ib[2]; next }
      state == "hdr" && /^--- / { s = unq(substr($0, 5)); if (s != "/dev/null") { sub(/^a\//, "", s); path = s }; next }
      state == "hdr" && /^[+][+][+] / { s = unq(substr($0, 5)); if (s != "/dev/null") { sub(/^b\//, "", s); path = s }; next }
      state == "hdr" && /^@@ / { state = "body" }
      state == "body" && /^@@ / { if (match($0, /[+][0-9]+/)) ln = substr($0, RSTART + 1, RLENGTH - 1) + 0; next }
      state == "body" && /^[+]/ { t = substr($0, 2); print t >> TXT
        printf "%s\t%s:%s:%d\t%d\t%s\n", path, h, path, ln, (index(t, mk) > 0), blob >> META; ln++ }'
    ;;
esac

# grep_text GREP-ARGS -> what "grep -an GREP-ARGS $T/text" prints, in the same order. The text is cut at line ends into
# pieces that are searched side by side (one grep over the whole tree took up to 12 s, and there are many). $T/text is
# complete before the first call. A piece that cannot be cut or searched fails the check: it never counts as "no hit".
JOBS=8
grep_text() {
  local n i pids='' rc bad=0
  if [ ! -d "$T/pieces" ]; then
    mkdir "$T/pieces" || { echo "cannot make the pieces" >>"$T/greperr"; return 0; }
    n=$(wc -l <"$T/text"); PIECE=$(( n / JOBS + 1 ))
    if [ -s "$T/text" ]; then split -l "$PIECE" -a 2 "$T/text" "$T/pieces/p." || echo "cannot cut the text" >>"$T/greperr"; fi
    echo "$PIECE" >"$T/piece_lines"
  fi
  PIECE=$(cat "$T/piece_lines"); i=0
  for f in "$T"/pieces/p.*; do
    [ -f "$f" ] || continue
    { grep -an "$@" "$f" >"$T/raw.$i" 2>/dev/null; rc=$?; [ "$rc" -le 1 ] || exit 1
      awk -v off=$(( i * PIECE )) '{ c = index($0, ":"); print (substr($0, 1, c - 1) + off) substr($0, c) }' "$T/raw.$i" >"$T/hit.$i"; } &
    pids="$pids $!"; i=$(( i + 1 ))
  done
  for n in $pids; do wait "$n" || bad=1; done
  [ "$bad" -eq 0 ] || echo "a search failed" >>"$T/greperr"
  n=0; while [ "$n" -lt "$i" ]; do cat "$T/hit.$n"; n=$(( n + 1 )); done
}
# scan FLAGS PATTERN SCOPE-ERE RESPECT [SKIP-ERE [SKIP-PATHS-FILE]] -> prints loc of each hit
# RESPECT 1: the marker and the "content" lines excuse; 2: only the "content" lines (section 8); 0: nothing.
# SKIP-ERE / SKIP-PATHS-FILE (exact paths, one per line) drop hits in those files (section 8's own folders).
scan() {
  local flags=$1 pat=$2 scope=$3 respect=$4 skip=${5:-} skipf=${6:-}
  [ -n "$skipf" ] || skipf=/dev/null
  grep_text $flags -e "$pat" | cut -d: -f1 >"$T/nums"
  scan_nums "$scope" "$respect" "$skip" "$skipf"
}
# scan_nums SCOPE RESPECT SKIP SKIPF: the line numbers in $T/nums -> loc of each that the scope and the excuses keep
scan_nums() {
  local scope=$1 respect=$2 skip=${3:-} skipf=${4:-}
  [ -n "$skipf" ] || skipf=/dev/null
  [ -s "$T/nums" ] || return 0
  # respect=1 (content patterns) also skips blobs allowed "<path> <sha> content"; respect=0 (denylist) never.
  # Column 4 is the row's blob (history); in staged/tree it comes from $T/curblob (path TAB blob).
  awk -F'\t' -v scope="$scope" -v respect="$respect" -v okf="$T/okpairs" -v curf="$T/curblob" -v skip="$skip" -v skipf="$skipf" '
    BEGIN { while ((getline l < skipf) > 0) sp[l] = 1
            if (respect >= 1) {
              while ((getline l < okf) > 0) okp[l] = 1
              while ((getline l < curf) > 0) { split(l, a, "\t"); cur[a[1]] = a[2] } } }
    NR == FNR { want[$1] = 1; next }
    (FNR in want) { b = ($4 != "" ? $4 : cur[$1])
                    if (respect >= 1 && (($3 == 1 && respect == 1) || ((($1 " " b)) in okp))) next
                    if (scope != "" && $1 !~ scope) next
                    if (($1 in sp) || (skip != "" && $1 ~ skip)) next
                    print $2 }' "$T/nums" "$T/meta"
}
# scan_tok PATTERN SCOPE RESPECT KNOWN-FILE STRIP0X -> loc of each line holding a match whose token (the match without its left-edge
# character, upper-cased, a leading 0x dropped when STRIP0X is 1) is not a line of KNOWN-FILE. Hits are never printed, only their loc.
scan_tok() {
  local pat=$1 scope=$2 respect=$3 known=$4 strip=$5
  grep_text -oiE -e "$pat" | sed -E 's/^([0-9]+):([^0-9A-Fa-f]|[Ii][Dd])?/\1:/' | tr 'a-z' 'A-Z' \
    | awk -F: -v kf="$known" -v strip="$strip" 'BEGIN { while ((getline l < kf) > 0) k[l] = 1 }
        { t = substr($0, length($1) + 2); if (strip && t ~ /^0X/) t = substr(t, 3); if (!(t in k)) print $1 }' | sort -un >"$T/nums"
  scan_nums "$scope" "$respect"
}
check_pattern() {   # LABEL FLAGS PATTERN SCOPE RESPECT
  local out
  out=$(scan "$2" "$3" "$4" "$5" | sort -u)
  [ -n "$out" ] && report "$1 found at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
  return 0
}

# ---- IP token checks (R14b h, j, k): also the whole of the commit-msg hook's work (--message FILE) ----
modefile() { case "$mode" in staged|message) git show ":$1" 2>/dev/null ;; tree) cat -- "$1" 2>/dev/null ;; history) git show "HEAD:$1" 2>/dev/null ;; esac; }
WORD_OR_MSG="($WORD_FILES)|^[(]message[)]\$"
ip_token_checks() {
  local out
  # (h) a 0x token of 6 or more hex digits in a commit message or a word file, unless listed in tools/r14_msg_constants.txt
  modefile tools/r14_msg_constants.txt | sed -n 's/^[[:space:]]*\(0[xX][0-9A-Fa-f][0-9A-Fa-f]*\)\([^0-9A-Fa-f].*\)\{0,1\}$/\1/p' | tr 'a-z' 'A-Z' >"$T/msgconst"
  out=$(scan_tok '(^|[^A-Za-z0-9_])0x[0-9a-f]{6,}' "$WORD_OR_MSG" 0 "$T/msgconst" 0 | sort -u)
  [ -n "$out" ] && report "IP (R14b h): an 0x address token (6+ digits) not listed in tools/r14_msg_constants.txt at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
  # (j) a title-id token (0x optional) of a title class we did not build, unless it is own, `fake` or `public`
  modefile tools/r14_fake_ids.txt | awk -v E="$T/fakeerr" '
    { sub(/[[:space:]]*#.*$/, "") }
    /^[[:space:]]*$/ { next }
    ($1 == "fake" && NF == 2) || ($1 == "public" && NF >= 3) { t = toupper($2); sub(/^0X/, "", t)
      if (t ~ /^[0-9A-F]{16}$/) { print t; next } }
    { printf "%d\n", NR >> E }' >"$T/fakeids"
  [ -s "$T/fakeerr" ] && report "IP (R14b j): tools/r14_fake_ids.txt has a line that is not 'fake <id>', 'public <id> <source>' or a comment (line $(head -n 1 "$T/fakeerr"))"
  cat "$T/own" >>"$T/fakeids"
  out=$(scan_tok '(^|[^0-9A-Fa-f]|id)(0x)?0004(0000|0002|000e|008c)[0-9a-f]{8}' '' 0 "$T/fakeids" 1 | sort -u)
  [ -n "$out" ] && report "IP (R14b j): a title-id token not in tools/own_title_ids.txt or tools/r14_fake_ids.txt at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
  # (k) a code-list or patch URL (nothing excuses it)
  out=$(scan -iE '(https?|ftp)://[^[:space:]]*(cheat|codes?list|gateshark|actionreplay|patch(es)?db|romhack)' '' 0 | sort -u)
  [ -n "$out" ] && report "IP (R14b k): a code-list or patch URL at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
}

# --message FILE (the commit-msg hook): only the message's (h), (j) and (k) token checks, against the index's lists
if [ "$mode" = message ]; then
  [ -r "$msgfile" ] || { echo "public_check: cannot read $msgfile" >&2; exit 2; }
  awk '/^# -+ >8 -+[[:space:]]*$/ { exit } { print }' "$msgfile" | sed 's/\r$//' >"$T/text"
  awk '{ printf "(message)\tmessage:%d\t0\n", NR }' "$T/text" >"$T/meta"
  git show :tools/own_title_ids.txt 2>/dev/null | sed -n 's/^[[:space:]]*\([0-9A-Fa-f]\{16\}\)\([^0-9A-Fa-f].*\)\{0,1\}$/\1/p' | tr 'a-f' 'A-F' >"$T/own"
  ip_token_checks
  [ -s "$T/greperr" ] && report "a search of the text did not finish ($(head -n 1 "$T/greperr"))"
  [ "$fail" -eq 0 ] && echo "public_check: OK (message)"
  exit "$fail"
fi

# ---- 1. public docs present ----
case "$mode" in
  staged) have() { git ls-files --error-unmatch -- "$1" >/dev/null 2>&1; } ;;
  tree)   have() { [ -f "$1" ]; } ;;
  history) have() { git cat-file -e "HEAD:$1" 2>/dev/null; } ;;
esac
for f in README.md STATUS.md LICENSE; do
  have "$f" || report "missing $f"
done

# select_rows ROWS OUT EXTRA-NUMS GREP-OPTIONS...: the rows of ROWS (size TAB sha TAB path) whose path column matches the grep
# options, plus the rows numbered in EXTRA-NUMS, in order, into OUT. A filter may let more rows through than the old per-row
# test, never fewer: if cut or grep fails (grep exit above 1), every row goes through.
select_rows() {
  local rows=$1 out=$2 extra=$3 rc
  shift 3
  cut -f3 "$rows" >"$T/sel.paths" || { cp "$rows" "$out"; return; }
  grep -n "$@" "$T/sel.paths" >"$T/sel.hits"; rc=$?
  if [ "$rc" -gt 1 ]; then cp "$rows" "$out"; return; fi
  { cut -d: -f1 "$T/sel.hits"; cat "$extra"; } | sort -un >"$T/sel.nums"
  awk 'NR == FNR { w[$1] = 1; next } (FNR in w)' "$T/sel.nums" "$rows" >"$out" || cp "$rows" "$out"
}

# ---- 2. file list: $T/files = size TAB sha TAB path (sha empty in tree mode until needed) ----
: >"$T/files"
add_entry() {   # mode sha path size
  local m=$1 sha=$2 path=$3 sz=$4
  case "$path" in
    *[[:cntrl:]]*) report "file name with control characters (withheld)"; return ;;
  esac
  case "$m" in
    120000) report "tracked symlink (refused): $path"; return ;;
    160000) report "submodule (refused): $path"; return ;;
  esac
  printf '%s\t%s\t%s\n' "$sz" "$sha" "$path" >>"$T/files"
}
case "$mode" in
  staged)
    # one line per entry (NUL ends a record, a newline inside a name becomes \002: both stay control characters, so the
    # name is withheld as before); the sizes come from one batch call, one answer line per sha
    git ls-files -s -z | tr '\0\n' '\n\002' >"$T/slist"
    awk -F'\t' '{ split($1, a, " "); print a[2] }' "$T/slist" | git cat-file --batch-check='%(objectsize)' 2>/dev/null >"$T/ssizes"
    exec 3<"$T/ssizes"
    while IFS= read -r rec; do
      read -r sz <&3 || sz=0
      case "$sz" in ''|*[!0-9]*) sz=0 ;; esac
      meta=${rec%%$'\t'*}; path=${rec#*$'\t'}
      # shellcheck disable=SC2086  # the three words of "mode sha stage" are split on purpose
      set -- $meta
      add_entry "$1" "$2" "$path" "$sz"
    done <"$T/slist"
    exec 3<&- ;;
  tree)
    while IFS= read -r -d '' path; do
      if [ -L "$path" ]; then add_entry 120000 - "$path" 0; continue; fi
      if [ -d "$path" ]; then add_entry 160000 - "$path" 0; continue; fi
      [ -f "$path" ] || continue
      # sizes matter only above MAX_BYTES: a row gets 0 here and its real size below, for the few big files only.
      # An unreadable file keeps the old empty size (the row is then skipped by the readers, as before).
      case "$path" in *[[:cntrl:]]*) ;; *) if [ -r "$path" ]; then printf './%s\0' "$path" >>"$T/treefiles"; else add_entry 100644 - "$path" ""; continue; fi ;; esac
      add_entry 100644 - "$path" 0
    done < <(git ls-files -co --exclude-standard -z)
    if [ -s "$T/treefiles" ]; then
      # find on named files only (no walk); -size +Nc is exact bytes
      # if the helpers fail, every file is sized the old way (never fewer rows than needed)
      # shellcheck disable=SC2016  # the single quotes keep $@ and $MAXB for the inner shell on purpose
      if MAXB=$MAX_BYTES xargs -0 sh -c 'find "$@" -type f -size +"$MAXB"c -print' sh <"$T/treefiles" >"$T/bigs.raw" 2>/dev/null; then
        sed 's|^\./||' "$T/bigs.raw" >"$T/bigs"
      else
        tr '\0' '\n' <"$T/treefiles" | sed 's|^\./||' >"$T/bigs"
      fi
      if [ -s "$T/bigs" ]; then
        : >"$T/bigsz"
        while IFS= read -r bp; do
          printf '%s\t%s\n' "$bp" "$(wc -c <"$bp" | tr -d ' ')" >>"$T/bigsz"
        done <"$T/bigs"
        awk -F'\t' 'NR == FNR { big[$1] = $2; next } ($3 in big) { $1 = big[$3] } { print $1 "\t" $2 "\t" $3 }' OFS='\t' "$T/bigsz" "$T/files" >"$T/files.n" \
          && mv "$T/files.n" "$T/files"
      fi
    fi ;;
  history)
    : >"$T/pairs"
    state=meta; m=""; sha=""
    while IFS= read -r -d '' tok; do
      if [ "$state" = meta ]; then
        case "$tok" in
          :*) set -- $tok; m=${2:-}; sha=${4:-}; state=path ;;
        esac
      else
        state=meta
        case "$sha" in *[!0]*) printf '%s\t%s\t%s\n' "$m" "$sha" "$tok" >>"$T/pairs" ;; esac
      fi
    done < <(git log -m --raw --no-abbrev --no-renames -z $REFS --format= 2>/dev/null)
    sort -u "$T/pairs" >"$T/pairs.u"
    cut -f2 "$T/pairs.u" | git cat-file --batch-check='%(objectsize)' 2>/dev/null >"$T/sizes"
    exec 3<"$T/sizes"
    while IFS=$'\t' read -r m sha path; do
      read -r sz <&3 || sz=0
      case "$sz" in ''|*[!0-9]*) sz=0 ;; esac
      add_entry "$m" "$sha" "$path" "$sz"
    done <"$T/pairs.u"
    exec 3<&- ;;
esac

# allowlist: "<path> <blob sha1>[ content]" per line, # comments
: >"$T/allow"; : >"$T/allow.content"
case "$mode" in
  staged) git show :tools/public_allow.txt 2>/dev/null >"$T/allow.raw" ;;
  tree) cat tools/public_allow.txt 2>/dev/null >"$T/allow.raw" ;;
  history) git show HEAD:tools/public_allow.txt 2>/dev/null >"$T/allow.raw" ;;
esac
touch "$T/allow.raw"
n=0
allow_re='^.+ [0-9a-f]{40}( content)?[[:space:]]*$'
while IFS= read -r line || [ -n "$line" ]; do
  n=$((n + 1)); line=${line%$'\r'}
  case "$line" in ""|"#"*) continue ;; esac
  if [[ $line =~ $allow_re ]]; then
    line=${line%"${line##*[![:space:]]}"}
    case "$line" in
      *" content") line=${line% content}; printf '%s\n' "$line" >>"$T/allow.content" ;;
    esac
    printf '%s\n' "$line" >>"$T/allow"
  else
    report "tools/public_allow.txt line $n: expected '<path> <blob sha1>' or '<path> <blob sha1> content' (git hash-object <file>)"
  fi
done <"$T/allow.raw"

# content excuse: okpairs = "<path> <blob>" of the "content" lines (both modes and history use the pair);
# curblob = the current blob of those paths in --staged / --tree (history rows carry their own blob)
cp "$T/allow.content" "$T/okpairs"
: >"$T/curblob"
if [ "$mode" != history ]; then
  while IFS= read -r aline; do
    apath=${aline% *}
    case "$mode" in
      staged) cur=$(git ls-files -s -- "$apath" | awk '{print $2}') ;;
      tree) cur=$(git hash-object -- "$apath" 2>/dev/null) ;;
    esac
    [ -n "$cur" ] && printf '%s\t%s\n' "$apath" "$cur" >>"$T/curblob"
  done <"$T/allow.content"
fi

banned_ext='[.](gba|gb|gbc|nds|3ds|cci|cia|3dsx|sav|bin|bmp|tik|cetk|elf|png|jpe?g|gif|webp|heic|heif|avif|tga|tiff?|mp4|mov|webm|avi|mkv|zip|7z|tar|gz|xz|bz2|rar|pdf|pcap|pcapng|wav)$'
shot_re='[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}[.][0-9]{3}_(top|bot)'
# one pass picks the rows worth the loop: the type or screenshot patterns, or a size over the limit (a filter may let
# more through than needed, never fewer: the loop body still decides)
awk -F'\t' -v m="$MAX_BYTES" '($1 + 0 > m) { print NR }' "$T/files" >"$T/extra.nums" || seq 1 "$(wc -l <"$T/files")" >"$T/extra.nums"
select_rows "$T/files" "$T/cand.rows" "$T/extra.nums" -Ei -e "$banned_ext" -e "$shot_re"
while IFS=$'\t' read -r sz sha path; do
  [ -n "$path" ] || continue
  needs_allow=0
  printf '%s\n' "$path" | grep -Eiq -e "$banned_ext" && needs_allow=1
  [ "$sz" -gt "$MAX_BYTES" ] 2>/dev/null && needs_allow=1
  printf '%s\n' "$path" | grep -Eq -e "$shot_re" && needs_allow=1
  [ "$needs_allow" -eq 1 ] || continue
  # tree mode writes "-" for the sha (an empty field would collapse in read: tab is IFS whitespace)
  if [ -z "$sha" ] || [ "$sha" = - ]; then sha=$(git hash-object -- "$path" 2>/dev/null); fi
  grep -qxF -e "$path $sha" "$T/allow" && continue
  printf '%s\n' "$path" | grep -Eiq -e "$banned_ext" && report "file of a banned type (original art only, via tools/public_allow.txt '<path> <git hash-object sha>'): $path"
  [ "$sz" -gt "$MAX_BYTES" ] 2>/dev/null && report "file over 512 KB ($sz bytes; needs a tools/public_allow.txt entry): $path"
  printf '%s\n' "$path" | grep -Eq -e "$shot_re" && report "screenshot-style file name (carries the console's local time): $path"
done <"$T/cand.rows"

# ---- 3. content patterns (all scopes; marker allowed) ----
check_pattern "local path" -E '/Users/[A-Za-z0-9._-]+' '' 1
check_pattern "local path" -E '/home/[A-Za-z0-9._-]+/' '' 1
check_pattern "local path" -E '/private/(tmp|var)/' '' 1
check_pattern "personal address" -E '[A-Za-z0-9._%+-]+@(gmail|yahoo|outlook|hotmail|icloud)\.com' '' 1
check_pattern "private IPv4" -E '(^|[^0-9.])(10\.[0-9]{1,3}|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]{1,3}\.[0-9]{1,3}([^0-9.]|$)' '' 1
check_pattern "MAC address" -E '([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}' '' 1
check_pattern "MAC address" -E '([0-9A-Fa-f]{2}-){5}[0-9A-Fa-f]{2}' '' 1
check_pattern "private key" -E '-----BEGIN [A-Z ]*PRIVATE KEY-----' '' 1
check_pattern "API key" -E 'sk-ant-[A-Za-z0-9_-]{10,}' '' 1
check_pattern "token" -E 'gh[pousr]_[A-Za-z0-9]{20,}' '' 1
# a hostname ending in .local; not code like threading.local( or a file name like .env.local
check_pattern ".local hostname" -E '(^|[^A-Za-z0-9._-])([A-Za-z0-9-]+[.])*[A-Za-z0-9-]+[.]local([^A-Za-z0-9._(-]|$)' '' 1
# SD id0/id1: a 32-hex path segment (Nintendo 3DS/<hash>/...) or the hash right after id0/id1
check_pattern "SD id0/id1 folder hash" -Ei '[/\\][0-9a-f]{32}([^0-9a-f]|$)|id[01][^0-9a-z]{0,4}[0-9a-f]{32}([^0-9a-f]|$)' '' 1
check_pattern "friend-code shape" -E '(^|[^0-9-])[0-9]{4}[- ][0-9]{4}[- ][0-9]{4}([^0-9-]|$)' '' 1
check_pattern "screenshot file name" -E "$shot_re" '' 1
# .gitattributes must not hide content from the gate or from diffs
check_pattern ".gitattributes hides content (binary / -diff / -text)" -E '(^|[[:space:]])(binary|-diff|-text)([[:space:]]|$)' '(^|/)[.]gitattributes$' 0

# ---- 4. banned words in user-facing text ----
words='backups?|roms?|dump(s|ed|ing)?|play your games|install any cia|cheats?|trainers?|bot for'
# R14b: what the IP consult says our words must not promise (IP-b), inflected
words="$words|save editors?|mod your games|unlock(s|ed|ing)?|infinite(ly)?|god modes?|max(es|ed|ing)? out|hacks?|hacked|hacking"
check_pattern "banned word (PLAN.md section 6, Legal)" -Ei "(^|[^A-Za-z0-9_])($words)([^A-Za-z0-9_]|\$)" "$WORD_FILES" 1

# ---- 5. every *.rsf says Logo: Homebrew or None ----
case "$mode" in
  staged)  rsf_list=$(git ls-files -- '*.rsf'); rsf_cat() { git show ":$1"; } ;;
  tree)    rsf_list=$(git ls-files -co --exclude-standard -- '*.rsf'); rsf_cat() { cat "$1"; } ;;
  history) rsf_list=$(git ls-tree -r --name-only HEAD 2>/dev/null | grep '[.]rsf$'); rsf_cat() { git show "HEAD:$1"; } ;;
esac
printf '%s\n' "$rsf_list" | grep . | while IFS= read -r f; do
  rsf_cat "$f" 2>/dev/null | grep -Eq '^[[:space:]]*Logo[[:space:]]*:[[:space:]]*(Homebrew|None)([[:space:]]|$)' \
    || printf 'public_check: %s lacks "Logo: Homebrew" or "Logo: None"\n' "$f"
done | grep . && fail=1

# ---- 6. private denylist (no tracing in here) ----
{ set +x; } 2>/dev/null
deny=${THREEDS_MCP_DENYLIST:-$HOME/.config/3ds-mcp/public-denylist.txt}
if [ ! -f "$deny" ]; then
  if [ "$ci" -eq 1 ]; then
    warn "denylist not found (CI: private values cannot be checked here)"
  else
    report "denylist not found at the default or THREEDS_MCP_DENYLIST path; create it (see README, Contributing)"
  fi
else
  n=0; entries=0
  while IFS= read -r line || [ -n "$line" ]; do
    n=$((n + 1))
    line=${line%$'\r'}
    case "$line" in ""|"#"*) continue ;; esac
    kind=${line%%:*}; val=${line#*:}
    if [ "$kind" = "$line" ] || [ -z "$val" ]; then
      report "denylist line $n: expected literal:<s> or app:<s>"; continue
    fi
    case "$kind" in
      literal) scope='' ;;
      app) scope=$CODE_DIRS ;;
      *) report "denylist line $n: unknown kind"; continue ;;
    esac
    entries=$((entries + 1))
    out=$(scan -F "$val" "$scope" 0 | sort -u)
    [ -n "$out" ] && report "private value (denylist line $n) found at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
    # one report per tracked path that holds the value (an app value only counts under the code folders): the path
    # column, narrowed by the folder rule, then the fixed-string match, one pass each. If a helper fails the old loop runs.
    dn_ok=1
    cut -f3 "$T/files" >"$T/dn.all" || dn_ok=0
    if [ "$kind" = app ]; then
      grep -E -e "$CODE_DIRS" "$T/dn.all" >"$T/dn.paths"; [ $? -le 1 ] || dn_ok=0
    else
      cp "$T/dn.all" "$T/dn.paths" || dn_ok=0
    fi
    grep -F -e "$val" "$T/dn.paths" >"$T/dn.hits"; [ $? -le 1 ] || dn_ok=0
    if [ "$dn_ok" -eq 1 ]; then
      while IFS= read -r _; do report "a file name matches private value (denylist line $n)"; done <"$T/dn.hits"
    else
      while IFS=$'\t' read -r _ _ p; do
        [ -n "$p" ] || continue
        if [ "$kind" = app ] && ! printf '%s\n' "$p" | grep -Eq -e "$CODE_DIRS"; then continue; fi
        printf '%s\n' "$p" | grep -qF -e "$val" && report "a file name matches private value (denylist line $n)"
      done <"$T/files"
    fi
  done <"$deny"
  if [ "$entries" -eq 0 ]; then
    if [ "$ci" -eq 1 ]; then warn "denylist has no entries (CI)"; else report "denylist has no entries: a truncated or wrong file would check nothing"; fi
  fi
fi

# ---- 7. identities ----
email_of() { local s=${1#*<}; printf '%s' "${s%%>*}"; }
id_ok() {   # $1 = e-mail; CI accepts any GitHub no-reply, local requires the exact address
  if [ "$ci" -eq 1 ]; then
    case "$1" in *@users.noreply.github.com|noreply@github.com) return 0 ;; esac
    return 1
  fi
  [ "$1" = "$GOOD_ID" ]
}
case "$mode" in
  staged)
    for v in GIT_AUTHOR_IDENT GIT_COMMITTER_IDENT; do
      idv=$(git var "$v" 2>/dev/null) || { report "no git identity configured ($v)"; continue; }
      id_ok "$(email_of "$idv")" || report "the next commit would use an identity that is not $GOOD_ID ($v); fix git config user.email"
    done
    bad_ids=$(git log --format='%ae%n%ce' 2>/dev/null | sort -u | grep -v '@users\.noreply\.github\.com$')
    [ -n "$bad_ids" ] && report "existing commit identities that are not no-reply: $(printf '%s\n' "$bad_ids" | wc -l | tr -d ' ') distinct"
    ;;
  tree)
    bad_ids=$(git log --format='%ae%n%ce' 2>/dev/null | sort -u | grep -v '@users\.noreply\.github\.com$')
    [ -n "$bad_ids" ] && report "commit identities that are not no-reply: $(printf '%s\n' "$bad_ids" | wc -l | tr -d ' ') distinct"
    ;;
  history)
    nbad=0
    while IFS= read -r e; do
      [ -n "$e" ] || continue
      id_ok "$e" || nbad=$((nbad + 1))
    done < <( { git log $REFS --format='%ae%n%ce' 2>/dev/null
                git for-each-ref --format='%(taggeremail)' refs/tags 2>/dev/null | tr -d '<>'; } | sort -u )
    [ "$nbad" -gt 0 ] && report "$nbad distinct author/committer/tagger identities are not the no-reply address (git log $REFS --format='%ae %ce' | sort -u)"
    # addresses in commit messages (Co-Authored-By trailers): only no-reply addresses
    awk -F'\t' 'NR == FNR { txt[FNR] = $0; next }
      $1 == "(message)" { t = txt[FNR]
        while (match(t, /[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+/)) {
          a = substr(t, RSTART, RLENGTH); t = substr(t, RSTART + RLENGTH); sub(/[.]+$/, "", a)
          if (a !~ /@users[.]noreply[.]github[.]com$/ && a != "noreply@anthropic.com" && a != "noreply@github.com") { print $2; break } } }' \
      "$T/text" "$T/meta" | sort -u >"$T/msgaddr"
    [ -s "$T/msgaddr" ] && report "commit message carries an address that is not a no-reply one, at:"$'\n'"$(sed 's/^/  /' "$T/msgaddr")"
    ;;
esac

# ---- 8. game data (R14): no code lists, patches, memory maps or dumps of a title we did not make ----
# The marker "public-check: allow" does not excuse (a)-(d) or (f); only a "content" line in public_allow.txt
# (our own data) excuses a blob, per blob. Hits are listed as file:line, never content.
FIXD='^tests/fixtures/(codes|mods)/'
fcat() { case "$mode" in tree) cat -- "$1" 2>/dev/null ;; *) git cat-file blob "$2" 2>/dev/null ;; esac; }
case "$mode" in
  staged) git show :tools/own_title_ids.txt 2>/dev/null ;;
  tree) cat tools/own_title_ids.txt 2>/dev/null ;;
  history) git show HEAD:tools/own_title_ids.txt 2>/dev/null ;;
esac | sed -n 's/^[[:space:]]*\([0-9A-Fa-f]\{16\}\)\([^0-9A-Fa-f].*\)\{0,1\}$/\1/p' | tr 'a-f' 'A-F' >"$T/own"
own_has() { grep -qxF -e "$(printf '%s' "$1" | tr 'a-f' 'A-F')" "$T/own"; }
# (a) a code line (Luma's cheat format) anywhere outside tests/fixtures/codes/
out=$(scan -E '^([[:space:]]|[-*+>|`]|[0-9]+[.)])*[0-9A-Fa-f]{8} [0-9A-Fa-f]{8}([[:space:]]|[`|])*$' '' 2 '^tests/fixtures/codes/' | sort -u)
[ -n "$out" ] && report "game data (R14 a): a code line (XXXXXXXX YYYYYYYY shape) outside tests/fixtures/codes/ at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
# (e) a run of 256+ hex digits on one line (a pasted dump), outside our own vectors (a path excuse; any other blob needs its own "content" line)
echo 'rosalina-mcp/host/policy_vectors.txt' >"$T/e_paths"
out=$(scan -E '([0-9A-Fa-f]{128}){2}' '' 2 '' "$T/e_paths" | sort -u)
[ -n "$out" ] && report "game data (R14 e): a run of 256 or more hex digits on one line at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
# (b) cheats.txt, <16 hex>.txt, *.ips *.bps *.ups by file name, outside the two fixture folders;
# (c) a file inside them must carry an own title id (name, parent folder, "# title <id>" first line), and one is required
# (the loop runs only on the rows that can matter: a name of kind (b) at any depth, or a path in the fixture folders)
: >"$T/none.nums"
select_rows "$T/files" "$T/r14bc.rows" "$T/none.nums" -Ei -e '(^|/)(cheats[.]txt|[0-9a-f]{16}[.]txt|.*[.](ips|bps|ups))$' -e "$FIXD"
while IFS=$'\t' read -r _ sha path; do
  [ -n "$path" ] || continue
  base=${path##*/}
  if ! printf '%s\n' "$path" | grep -Eq -e "$FIXD"; then
    printf '%s\n' "$base" | grep -Eiq -e '^(cheats[.]txt|[0-9a-f]{16}[.]txt|.*[.](ips|bps|ups))$' \
      && report "game data (R14 b): a code list or patch file by name (keep it local): $path"
    continue
  fi
  ids=$(printf '%s\n' "$base" | sed -n 's/^\([0-9A-Fa-f]\{16\}\)\([.].*\)\{0,1\}$/\1/p')
  parent=${path%/*}; parent=${parent##*/}
  printf '%s\n' "$parent" | grep -Eq '^[0-9A-Fa-f]{16}$' && ids="$ids $parent"
  hid=$(fcat "$path" "$sha" | head -n 1 | tr -d '\000\r' | sed -n 's/^#[[:space:]]*title[[:space:]][[:space:]]*\([0-9A-Fa-f]\{16\}\)\([^0-9A-Fa-f].*\)\{0,1\}$/\1/p')
  ids="$ids $hid"
  found=0; okid=1
  for i in $ids; do found=1; own_has "$i" || okid=0; done
  if [ "$found" -eq 0 ]; then report "game data (R14 c): fixture with no title id (name, parent folder or '# title <id>' first line): $path"
  elif [ "$okid" -eq 0 ]; then report "game data (R14 c): fixture whose title id is not in tools/own_title_ids.txt: $path"; fi
done <"$T/r14bc.rows"
# (N3) a patch file renamed: line 1 of any file outside the two fixture folders starts like an IPS, BPS or UPS file
out=$(scan -E '^(PATCH|BPS1|UPS1)' '' 2 "$FIXD" | grep ':1$' | sort -u)
[ -n "$out" ] && report "game data (R14 b): a file that starts like an IPS/BPS/UPS patch (keep it local) at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
# (d) a tracked manifest with a symbol table for a title that is not ours, and (f) a tracked recipe with a rev3 step
# kind for a title that is not ours. TOML is read by tools/r14_recipes.py, which gets the files git sees as a list
# of "<path> TAB <content file>"; history lists every *.toml blob ever added, and (f) also each distinct recipes/ tree.
mkdir -p "$T/b"
blobfile() { [ -f "$T/b/$1" ] || git cat-file blob "$1" >"$T/b/$1" 2>/dev/null; printf '%s' "$T/b/$1"; }
: >"$T/dlist"
case "$mode" in
  tree) git ls-files -co --exclude-standard -z -- '*.toml' | while IFS= read -r -d '' f; do [ -f "$f" ] && [ ! -L "$f" ] && printf '%s\t%s\n' "$f" "$f"; done >"$T/dlist" ;;
  staged) git ls-files -s -z -- '*.toml' | while IFS= read -r -d '' rec; do
            # shellcheck disable=SC2086  # "mode sha stage" is split on purpose
            set -- ${rec%%$'\t'*}; sha=$2; printf '%s\t%s\n' "${rec#*$'\t'}" "$(blobfile "$sha")"; done >"$T/dlist" ;;
  history) while IFS=$'\t' read -r _ sha path; do
             case "$path" in *.toml) printf '%s\t%s\n' "$path" "$(blobfile "$sha")" ;; esac; done <"$T/files" >"$T/dlist" ;;
esac
case "$mode" in
  tree) kinds=tools/r14_kinds.txt ;;
  staged) git show :tools/r14_kinds.txt >"$T/kinds" 2>/dev/null; kinds=$T/kinds ;;
  history) git show HEAD:tools/r14_kinds.txt >"$T/kinds" 2>/dev/null; kinds=$T/kinds ;;
esac
[ -f "$kinds" ] || { : >"$T/kinds"; kinds=$T/kinds; }
if [ -s "$T/dlist" ]; then
  out=$(python3 -I "$here/r14_recipes.py" --symbols "$T/own" "$T/dlist" 2>&1); rrc=$?
  [ "$rrc" -eq 0 ] || report "game data (R14 d): ${out:-r14_recipes.py failed (exit $rrc)}"
fi
# (f) always runs: an empty or missing kinds file reaches r14_recipes.py and fails closed ([NO_KINDS], S7), never skips
if [ "$mode" = history ]; then
  : >"$T/seen_trees"
  for c in $(git log $REFS --full-history --format=%H -- recipes 2>/dev/null); do
    tr_id=$(git rev-parse -q --verify "$c:recipes" 2>/dev/null) || continue
    grep -qxF "$tr_id" "$T/seen_trees" && continue
    printf '%s\n' "$tr_id" >>"$T/seen_trees"
    git ls-tree -r "$c" -- recipes 2>/dev/null | while IFS=$'\t' read -r meta path; do
      case "$path" in *.toml) set -- $meta; printf '%s\t%s\n' "$path" "$(blobfile "$3")" ;; esac
    done >"$T/rlist"
    [ -s "$T/rlist" ] || continue
    out=$(python3 -I "$here/r14_recipes.py" --recipes "$kinds" "$T/own" "$T/rlist" 2>&1); rrc=$?
    [ "$rrc" -eq 0 ] || report "game data (R14 f, history, recipes tree of commit ${c%"${c#???????}"}): ${out:-r14_recipes.py failed (exit $rrc)}"
  done
elif [ -s "$T/dlist" ]; then
  out=$(python3 -I "$here/r14_recipes.py" --recipes "$kinds" "$T/own" "$T/dlist" 2>&1); rrc=$?
  [ "$rrc" -eq 0 ] || report "game data (R14 f): ${out:-r14_recipes.py failed (exit $rrc)}"
fi

# ---- 9. IP (R14b): the consult's lines. Hits are listed as file:line, never content. The marker excuses only (l); an allow line
# ("<path> <blob sha1>") excuses (g) per blob; (h), (j) and (k) are excused by nothing but their listed tokens (RESPECT 0: not the
# marker, not a "content" line); (l) by the marker; (m) by the marker too. ----
# (g) save and extdata container magics (DISA, DIFF) at byte 0 or 0x100, the kit manifest's first line, the copy folder's path
awk -F'\t' -v m="$mode" '{ print $3 "\t" (m == "tree" || $2 == "-" || $2 == "" ? $3 : $2) }' "$T/files" >"$T/magic_in"
if [ -s "$T/magic_in" ]; then
  python3 -I "$here/r14_magics.py" "$mode" "$T/magic_in" 2>/dev/null >"$T/magic_out" || report "IP (R14b g): tools/r14_magics.py failed"
  while IFS=$'\t' read -r path sha kind; do
    [ -n "$path" ] || continue
    [ "$mode" = tree ] && sha=$(git hash-object -- "$path" 2>/dev/null)
    grep -qxF -e "$path $sha" "$T/allow" && continue
    report "IP (R14b g): a save or extdata container magic ($kind) outside an allow line: $path"
  done <"$T/magic_out"
fi
# one awk pass keeps only the rows worth a look (a save-copy path, or a funding file, the second one case-blind); the loop runs on those
awk -F'\t' '$3 ~ /(^|\/)saves\/[0-9A-Fa-f]{16}\/[0-9]+\// || tolower($3) ~ /(^|\/)funding[.]ya?ml$/' "$T/files" >"$T/r14_rows"
while IFS=$'\t' read -r _ sha path; do
  [ -n "$path" ] || continue
  if printf '%s\n' "$path" | grep -Eq -e '(^|/)saves/[0-9A-Fa-f]{16}/[0-9]+/'; then
    [ -z "$sha" ] || [ "$sha" = - ] && sha=$(git hash-object -- "$path" 2>/dev/null)
    grep -qxF -e "$path $sha" "$T/allow" || report "IP (R14b g): a path shaped like the kit's pulled save copy (saves/<16 hex>/<digits>/): $path"
  fi
  # (l) a funding file
  printf '%s\n' "$path" | grep -Eiq -e '(^|/)FUNDING[.]ya?ml$' && report "IP (R14b l): a FUNDING file (no commerce): $path"
done <"$T/r14_rows"
ip_token_checks
# (l) commerce words, (m) kana or CJK ideographs (UTF-8 lead bytes under LC_ALL=C), both in the word files
check_pattern "IP (R14b l): commerce word" -Ei '(^|[^A-Za-z0-9_])(donat(e|es|ed|ing|ion|ions)|sponsor(s|ed|ing|ship)?|patreon|ko-fi|paypal|buy me a coffee)([^A-Za-z0-9_]|$)' "$WORD_FILES" 1
check_pattern "IP (R14b m): kana or CJK text (no Japan-facing promotion)" -E "$(printf '\343[\201-\203]|[\344-\351]|\343[\220-\277]|\357\275[\246-\277]|\357\276[\200-\237]')" "$WORD_FILES" 1

# ---- 10. IP (S12), --tree only: once the break-any or memory flag exists, the README must not say "your own apps only" ----
# Not in --staged (the pre-commit hook and a merge are not blocked by it); the push gate and CI run --tree. Hits are file:line.
if [ "$mode" = tree ] && [ -f threeds_mcp/calibration.py ] && [ -f README.md ]; then
  if sed -n '/^FLAG_NAMES/,/^)/p' threeds_mcp/calibration.py | grep -Eq '"(gdb_break_any|gdb_mem)"'; then
    out=$(grep -nEi -e 'your own apps only|restricted to your own apps' README.md | cut -d: -f1 | sed 's/^/README.md:/' | sort -u)
    [ -n "$out" ] && report "IP (S12): a break or memory flag is in FLAG_NAMES but the README still says the tools are for your own apps only, at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
  fi
fi

[ -s "$T/greperr" ] && report "a search of the text did not finish ($(head -n 1 "$T/greperr"))"
[ "$fail" -eq 0 ] && echo "public_check: OK ($mode)"
exit "$fail"
