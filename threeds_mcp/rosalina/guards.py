"""The guard rails of a hands-free module update (AUTO-UPDATE-PLAN 6.3 steps 1 and 2, AU4b).

Pure functions: no I/O, no clock (``now`` is passed), nothing sent. Each returns None or the first ``Refusal`` that applies, in the
order of the tables below, and every text ends "Nothing was sent." with what the person can do. They stop accidents, not an agent
that sets out to pass them: the real lock is the auto-update switch on the console, off by default and turned on only by a real press.

``check_build`` reads the manifest and the build number, ``check_ledger`` the ledger, ``check_status`` one STATUS. A caller runs them in
that order. The lid is not a guard: STATUS carries neither the lid nor a pending sleep, so plan 4.7's "lid closed or sleep
pending" line is open here (AU4c2 asks the person and sends keep-awake instead).
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from threeds_mcp.link.frames import Status, TrialState
from threeds_mcp.rosalina.ledger import DAY_S, Ledger

SENT = "Nothing was sent."
MIN_UPTIME_S = 130  # the module's own trial check ends by 120 s; a margin
DAILY_CAP = 6
ROLLBACK_LIMIT = 2
SWITCH = "MCP_AUTO_UPDATE"
REBUILD = "./rosalina-mcp/build.sh --debug=launch-auto --pack --link-tests"
_KEY = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class Refusal:
    """A guard that failed: a short code and the sentence a person reads (it ends "Nothing was sent.")."""

    code: str
    text: str


def _no(code: str, text: str) -> Refusal:
    return Refusal(code, f"{text} {SENT}")


def frozen_key_ok(key: object) -> bool:
    """True for 64 hex digits whose first 16 (the 8 bytes sent) are not all zero."""
    return isinstance(key, str) and _KEY.fullmatch(key) is not None and key[:16] != "0" * 16


def frozen_complete(manifest: dict[str, object] | None) -> bool:
    """True when the manifest says no frozen file is missing (``frozen_missing`` is an empty list); the test of ``check_build``."""
    return (manifest or {}).get("frozen_missing") == []


def key_bytes(manifest: dict[str, object]) -> bytes:
    """The 8 key bytes sent to the module: the first 8 bytes of the frozen key, in that order. The key must have passed ``check_build``."""
    return bytes.fromhex(str(manifest["frozen_key"]))[:8]


def check_build(manifest: dict[str, object] | None, build_number: int) -> Refusal | None:
    """The build gates of AU1: an auto build with its tests run, from committed source, with a usable frozen key and a number."""
    m = manifest or {}
    switches = m.get("debug_switches")
    if not isinstance(switches, list) or SWITCH not in switches or "pack" not in m:
        return _no("not_auto_build", f"this build is not an auto-update build ({SWITCH} and a packed module are needed); name the right "
                                     "build with --set.")
    if m.get("host_tests") != "ran":
        return _no("host_tests", f"this build's host tests did not run; build it again with `{REBUILD}`.")
    if m.get("link_tests") != "ran":
        return _no("link_tests", f"this build's link tests did not run; build it again with `{REBUILD}`.")
    if not m.get("source_commit") or m.get("tree_clean") != "yes":
        return _no("not_committed_source", "this build is not from committed source with a clean tree; commit, merge to main, "
                                           "and build again.")
    if not frozen_complete(m) or not frozen_key_ok(m.get("frozen_key")):
        return _no("frozen_missing", "this build has no usable frozen key (a frozen file is missing, or the key is not set), so it "
                                     "cannot fall back by itself; build again.")
    if not isinstance(build_number, int) or isinstance(build_number, bool) or build_number <= 0:
        return _no("no_number", "this build carries no build number; build it again.")
    return None


def check_ledger(ledger: Ledger, manifest: dict[str, object], now: float, sitting: bool) -> Refusal | None:
    """The ledger's rules; ``sitting`` skips the two counts (a hardware sitting rolls back on purpose)."""
    if ledger.open is not None:
        return _no("ledger_open", "an earlier update was never settled; run `3ds-mcp rosalina update --settle` (it only reads).")
    if ledger.stop is not None:
        return _no("stopped", f"updates are stopped ({ledger.stop.reason}); look at the console, then run "
                              "`3ds-mcp rosalina update --clear-stop`.")
    key = str(manifest.get("frozen_key", "")).lower()
    if not any(row.frozen_key == key for row in ledger.builds):
        return _no("unknown_key", "this build's start-up code is new, and the fallback cannot protect it: stage it without --apply, "
                                  "press A on the MCP page yourself, then run `3ds-mcp rosalina update --record-running --set NAME`.")
    if not sitting:
        if sum(1 for r in ledger.rollbacks if now - r.at < DAY_S) >= ROLLBACK_LIMIT:
            return _no("two_rollbacks", "two updates rolled back in the last 24 hours; wait, or find the cause first.")
        if sum(1 for a in ledger.applies if now - a.at < DAY_S) >= DAILY_CAP:
            return _no("daily_cap", f"{DAILY_CAP} updates were applied in the last 24 hours; wait.")
    return None


def check_status(status: Status, has_trial_cap: bool, ledger: Ledger, build_number: int, new_sha256: str) -> Refusal | None:
    """One STATUS read against the rules of plan 6.3 step 2. ``running_title`` None goes on (an auto build never carries it); the
    module itself checks for an app at the apply and again at the reboot."""
    if not has_trial_cap or status.trial_state is None or status.running_sha4 is None or status.trial_flags is None:
        return _no("no_trial_support", "the module on the console is too old, or could not read itself; restart it, or install by hand.")
    if not status.trial_flags & 1:
        return _no("auto_off", "auto-update is off on the console; on its MCP page press L, then A.")
    if status.permissions is None or not status.permissions & 1:
        return _no("writes_off", "writing is off on the console; turn on writing on its MCP page.")
    if status.trial_state != TrialState.NONE:
        return _no("trial_open", "a module update is still being tried on the console; open its MCP page: A keeps this module, X goes back.")
    if ledger.running is None or not ledger.running.sha256.startswith(status.running_sha4.hex()):
        return _no("other_module", "the console runs a build this Mac has no record of; run `3ds-mcp rosalina update --record-running "
                                   "--set NAME`.")
    if build_number <= status.build:
        return _no("not_newer", f"this build ({build_number}) is not newer than the one on the console ({status.build}); build again.")
    if new_sha256.startswith(status.running_sha4.hex()):  # STATUS names a module by these digits: it could not tell the two apart
        return _no("same_digits", "this build's digest begins with the same 8 digits as the module on the console, so the two could "
                                  "not be told apart; build again.")
    if status.running_title:  # read and not zero; the id is never shown
        return _no("app_running", "an app is running on the console; close it.")
    if status.job:
        return _no("job_running", "the console is busy with a job; wait for it.")
    if status.uptime_s < MIN_UPTIME_S:
        return _no("too_early", f"the console started only {status.uptime_s} seconds ago; wait {MIN_UPTIME_S - status.uptime_s} seconds.")
    if status.trial_flags & 4:
        return _no("too_early", "the console's start-up marker is still set; wait about a minute and try again.")
    return None
