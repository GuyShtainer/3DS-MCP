#!/usr/bin/env bash
# Self-test of tools/public_check.sh: a throwaway repo, one planted violation per check.
# Sensitive-looking strings are assembled at run time so this file passes the gate itself.
set -u
here=$(cd "$(dirname "$0")" && pwd)
W=$(mktemp -d "${TMPDIR:-/tmp}/pc_test.XXXXXX") || exit 2
trap 'rm -rf "$W"' EXIT
ID_NAME="Guy Shtainer"; ID_MAIL="293649481+GuyShtainer@users.noreply.github.com"
pass=0; failed=0
ok() { pass=$((pass + 1)); }
bad() { failed=$((failed + 1)); printf 'FAIL: %s\n' "$1"; }

# secret fragments, assembled
U=/Us; U="${U}ers/"; HOMEPATH="${U}someone"
GM="mail"; GM="x@g${GM}.com"
IP="192.1"; IP="${IP}68.7.9"
MACV="aa:bb:cc"; MACV="${MACV}:dd:ee:ff"
LH="my3ds"; LH="${LH}.lo"; LH="${LH}cal"
HASH="0123456789abcdef"; HASH="${HASH}0123456789abcdef"
FC="1234"; FC="${FC}-5678-9012"
SHOT="2026-10-19_12-00-00"; SHOT="${SHOT}.123_top"
PRIV="zq-secret"; PRIV="${PRIV}-host-77"
APPN="zq-appname"; APPN="${APPN}-x"
WORD="back"; WORD="${WORD}ups"
SK="sk-ant-"; SK="${SK}abcdefghijkl"

DENY="$W/deny.txt"
printf '# test\nliteral:%s\n\napp:%s\n' "$PRIV" "$APPN" >"$DENY"

new_repo() {
  R="$W/repo.$1"; rm -rf "$R"; mkdir -p "$R/tools"
  cp "$here/public_check.sh" "$here"/r14_*.py "$R/tools/"
  git -C "$R" init -q
  git -C "$R" config user.name "$ID_NAME"; git -C "$R" config user.email "$ID_MAIL"
  printf 'readme\n' >"$R/README.md"; printf 'status\n' >"$R/STATUS.md"; printf 'license\n' >"$R/LICENSE"
}
commit_all() { git -C "$R" add -A && git -C "$R" commit -qm "$1"; }
run_gate() { # run_gate [args] -> $out, $rc
  out=$(cd "$R" && THREEDS_MCP_DENYLIST="$DENY" tools/public_check.sh "$@" 2>&1); rc=$?
}

# clean repo passes in all modes
new_repo clean; commit_all init
for m in --staged --tree --history; do run_gate $m; [ "$rc" -eq 0 ] && ok || bad "clean repo fails $m: $out"; done

# content violations: name | file | line
check_content() {
  new_repo "$1"; printf '%s\n' "$3" >"$R/$2"; git -C "$R" add -A
  run_gate; [ "$rc" -ne 0 ] && ok || bad "$1 not caught (staged)"
  git -C "$R" commit -qm c; run_gate --history; [ "$rc" -ne 0 ] && ok || bad "$1 not caught (history)"
  printf '%s\n' "$3 public-check: allow" >"$R/$2"; git -C "$R" add -A
  case "$1" in privlit|privapp) ;; *) run_gate; [ "$rc" -eq 0 ] && ok || bad "$1 allow marker ignored: $out";; esac
}
check_content localpath notes.txt "see $HOMEPATH/x"
check_content gmail notes.txt "$GM"
check_content ipv4 notes.txt "host $IP end"
check_content mac notes.txt "mac $MACV"
check_content apikey notes.txt "key $SK"
check_content localhost notes.txt "ssh $LH"
check_content idhash notes.txt "folder /$HASH/"
check_content friend notes.txt "fc $FC"
check_content shotname notes.txt "file $SHOT.bmp-less"
check_content word README.md "a note about $WORD here"
check_content privlit notes.txt "x $PRIV y"

# app: value fails under code dirs only
new_repo app; mkdir -p "$R/threeds_mcp"; printf '%s\n' "name $APPN" >"$R/threeds_mcp/a.py"; git -C "$R" add -A
run_gate; [ "$rc" -ne 0 ] && ok || bad "app value in code dir not caught"
new_repo app3; mkdir -p "$R/debugprobe/core"; printf '%s\n' "name $APPN" >"$R/debugprobe/core/a.c"; git -C "$R" add -A
run_gate; [ "$rc" -ne 0 ] && ok || bad "app value in debugprobe/ not caught (CODE_DIRS)"
new_repo app2; printf '%s\n' "name $APPN" >"$R/notes.txt"; git -C "$R" add -A
run_gate; [ "$rc" -eq 0 ] && ok || bad "app value outside code dir wrongly caught: $out"

# banned word only in user-facing files
new_repo word2; printf '%s\n' "a $WORD note" >"$R/notes.txt"; git -C "$R" add -A
run_gate; [ "$rc" -eq 0 ] && ok || bad "banned word outside user-facing text wrongly caught"

# private value never echoed
new_repo echo; printf '%s\n' "x $PRIV y" >"$R/notes.txt"; git -C "$R" add -A
run_gate; case "$out" in *"$PRIV"*) bad "private value echoed" ;; *) ok ;; esac
run_gate --tree; case "$out" in *"$PRIV"*) bad "private value echoed (tree)" ;; *) ok ;; esac

# file types, allowlist, size, rsf, identity
for ext in png bin zip bmp mp4 pcap wav; do
  new_repo "ext$ext"; printf 'x' >"$R/file.$ext"; git -C "$R" add -A
  run_gate; [ "$rc" -ne 0 ] && ok || bad "banned type .$ext not caught"
done
new_repo allow; printf 'x' >"$R/art.png"; printf 'art.png %s\n' "$(git -C "$R" hash-object "$R/art.png")" >"$R/tools/public_allow.txt"; git -C "$R" add -A
run_gate; [ "$rc" -eq 0 ] && ok || bad "allowlisted file still failed: $out"
new_repo big; head -c 600000 /dev/zero | tr '\0' 'z' >"$R/big.txt"; git -C "$R" add -A
run_gate; [ "$rc" -ne 0 ] && ok || bad "512 KB size gate not caught"
new_repo rsf; printf 'Logo: Nintendo\n' >"$R/a.rsf"; git -C "$R" add -A
run_gate; [ "$rc" -ne 0 ] && ok || bad "bad rsf logo not caught"
new_repo rsf2; printf 'Logo: Homebrew\n' >"$R/a.rsf"; git -C "$R" add -A
run_gate; [ "$rc" -eq 0 ] && ok || bad "good rsf failed: $out"
new_repo ident; commit_all one
git -C "$R" -c user.email="someone@example.org" commit -q --allow-empty -m two
run_gate --history; [ "$rc" -ne 0 ] && ok || bad "wrong identity not caught"
new_repo missing; commit_all one
out=$(cd "$R" && THREEDS_MCP_DENYLIST="$W/nope.txt" tools/public_check.sh 2>&1); rc=$?
[ "$rc" -ne 0 ] && ok || bad "missing denylist should fail locally"
out=$(cd "$R" && CI=true THREEDS_MCP_DENYLIST="$W/nope.txt" tools/public_check.sh 2>&1); rc=$?
{ [ "$rc" -eq 0 ] && case "$out" in *warning*) true ;; *) false ;; esac; } && ok || bad "missing denylist should only warn in CI: $out"

# a worktree-style nested dir that is gitignored is never scanned
new_repo ign; mkdir -p "$R/.claude/worktrees/w"; printf '.claude/worktrees/\n' >"$R/.gitignore"
printf '%s\n' "$HOMEPATH" >"$R/.claude/worktrees/w/x.txt"; commit_all one
run_gate --tree; [ "$rc" -eq 0 ] && ok || bad "ignored worktree dir was scanned: $out"


# ======================= fix round: pre-review findings =======================
must_fail() { # name args...  (gate run with args must fail)
  local n=$1; shift; run_gate "$@"; [ "$rc" -ne 0 ] && ok || bad "$n not caught (${*:-staged})"
}
must_pass() {
  local n=$1; shift; run_gate "$@"; [ "$rc" -eq 0 ] && ok || bad "$n wrongly failed (${*:-staged}): $out"
}
EACUTE=$(printf '\303\251')
OTHER="x@example"; OTHER="${OTHER}.org"

# B1 commit messages are scanned in --history
new_repo B1a; printf 'x\n' >"$R/f.txt"; git -C "$R" add -A; git -C "$R" commit -qm "note $PRIV"
must_fail B1-message-literal --history
new_repo B1b; printf 'x\n' >"$R/f.txt"; git -C "$R" add -A; git -C "$R" commit -qm "see $HOMEPATH/x"
must_fail B1-message-localpath --history
new_repo B1c; printf 'x\n' >"$R/f.txt"; git -C "$R" add -A
git -C "$R" commit -qm "msg

Co-Authored-By: Someone <$OTHER>"
must_fail B1-trailer-foreign-address --history
new_repo B1d; printf 'x\n' >"$R/f.txt"; git -C "$R" add -A
git -C "$R" commit -qm "msg

Co-Authored-By: Claude Sonnet 5.5 <noreply@anthropic.com>"
must_pass B1-trailer-anthropic-ok --history

# B2 history: names with spaces and non-ASCII
new_repo B2a; printf '%s\n' "$HOMEPATH" >"$R/a b.txt"; commit_all c
must_fail B2-space-name --history
new_repo B2b; mkdir -p "$R/threeds_mcp"; printf '%s\n' "$APPN" >"$R/threeds_mcp/$EACUTE.py"; commit_all c
must_fail B2-nonascii-name-app-scope --history

# B3 colon in names
new_repo B3; printf '%s\n' "$PRIV" >"$R/a:b.txt"; git -C "$R" add -A
must_fail B3-colon-name; must_fail B3-colon-name --tree

# B4 non-ASCII names and the app: scope
new_repo B4; mkdir -p "$R/threeds_mcp"; printf '%s\n' "$APPN" >"$R/threeds_mcp/$EACUTE.py"; git -C "$R" add -A
must_fail B4-nonascii-app-scope; must_fail B4-nonascii-app-scope --tree

# B5 symlinks refused
new_repo B5; ln -s "$HOMEPATH" "$R/lnk"; git -C "$R" add -A
must_fail B5-symlink; must_fail B5-symlink --tree

# B6 binary content and gitattributes
new_repo B6a; printf 'a\0\nx %s y\n' "$PRIV" >"$R/n.txt"; git -C "$R" add -A
must_fail B6-nul-file; must_fail B6-nul-file --tree
git -C "$R" commit -qm c; must_fail B6-nul-file --history
new_repo B6b; printf '*.txt binary\n' >"$R/.gitattributes"; printf 'x %s\n' "$PRIV" >"$R/n.txt"; git -C "$R" add -A
must_fail B6-gitattributes-binary; must_fail B6-gitattributes-binary --tree
new_repo B6c; printf 'PNG\0%s\n' "$HOMEPATH" >"$R/art.png"; sha=$(git -C "$R" hash-object art.png)
printf 'art.png %s\n' "$sha" >"$R/tools/public_allow.txt"; git -C "$R" add -A
must_fail B6-allowlisted-binary-metadata; must_fail B6-allowlisted-binary-metadata --tree

# B7 identities: the commit about to be made, and tags
new_repo B7a; printf 'x\n' >"$R/f.txt"; git -C "$R" config user.email "me@example.org"; git -C "$R" add -A
must_fail B7-staged-identity
new_repo B7b; printf 'x\n' >"$R/f.txt"; commit_all c
git -C "$R" -c user.name=T -c user.email="t@example.org" tag -a -m t v1
must_fail B7-tagger-identity --history

# M1 merge commit resolution
new_repo M1; printf 'base\n' >"$R/f"; commit_all base
git -C "$R" checkout -q -b side; printf 's\n' >"$R/f"; commit_all s
git -C "$R" checkout -q -; printf 'm\n' >"$R/f"; commit_all m
git -C "$R" merge -q side >/dev/null 2>&1; printf '%s\n' "$PRIV" >"$R/f"; git -C "$R" add -A; git -C "$R" commit -qm merge
printf 'clean\n' >"$R/f"; commit_all after
must_fail M1-merge-resolution --history

# M2 empty or comment-only denylist
new_repo M2; commit_all c; printf '# only a comment\n\n' >"$W/empty.txt"
out=$(cd "$R" && THREEDS_MCP_DENYLIST="$W/empty.txt" tools/public_check.sh 2>&1); rc=$?
[ "$rc" -ne 0 ] && ok || bad "M2-empty-denylist should fail locally"
out=$(cd "$R" && CI=true THREEDS_MCP_DENYLIST="$W/empty.txt" tools/public_check.sh 2>&1); rc=$?
[ "$rc" -eq 0 ] && ok || bad "M2-empty-denylist should only warn in CI: $out"

# M3 false positives stay quiet, true positives stay loud
new_repo M3a; printf 'x = threading.local()\nsee .env.local and self.local(1)\nmd5 %s done\nphone 0501x\n' "$HASH" >"$R/notes.txt"  # public-check: allow
printf 'ok %s\n' "$(printf '%s' "$HASH" | cut -c1-31)" >>"$R/notes.txt"; git -C "$R" add -A
must_pass M3-false-positives
new_repo M3b; printf 'host a.lan.local\n' >"$R/notes.txt"; git -C "$R" add -A; must_fail M3-dotted-local-host  # public-check: allow
new_repo M3c; printf 'sd/Nintendo 3DS/%s/\n' "$HASH" >"$R/notes.txt"; git -C "$R" add -A; must_fail M3-id0-path
new_repo M3d; printf 'fc 1234 5678 9012\n' >"$R/notes.txt"; git -C "$R" add -A; must_fail M3-friend-code-space  # public-check: allow
new_repo M3e; printf 'mac aa-bb-cc-dd-ee-ff\n' >"$R/notes.txt"; git -C "$R" add -A; must_fail M3-mac-dash  # public-check: allow

# M4 allowlist keyed by blob sha
new_repo M4a; printf 'x' >"$R/art.png"; printf 'art.png\n' >"$R/tools/public_allow.txt"; git -C "$R" add -A
must_fail M4-path-only-entry
new_repo M4b; printf 'x' >"$R/art.png"; sha=$(git -C "$R" hash-object art.png)
printf 'art.png %s\n' "$sha" >"$R/tools/public_allow.txt"; git -C "$R" add -A; must_pass M4-sha-entry
printf 'changed' >"$R/art.png"; git -C "$R" add -A; must_fail M4-changed-file-needs-reapproval
commit_all c2

# M5 CI identity rule
new_repo M5; printf 'x\n' >"$R/f.txt"; git -C "$R" add -A
git -C "$R" -c user.email="12345+bob@users.noreply.github.com" commit -qm c
must_fail M5-local-exact-identity --history
out=$(cd "$R" && CI=true THREEDS_MCP_DENYLIST="$DENY" tools/public_check.sh --history 2>&1); rc=$?
[ "$rc" -eq 0 ] && ok || bad "M5-ci-accepts-noreply: $out"
new_repo M5b; printf 'x\n' >"$R/f.txt"; git -C "$R" add -A; git -C "$R" -c user.email="bob@example.org" commit -qm c
out=$(cd "$R" && CI=true THREEDS_MCP_DENYLIST="$DENY" tools/public_check.sh --history 2>&1); rc=$?
[ "$rc" -ne 0 ] && ok || bad "M5-ci-rejects-real-address"

# M6 workflow pins (full commit SHAs, PR head checkout, dated container)
wf="$here/../.github/workflows/ci.yml"
if [ -f "$wf" ]; then
  if grep -E '^[[:space:]]*-?[[:space:]]*uses:' "$wf" | grep -Evq '@[0-9a-f]{40}([[:space:]]|$)'; then bad "M6-action-not-sha-pinned"; else ok; fi
  grep -q 'pull_request' "$wf" && grep -q 'github.event.pull_request.head.sha' "$wf" && ok || bad "M6-pr-head-sha"
  grep -E '^[[:space:]]*container:' "$wf" | grep -Eq ':latest|devkitarm[[:space:]]*$' && bad "M6-container-floating" || ok
fi

# M7 history scope: local = branches/tags/remotes, never refs/stash; CI = all
new_repo M7a; printf 'x\n' >"$R/f.txt"; commit_all c
printf '%s\n' "$PRIV" >"$R/g.txt"; git -C "$R" add -A; git -C "$R" commit -qm bad
bad_commit=$(git -C "$R" rev-parse HEAD); git -C "$R" reset -q --hard HEAD~1
git -C "$R" update-ref refs/stash "$bad_commit"
must_pass M7-local-ignores-stash --history
out=$(cd "$R" && CI=true THREEDS_MCP_DENYLIST="$DENY" tools/public_check.sh --history 2>&1); rc=$?
[ "$rc" -ne 0 ] && ok || bad "M7-ci-scans-all-refs"
new_repo M7b; printf 'x\n' >"$R/f.txt"; commit_all c; git -C "$R" checkout -q -b lane
printf '%s\n' "$PRIV" >"$R/g.txt"; commit_all bad; git -C "$R" checkout -q -
must_fail M7-local-scans-other-branches --history

# M8 LICENSE is scanned
new_repo M8; printf 'text %s\n' "$HOMEPATH" >"$R/LICENSE"; git -C "$R" add -A; must_fail M8-license-scanned

# minor: control chars, submodules, more banned types, -x, echo in more places
new_repo m1; printf 'x' >"$R/$(printf 'a\nb.txt')"; git -C "$R" add -A; must_fail m-newline-name; must_fail m-newline-name --tree
new_repo m2; commit_all c
git -C "$R" update-index --add --cacheinfo 160000,"$(git -C "$R" rev-parse HEAD)",sub; must_fail m-submodule
for ext in webp heic avi mkv xz rar pdf; do
  new_repo "m3$ext"; printf 'x' >"$R/f.$ext"; git -C "$R" add -A; must_fail "m-banned-.$ext"
done
new_repo m4; printf '%s\n' "x $PRIV y" >"$R/notes.txt"; commit_all c
run_gate --history; case "$out" in *"$PRIV"*) bad "private value echoed (history)" ;; *) ok ;; esac
out=$(cd "$R" && THREEDS_MCP_DENYLIST="$DENY" bash -x tools/public_check.sh 2>&1); case "$out" in *"$PRIV"*) bad "private value echoed under bash -x" ;; *) ok ;; esac
new_repo m5; printf '%s\n' "x" >"$R/$PRIV.txt"; git -C "$R" add -A
run_gate; case "$out" in *"$PRIV"*) bad "private value echoed via file name" ;; *) [ "$rc" -ne 0 ] && ok || bad "file name with private value not caught" ;; esac
new_repo m6; mkdir -p "$R/threeds_mcp"; printf '%s\n' "$APPN" >"$R/threeds_mcp/a.py"; git -C "$R" add -A
run_gate; case "$out" in *"$APPN"*) bad "app value echoed" ;; *) ok ;; esac

# B2 (R14 review): --tree used to skip section 2 (banned types, size, screenshot names) and section 6's file-name check
new_repo t1; printf 'x' >"$R/game.gba"; must_fail T-tree-banned-type --tree
new_repo t2; head -c 600000 /dev/zero | tr '\0' 'z' >"$R/big.txt"; must_fail T-tree-over-512KB --tree
new_repo t3; printf 'x' >"$R/shot_${SHOT}.txt"; must_fail T-tree-screenshot-name --tree
new_repo t4; printf 'x' >"$R/$PRIV.txt"; must_fail T-tree-denylisted-file-name --tree
new_repo t5; printf 'x' >"$R/game.gba"; commit_all c
printf '%s %s\n' "game.gba" "$(git -C "$R" hash-object game.gba)" >"$R/tools/public_allow.txt"; must_pass T-tree-allowlisted-binary --tree

# IP (S12): the README rule, --tree only. FLAG_NAMES holding gdb_break_any or gdb_mem + the phrase = fail; either alone = pass
mk_flags() { mkdir -p "$R/threeds_mcp"; printf 'FLAG_NAMES: tuple[str, ...] = (\n    "camera",\n    "%s",\n)\n' "$1" >"$R/threeds_mcp/calibration.py"; }
for fl in gdb_break_any gdb_mem; do
  new_repo "s12a$fl"; mk_flags "$fl"; printf 'The debugger is restricted to your own apps.\n' >"$R/README.md"; git -C "$R" add -A
  must_fail "S12-flag-$fl-with-phrase" --tree
  new_repo "s12b$fl"; mk_flags "$fl"; printf 'Your own apps only, said loudly.\n' >"$R/README.md"; git -C "$R" add -A
  must_fail "S12-flag-$fl-with-phrase-2" --tree
  must_pass "S12-staged-never-blocked-$fl" --staged
  new_repo "s12c$fl"; mk_flags "$fl"; printf 'Works on titles you listed and software you own.\n' >"$R/README.md"; git -C "$R" add -A
  must_pass "S12-flag-$fl-without-phrase" --tree
done
new_repo s12d; mk_flags camera; printf 'A debugger for your own apps only.\n' >"$R/README.md"; git -C "$R" add -A
must_pass S12-phrase-without-flag --tree
new_repo s12e; printf 'A debugger for your own apps only.\n' >"$R/README.md"; git -C "$R" add -A
must_pass S12-phrase-without-calibration-file --tree

echo "test_public_check: $pass passed, $failed failed"
[ "$failed" -eq 0 ]
