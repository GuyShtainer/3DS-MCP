#!/usr/bin/env bash
# public_check.sh: fail if the repo is not publishable as it stands.
#
# The project is public-ready at every commit: no personal data, no machine-local paths,
# no console addresses, no secrets, no game or console data, and the public docs present.
#
# Usage: tools/public_check.sh [--staged | --tree | --history]
#   (default) --staged  the index; what the pre-commit hook runs
#   --tree              tracked + untracked-not-ignored files of the working tree
#   --history           every commit (added lines, messages, file names, sizes) + identities
#
# A line that must keep a flagged string (e.g. a doc quoting a pattern) carries the marker
# "public-check: allow". The marker never excuses a private-denylist match.
# Exceptions to the file-type and size gates: one repo-relative path per line in
# tools/public_allow.txt (# comments).
# Private values: ~/.config/3ds-mcp/public-denylist.txt (override: THREEDS_MCP_DENYLIST),
#   "literal:<s>"  exact substring, fails anywhere and in --history
#   "app:<s>"      exact substring, fails only under threeds_mcp/ testapp/ probe/ tests/ recipes/
# A matched private value is never printed, only file:line and the denylist line number.
# Portable: bash 3.2 and GNU; no mapfile, no grep -P.
set -u
export LC_ALL=C

mode=staged
case "${1:-}" in
  ""|--staged) mode=staged ;;
  --tree) mode=tree ;;
  --history) mode=history ;;
  *) echo "usage: $0 [--staged|--tree|--history]" >&2; exit 2 ;;
esac

root=$(git rev-parse --show-toplevel) || exit 2
cd "$root" || exit 2

T=$(mktemp -d "${TMPDIR:-/tmp}/public_check.XXXXXX") || exit 2
trap 'rm -rf "$T"' EXIT

fail=0
report() { printf 'public_check: %s\n' "$1"; fail=1; }
warn() { printf 'public_check: warning: %s\n' "$1"; }

MARK='public-check: allow'
CODE_DIRS='^(threeds_mcp|testapp|probe|tests|recipes)/'
WORD_FILES='^(README[.]md|STATUS[.]md|docs/progress[.]html|pyproject[.]toml|threeds_mcp/cli[.]py|(.*/)?RELEASE[^/]*[.]md|(.*/)?CHANGELOG[^/]*)$'
MAX_BYTES=524288
GOOD_ID='293649481+GuyShtainer@users.noreply.github.com'

# ---- build the content stream: $T/text (line text), $T/meta (path TAB loc TAB marker-flag) ----
: >"$T/text"; : >"$T/meta"
split_grep_output() {
  awk -v TXT="$T/text" -v META="$T/meta" -v mk="$MARK" '
    { if (match($0, /^[^:]*:[0-9]+:/)) {
        head = substr($0, 1, RLENGTH - 1); t = substr($0, RLENGTH + 1)
        n = index(head, ":"); p = substr(head, 1, n - 1); l = substr(head, n + 1)
        print t >> TXT
        printf "%s\t%s:%s\t%d\n", p, p, l, (index(t, mk) > 0) >> META
      } }'
}
case "$mode" in
  staged) git grep --cached -nI -e '' -- . ':(exclude)LICENSE' 2>/dev/null | split_grep_output ;;
  tree)   git grep --untracked -nI -e '' -- . ':(exclude)LICENSE' 2>/dev/null | split_grep_output ;;
  history)
    git log -p -U0 --all --no-color --no-ext-diff --format='@@@C %h' 2>/dev/null | awk -v TXT="$T/text" -v META="$T/meta" -v mk="$MARK" '
      /^@@@C / { h = $2; state = "msg"; path = "(message)"; ln = 0; next }
      state == "msg" && /^diff --git / { state = "hdr"; next }
      state == "msg" { t = $0; sub(/^    /, "", t);
        print t >> TXT; printf "%s\t%s:message\t%d\n", path, h, (index(t, mk) > 0) >> META; next }
      state == "hdr" && /^\+\+\+ b\// { path = substr($0, 7); next }
      state == "hdr" && /^@@ / { state = "body" }
      state == "body" && /^diff --git / { state = "hdr"; next }
      state == "body" && /^@@ / { }
      /^@@ / { if (match($0, /\+[0-9]+/)) ln = substr($0, RSTART + 1, RLENGTH - 1) + 0; next }
      state == "body" && /^\+/ { t = substr($0, 2); print t >> TXT
        printf "%s\t%s:%s:%d\t%d\n", path, h, path, ln, (index(t, mk) > 0) >> META; ln++ } '
    ;;
esac

# scan FLAGS PATTERN SCOPE-ERE RESPECT-MARKER -> prints loc of each hit
scan() {
  local flags=$1 pat=$2 scope=$3 respect=$4
  grep -n $flags -e "$pat" "$T/text" 2>/dev/null | cut -d: -f1 >"$T/nums"
  [ -s "$T/nums" ] || return 0
  awk -F'\t' -v scope="$scope" -v respect="$respect" '
    NR == FNR { want[$1] = 1; next }
    (FNR in want) { if (respect == 1 && $3 == 1) next
                    if (scope != "" && $1 !~ scope) next
                    print $2 }' "$T/nums" "$T/meta"
}
# check_pattern LABEL FLAGS PATTERN SCOPE RESPECT
check_pattern() {
  local out
  out=$(scan "$2" "$3" "$4" "$5" | sort -u)
  [ -n "$out" ] && report "$1 found at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
  return 0
}

# ---- 1. public docs present ----
case "$mode" in
  staged) have() { git ls-files --error-unmatch -- "$1" >/dev/null 2>&1; } ;;
  tree)   have() { [ -f "$1" ]; } ;;
  history) have() { git cat-file -e "HEAD:$1" 2>/dev/null; } ;;
esac
for f in README.md STATUS.md LICENSE; do
  have "$f" || report "missing $f"
done

# ---- 2. file list with sizes: $T/files = size TAB path ----
: >"$T/files"
case "$mode" in
  staged)
    git -c core.quotepath=off ls-files -s | while IFS=$'\t' read -r meta path; do
      set -- $meta
      sz=$(git cat-file -s "$2" 2>/dev/null || echo 0)
      printf '%s\t%s\n' "$sz" "$path"
    done >"$T/files" ;;
  tree)
    git -c core.quotepath=off ls-files -co --exclude-standard | while IFS= read -r path; do
      [ -f "$path" ] || continue
      printf '%s\t%s\n' "$(wc -c <"$path" | tr -d ' ')" "$path"
    done >"$T/files" ;;
  history)
    git rev-list --objects --all 2>/dev/null | git cat-file --batch-check='%(objecttype) %(objectsize) %(rest)' 2>/dev/null \
      | awk '$1 == "blob" && NF >= 3 { sz = $2; sub(/^blob [0-9]+ /, ""); printf "%s\t%s\n", sz, $0 }' >"$T/files"
    git -c core.quotepath=off log --all --name-only --format= 2>/dev/null | grep . | sort -u | while IFS= read -r path; do
      printf '0\t%s\n' "$path"
    done >>"$T/files" ;;
esac

sort -u "$T/files" >"$T/files.u" && mv "$T/files.u" "$T/files"

# allowlist: repo-relative paths, # comments
: >"$T/allow"
if [ -f tools/public_allow.txt ]; then
  sed -e 's/#.*$//' -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' tools/public_allow.txt | grep . >"$T/allow"
fi

banned_ext='[.](gba|gb|gbc|nds|3ds|cci|cia|3dsx|sav|bin|bmp|tik|cetk|elf|png|jpe?g|gif|mp4|mov|webm|zip|7z|tar|gz|pcap|pcapng|wav)$'
shot_re='[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}[.][0-9]{3}_(top|bot)'
while IFS=$'\t' read -r sz path; do
  [ -n "$path" ] || continue
  grep -qxF -e "$path" "$T/allow" && continue
  if printf '%s\n' "$path" | grep -Eiq -e "$banned_ext"; then
    report "file of a banned type (add to tools/public_allow.txt only if it is original art): $path"
  fi
  if [ "$sz" -gt "$MAX_BYTES" ] 2>/dev/null; then
    report "file over 512 KB ($sz bytes): $path"
  fi
  if printf '%s\n' "$path" | grep -Eq -e "$shot_re"; then
    report "screenshot-style file name (carries the console's local time): $path"
  fi
done <"$T/files"

# ---- 3. content patterns (all scopes; marker allowed) ----
check_pattern "local path" -E '/Users/[A-Za-z0-9._-]+' '' 1
check_pattern "local path" -E '/home/[A-Za-z0-9._-]+/' '' 1
check_pattern "local path" -E '/private/(tmp|var)/' '' 1
check_pattern "personal address" -E '[A-Za-z0-9._%+-]+@(gmail|yahoo|outlook|hotmail|icloud)\.com' '' 1
check_pattern "private IPv4" -E '(^|[^0-9.])(10\.[0-9]{1,3}|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]{1,3}\.[0-9]{1,3}([^0-9.]|$)' '' 1
check_pattern "MAC address" -E '([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}' '' 1
check_pattern "private key" -E '-----BEGIN [A-Z ]*PRIVATE KEY-----' '' 1
check_pattern "API key" -E 'sk-ant-[A-Za-z0-9_-]{10,}' '' 1
check_pattern "token" -E 'gh[pousr]_[A-Za-z0-9]{20,}' '' 1
check_pattern ".local hostname" -E '[A-Za-z0-9][A-Za-z0-9-]*[.]local([^A-Za-z0-9._-]|$)' '' 1
check_pattern "SD id0/id1 folder hash" -E '(^|[^0-9A-Fa-f])[0-9A-Fa-f]{32}([^0-9A-Fa-f]|$)' '' 1
check_pattern "friend-code shape" -E '(^|[^0-9-])[0-9]{4}-[0-9]{4}-[0-9]{4}([^0-9-]|$)' '' 1
check_pattern "screenshot file name" -E "$shot_re" '' 1

# ---- 4. banned words in user-facing text ----
words='backups?|roms?|dump(s|ed|ing)?|play your games|install any cia|cheats?|trainers?|bot for'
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

# ---- 6. private denylist ----
deny=${THREEDS_MCP_DENYLIST:-$HOME/.config/3ds-mcp/public-denylist.txt}
if [ ! -f "$deny" ]; then
  if [ "${CI:-}" = "true" ]; then
    warn "denylist not found (CI: private values cannot be checked here)"
  else
    report "denylist not found at the default or THREEDS_MCP_DENYLIST path; create it (see README, Contributing)"
  fi
else
  n=0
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
    out=$(scan -F "$val" "$scope" 0 | sort -u)
    [ -n "$out" ] && report "private value (denylist line $n) found at:"$'\n'"$(printf '%s\n' "$out" | sed 's/^/  /')"
    # file names (literal kind; app kind only for code dirs)
    while IFS=$'\t' read -r _ p; do
      [ -n "$p" ] || continue
      if [ "$kind" = app ] && ! printf '%s\n' "$p" | grep -Eq -e "$CODE_DIRS"; then continue; fi
      printf '%s\n' "$p" | grep -qF -e "$val" && report "a file name matches private value (denylist line $n)"
    done <"$T/files"
  done <"$deny"
fi

# ---- 7. commit identities ----
if [ "$mode" = history ]; then
  bad_ids=$(git log --all --format='%an <%ae>%n%cn <%ce>' 2>/dev/null | sort -u | grep -v -F -e "<$GOOD_ID>")
  [ -n "$bad_ids" ] && report "commit identities that are not $GOOD_ID: $(printf '%s\n' "$bad_ids" | wc -l | tr -d ' ') distinct (run: git log --all --format='%ae %ce' | sort -u)"
else
  bad_ids=$(git log --format='%ae%n%ce' 2>/dev/null | sort -u | grep -v '@users\.noreply\.github\.com$')
  [ -n "$bad_ids" ] && report "commit identities that are not no-reply:"$'\n'"$bad_ids"
fi

[ "$fail" -eq 0 ] && echo "public_check: OK ($mode)"
exit "$fail"
