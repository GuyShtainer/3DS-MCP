#!/usr/bin/env bash
# public_check.sh: fail if the repo is not publishable as it stands.
#
# The project is public-ready at every commit: no personal data, no machine-local paths,
# no console addresses, no secrets, no game or console data, and the public docs present.
# Run from anywhere inside the repo; exits 1 and lists every problem it finds.
# A line that must keep a flagged string (e.g. a doc quoting a pattern) can carry the
# marker "public-check: allow".
set -u

root=$(git rev-parse --show-toplevel) || exit 2
cd "$root" || exit 2

fail=0
report() { printf 'public_check: %s\n' "$1"; fail=1; }

# 1. Public docs present.
for f in README.md STATUS.md LICENSE; do
  [ -f "$f" ] || report "missing $f"
done

# 2. Tracked file types that must never be committed.
banned_ext='\.(gba|gb|gbc|nds|3ds|cci|cia|3dsx|sav|bin|bmp|tik|cetk|elf)$'
git ls-files | grep -Ei "$banned_ext" | while read -r f; do
  printf 'public_check: tracked file of a banned type: %s\n' "$f"
done | grep . && fail=1

# 3. Content patterns: local paths, personal addresses, private IPv4, MAC addresses, secrets.
patterns=(
  '/Users/[A-Za-z0-9._-]+'
  '/home/[A-Za-z0-9._-]+/'
  '/private/(tmp|var)/'
  '[A-Za-z0-9._%+-]+@(gmail|yahoo|outlook|hotmail|icloud)\.com'
  '(^|[^0-9.])(10\.[0-9]{1,3}|192\.168|172\.(1[6-9]|2[0-9]|3[01]))\.[0-9]{1,3}\.[0-9]{1,3}([^0-9.]|$)'
  '([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}'
  '-----BEGIN [A-Z ]*PRIVATE KEY-----'
  'sk-ant-[A-Za-z0-9_-]{10,}'
  'gh[pousr]_[A-Za-z0-9]{20,}'
)
for p in "${patterns[@]}"; do
  hits=$(git grep -nIE -e "$p" -- . ':(exclude)LICENSE' | grep -v 'public-check: allow')
  [ -n "$hits" ] && report "pattern /$p/ found:"$'\n'"$hits"
done

# 4. Every commit uses the GitHub no-reply identity.
bad_ids=$(git log --format='%ae%n%ce' 2>/dev/null | sort -u | grep -v '@users\.noreply\.github\.com$')
[ -n "$bad_ids" ] && report "commit identities that are not no-reply:"$'\n'"$bad_ids"

[ "$fail" -eq 0 ] && echo "public_check: OK"
exit "$fail"
