"""The network fixture's contract: every lane codes against this (B5 R2)."""
from __future__ import annotations
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Mapping, Protocol

REASONS = ("net_no_run", "net_no_route", "net_port_busy", "net_not_running", "net_check_failed",
           "net_log_unreadable", "net_stop_unconfirmed", "net_not_own_build")
STOP_BOUND_S = 3.0
BY_HAND = "tool"  # the reason of the tool's own stop: the one stop a later check does not fail for

@dataclass(frozen=True)
class StartOutcome:
    ports: Mapping[str, int]        # service name -> port
    address_file: str               # absolute path inside the run folder
    script_sha1: str

@dataclass(frozen=True)
class StopOutcome:
    stopped: bool                   # False: a thread did not join or a listener still accepts
    detail: str                     # no address in it

class NetHost(Protocol):
    running: bool
    state: str                      # "idle" | "up" | "stopped" | "stop_unconfirmed"
    ended_by: str                   # why it stopped (lifetime, latch, failed phase change, run end); "" while up or after the tool's stop
    def start(self, run_folder: str, plan: Mapping[str, Any], *, bind_host: str, peer: str,
              lifetime_s: float) -> StartOutcome: ...          # blocking; raises NetRefused / OSError
    def phase(self, name: str) -> None: ...
    def counters(self) -> Mapping[str, Any]: ...                # exact, under the lock
    def stop(self, reason: str, timeout_s: float = STOP_BOUND_S) -> StopOutcome: ...   # blocking; never on the loop
    def stop_in_background(self, reason: str, on_unconfirmed: Callable[[str], None]) -> None: ...  # listener, lifetime

NetStop = Callable[[], Awaitable[StopOutcome]]   # what Runner.end(net_stop=...) awaits; latches via latch_from_task

class NetRefused(Exception):
    def __init__(self, reason: str, text: str = "") -> None:
        super().__init__(text)
        self.reason, self.text = reason, text
