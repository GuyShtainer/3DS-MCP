"""A module update started from the chat: the rules' line, and the background job ``n3ds_module_update`` starts.

It is the only file of the package that imports the adapter of the update run (``rosalina/chatupdate.py``); the server
imports no part of the run itself (a lint in tests/link/test_module_update_tool.py checks both)."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any, Literal

from threeds_mcp.rosalina import chatupdate
from threeds_mcp.unattended.policy import Policy, module_update_allowed

LOG = logging.getLogger(__name__)

KIND = "module update"
JOB_PREFIX = "update-"
Refused = chatupdate.Refused


def module_update_policy(policy: Policy | None, console_id: str, unattended: bool) -> Literal["off", "auto"]:
    """``"auto"`` only under a keeper with signed rules that have their own line for it (``module_update_allowed``)."""
    return "auto" if unattended and module_update_allowed(policy, console_id) else "off"


class UpdateJob:
    """One module update, held by the same ``TreeJobs`` as a folder copy: while it is active every other console call is
    refused as busy and the machine lock stays. ``cancel`` works until the apply is about to be sent, never after."""

    kind = KIND
    latching = False  # its latch is written before anything is sent: a server that exits has nothing to add
    in_flight = ""

    def __init__(self, prepared: chatupdate.Prepared, *, on_end: Callable[[], None] | None = None) -> None:
        self.job_id = f"{JOB_PREFIX}{time.strftime('%H%M%S')}-{secrets.token_hex(2)}"
        self.prepared, self.on_end = prepared, on_end
        self.state, self.code, self.message, self.phase = "pending", "", "", ""
        self._lock = threading.Lock()
        self._cancel = threading.Event()
        self._past_point = False

    @property
    def active(self) -> bool:
        return self.state in ("pending", "running")

    def cancel(self) -> bool:
        """True when the update will not be applied; False once the apply is on its way."""
        with self._lock:
            if self._past_point:
                return False
            self._cancel.set()
            return True

    def _pass_point(self) -> bool:
        with self._lock:
            if self._cancel.is_set():
                return False
            self._past_point = True
            return True

    def _say(self, text: str) -> None:
        self.message = text

    def run(self) -> None:
        self.state = "running"
        try:
            result = chatupdate.execute(self.prepared, pass_point=self._pass_point, cancelled=self._cancel.is_set,
                                        say=self._say)
            self.code, self.message, state = result.code, result.text, result.state
        except Exception as exc:  # noqa: BLE001 - the thread must end with a state; a latch already stands if anything was sent
            LOG.error("the module update job broke off: %s", type(exc).__name__)
            self.code, self.message, state = "interrupted", f"the job broke off ({type(exc).__name__})", "unknown"
        try:
            if self.on_end is not None:
                self.on_end()
        except Exception as exc:  # noqa: BLE001
            LOG.error("the module update's end hook failed: %s", type(exc).__name__)
        finally:
            self.state = state

    def snapshot(self) -> dict[str, Any]:
        entry = self.prepared.entry
        return {"job_id": self.job_id, "kind": self.kind, "state": self.state, "build": entry.build,
                "digits": entry.sha256[:8], "code": self.code, "message": self.message}


def prepare(console_id: str, number: int, digits: str, *, target: Any, link_factory: Any = None) -> chatupdate.Prepared:
    """Every check before a job: blocking, one STATUS. Raises ``Refused``."""
    return chatupdate.prepare(console_id, number, digits, target=target, link_factory=link_factory)
