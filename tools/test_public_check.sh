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
  cp "$here/public_check.sh" "$R/tools/"
  git -C "$R" init -q
  git -C "$R" config user.name "$ID_NAME"; git -C "$R" config user.email "$ID_MAIL"
  printf 'readme\n' >"$R/README.md"; printf 'status\n' >"$R/STATUS.md"; printf 'license\n' >"$R/LICENSE"
}
commit_all() { git -C "$R" add -A && git -C "$R" commit -qm "$1"; }
run_gate() { # run_gate [args] -> $out, $rc
  out=$(cd "$R" && THREEDS_MCP_DENYLIST="$DENY" tools/public_check.sh "$@" 2>&1); rc=$?
}
expect_fail() { # name: stage mode must fail
  run_gate; [ "$rc" -ne 0 ] && ok || bad "$1 not caught (staged)"
  run_gate --tree; [ "$rc" -ne 0 ] && ok || bad "$1 not caught (tree)"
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
check_content idhash notes.txt "folder $HASH"
check_content friend notes.txt "fc $FC"
check_content shotname notes.txt "file $SHOT.bmp-less"
check_content word README.md "a note about $WORD here"
check_content privlit notes.txt "x $PRIV y"

# app: value fails under code dirs only
new_repo app; mkdir -p "$R/threeds_mcp"; printf '%s\n' "name $APPN" >"$R/threeds_mcp/a.py"; git -C "$R" add -A
run_gate; [ "$rc" -ne 0 ] && ok || bad "app value in code dir not caught"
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
new_repo allow; printf 'x' >"$R/art.png"; printf 'art.png\n' >"$R/tools/public_allow.txt"; git -C "$R" add -A
run_gate; [ "$rc" -eq 0 ] && ok || bad "allowlisted file still failed: $out"
new_repo big; head -c 600000 /dev/zero | tr '\0' 'a' >"$R/big.txt"; git -C "$R" add -A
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

echo "test_public_check: $pass passed, $failed failed"
[ "$failed" -eq 0 ]
