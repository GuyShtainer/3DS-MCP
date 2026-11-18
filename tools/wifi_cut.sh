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
# Exit codes: 0 started (or dry run), 2 bad usage or no Wi-Fi device.
set -eu

usage() { echo "usage: $0 [--dry-run] [--device DEV] SECONDS   (1 to 600)" >&2; exit 2; }

if [ "${1:-}" = "--child" ]; then   # the detached half: $2 device, $3 seconds
  dev=$2; secs=$3
  # shellcheck disable=SC2329  # run by the EXIT trap below
  turn_on() {
    n=0
    while [ "$n" -lt 5 ]; do
      networksetup -setairportpower "$dev" on && return 0
      n=$((n + 1)); sleep 2
    done
    return 1
  }
  trap 'exit 1' HUP INT TERM
  trap turn_on EXIT
  networksetup -setairportpower "$dev" off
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

if [ "$dry" -eq 1 ]; then
  echo "wifi_cut (dry run): would turn Wi-Fi device $dev off now, wait $secs s, and turn it on again"
  echo "wifi_cut (dry run): the cut would run in a detached child ($0 --child $dev $secs); nothing was changed"
  exit 0
fi

self=$(cd "$(dirname "$0")" && pwd)/$(basename "$0")
nohup sh "$self" --child "$dev" "$secs" >/dev/null 2>&1 </dev/null &
echo "wifi_cut: Wi-Fi $dev goes off for $secs s and comes back on its own (child pid $!)"
