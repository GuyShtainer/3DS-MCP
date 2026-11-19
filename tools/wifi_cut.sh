#!/bin/sh
# wifi_cut.sh: turn this Mac's Wi-Fi off for SECONDS seconds, then on again, from a detached process.
#
# Usage: tools/wifi_cut.sh [--dry-run] [--device DEV] SECONDS      (SECONDS: 1 to 600)
#
# For the link tests that cut the connection from the Mac side (PLAN 4.6, rows H2-A2). The cut starts in a child that is
# detached from the caller (nohup, own stdin/stdout), and the child turns Wi-Fi on again on every way out, a TERM or INT
# included, so the radio comes back even when the caller dies at once. The script returns at once; the cut runs on.
# While Wi-Fi is off the Mac has no network: anything that needs it (this session's own API calls too) waits.
# --dry-run prints what would run and changes nothing. --device names the Wi-Fi device (default: found with networksetup).
# The Wi-Fi state is read first: if it is already off nothing is cut and nothing is turned on. One cut at a time: a lock
# folder under $TMPDIR (a second cut, a dry run too, is refused while the first runs). A restore that fails after 5 tries
# is written to a log file under $TMPDIR; its path is printed. The child gets its own process group when perl exists, so a
# kill -9 of the caller's group does not reach it. networksetup is found through PATH.
# Exit codes: 0 started (or dry run, or Wi-Fi already off), 2 bad usage, no Wi-Fi device, unreadable state, or a cut running.
set -eu

tmp=${TMPDIR:-/tmp}; tmp=${tmp%/}
lock=$tmp/wifi_cut.lock
log=$tmp/wifi_cut.log

usage() { echo "usage: $0 [--dry-run] [--device DEV] SECONDS   (1 to 600)" >&2; exit 2; }

if [ "${1:-}" = "--child" ]; then   # the detached half: $2 device, $3 seconds, $4 log file
  [ $# -eq 4 ] || exit 2
  dev=$2; secs=$3; log=$4
  case "$dev" in ''|*[!A-Za-z0-9]*) exit 2 ;; esac
  case "$secs" in ''|*[!0-9]*) exit 2 ;; esac
  if [ "$secs" -lt 1 ] || [ "$secs" -gt 600 ]; then exit 2; fi
  case "$log" in /*) ;; *) exit 2 ;; esac
  # shellcheck disable=SC2329  # run by the EXIT trap below
  turn_on() {
    n=0
    while [ "$n" -lt 5 ]; do
      networksetup -setairportpower "$dev" on && return 0
      n=$((n + 1)); sleep 2
    done
    echo "$(date '+%Y-%m-%d %H:%M:%S') wifi_cut: could NOT turn Wi-Fi $dev back on after 5 tries: run: networksetup -setairportpower $dev on" >>"$log"
    return 1
  }
  # shellcheck disable=SC2329  # run by the EXIT trap below
  done_all() { rc=0; turn_on || rc=1; rm -rf "${lock:?}"; return "$rc"; }
  trap 'exit 1' HUP INT TERM
  trap done_all EXIT
  if ! networksetup -setairportpower "$dev" off; then   # logged first: the restore tries below are for a radio that may never have gone off
    echo "$(date '+%Y-%m-%d %H:%M:%S') wifi_cut: turning Wi-Fi $dev OFF failed; it may still be on (the restore below runs anyway)" >>"$log"
    exit 1
  fi
  sleep "$secs"
  exit 0
fi

dry=0; dev=""
while [ $# -gt 0 ]; do
  case "$1" in
    --dry-run) dry=1; shift ;;
    --device) [ $# -ge 2 ] || usage; dev=$2; shift 2 ;;
    -*) usage ;;
    *) break ;;
  esac
done
[ $# -eq 1 ] || usage
secs=$1
case "$secs" in ''|*[!0-9]*) usage ;; esac
if [ "$secs" -lt 1 ] || [ "$secs" -gt 600 ]; then usage; fi

if [ -z "$dev" ]; then
  dev=$(networksetup -listallhardwareports 2>/dev/null | awk '/^Hardware Port: (Wi-Fi|AirPort)/ {f=1; next} f && /^Device:/ {print $2; exit}') || dev=""
  if [ -z "$dev" ]; then echo "wifi_cut: no Wi-Fi device found (use --device)" >&2; exit 2; fi
fi
case "$dev" in *[!A-Za-z0-9]*) echo "wifi_cut: odd device name" >&2; exit 2 ;; esac

# One cut at a time. The lock is one bare mkdir (atomic), taken before anything else is read, so two starts at the same
# moment cannot both pass. A lock that exists is refused unless its pid is dead (stale). A stale lock is reaped only
# under a second mkdir ("$lock.reap"), and the pid is read again inside it: if it is still the same dead pid the lock is
# removed and the mkdir tried once more, else another start got there first and this one is refused. A lock with no pid
# is a start in progress, or one killed half-way: refused, with the folder to remove by hand named.
owned=0
reaping=0
# shellcheck disable=SC2329  # run by the EXIT trap below
release() {
  if [ "$owned" -eq 1 ]; then rm -rf "${lock:?}"; fi
  if [ "$reaping" -eq 1 ]; then rmdir "${lock:?}.reap" 2>/dev/null || :; fi
}
trap release EXIT
trap 'exit 1' HUP INT TERM
if ! mkdir "$lock" 2>/dev/null; then
  pid=$(cat "$lock/pid" 2>/dev/null) || pid=""
  case "$pid" in
    *[!0-9]*) pid="" ;;
  esac
  if [ -z "$pid" ]; then
    echo "wifi_cut: a lock without a pid exists (lock $lock); refusing. If no cut is running, remove it by hand: rm -rf $lock" >&2
    exit 2
  fi
  if kill -0 "$pid" 2>/dev/null; then
    echo "wifi_cut: another cut is running (lock $lock, pid $pid); refusing" >&2
    exit 2
  fi
  if ! mkdir "$lock.reap" 2>/dev/null; then
    echo "wifi_cut: another start is clearing the stale lock $lock; refusing (if none is, remove it by hand: rmdir $lock.reap)" >&2
    exit 2
  fi
  reaping=1
  again=$(cat "$lock/pid" 2>/dev/null) || again=""
  if [ "$again" != "$pid" ]; then
    echo "wifi_cut: another cut is running (lock $lock changed while clearing it); refusing" >&2
    exit 2
  fi
  rm -rf "${lock:?}"
  if ! mkdir "$lock" 2>/dev/null; then
    echo "wifi_cut: another cut is running (lock $lock taken at the same moment); refusing" >&2
    exit 2
  fi
  owned=1
  rmdir "$lock.reap" 2>/dev/null || :
  reaping=0
fi
owned=1
echo "$$" >"$lock/pid"

# Read the state first: only a Wi-Fi that is on is cut and turned on again.
state=$(networksetup -getairportpower "$dev" 2>/dev/null) || state=""
case "$state" in
  *": On") was=on ;;
  *": Off") was=off ;;
  *) echo "wifi_cut: cannot read the Wi-Fi state of $dev; refusing" >&2; exit 2 ;;
esac

if [ "$dry" -eq 1 ]; then
  echo "wifi_cut (dry run): Wi-Fi device $dev was $was"
  if [ "$was" = off ]; then
    echo "wifi_cut (dry run): it is already off, so nothing would be cut and it would not be turned on; nothing was changed"
    exit 0
  fi
  echo "wifi_cut (dry run): would turn Wi-Fi device $dev off now, wait $secs s, and turn it on again"
  echo "wifi_cut (dry run): the cut would run in a detached child ($0 --child $dev $secs $log); a failed restore is logged to $log; nothing was changed"
  exit 0
fi

if [ "$was" = off ]; then
  echo "wifi_cut: Wi-Fi $dev was already off; nothing cut, nothing turned on"
  exit 0
fi

self=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
# shellcheck disable=SC2094  # the log is only appended to; the child takes its name as an argument
if command -v perl >/dev/null 2>&1; then   # own process group: a kill -9 of the caller's group does not reach the child
  nohup perl -e 'setpgrp; exec @ARGV' sh "$self" --child "$dev" "$secs" "$log" >/dev/null 2>>"$log" </dev/null &
else
  nohup sh "$self" --child "$dev" "$secs" "$log" >/dev/null 2>>"$log" </dev/null &
fi
echo "$!" >"$lock/pid"
owned=0   # the child owns the lock now and removes it when it ends
echo "wifi_cut: Wi-Fi $dev goes off for $secs s and comes back on its own (child pid $!); a failed restore is logged to $log"
