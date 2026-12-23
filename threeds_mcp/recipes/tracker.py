"""The runner's app-state tracker (PLAN 4.6.4 with the v4 and v6 edits; PLAN 5.5).

The tracker answers one question: may a held log be read now? It starts ``unknown`` (the runner never reads the console
itself) and moves only on a step's own result. It is host code over step results: it sends nothing. The kind, held and
proves facts come from ``steps.STEP_TYPES`` (one table), never a copy.
"""

from __future__ import annotations

from typing import Literal

from threeds_mcp.recipes.steps import FSMATRIX_NAME, INPUT_STEPS, STEP_TYPES

AppState = Literal["unknown", "running", "not_running"]

# Steps after which the app may have started or ended whatever their result (PLAN 4.6.4 v4, v6): a person, a reset, a script,
# a patched title or an error-screen reboot may start or end the app.
UNSETTLING_STEPS = frozenset({"ask_human", "reset", "threedsx", "script", "override", "plugin", "mod", "mem_write", "mem_freeze"})
# Of those, the steps that start the manifest's app themselves (reset launches it; a plugin or a mod run launches it): after one
# that sent state, a finally ``close`` has an app to close. A threedsx runs inside the loader's host title, so it is not here.
STARTS_APP = frozenset({"reset", "plugin", "mod"})


class AppTracker:
    """Whether the app may be running."""

    def __init__(self) -> None:
        self.state: AppState = "unknown"
        self.launch_or_input = False  # a launch or an input step sent state earlier in this run (the finally close rule)
        self.host_run = False  # a threedsx sent a file: the .3dsx runs in the loader's host title, which no close or processes step can prove ended

    def describe(self) -> str:
        return self.state

    def after(
        self,
        do: str,
        cls: str,
        sent_state: bool,
        *,
        process_listed: bool | None = None,
        killed: bool = False,
        errf_leg: bool = False,
    ) -> None:
        """Apply one finished step. ``cls`` is the step's class name; ``sent_state`` is B1's predicate for it.

        ``process_listed`` is, for ``processes``, whether the manifest's process name was in the OK list. ``killed`` is,
        for ``catch_end``, whether it ended the app. ``errf_leg`` is, for ``crash_check``, whether the errf leg ran."""
        if cls == "UNKNOWN":
            self.state = "unknown"  # the run stops anyway
            return
        if do in UNSETTLING_STEPS or (do == "crash_check" and errf_leg):
            self.state = "unknown"
            if do in STARTS_APP and sent_state:
                self.launch_or_input = True
            if do == "threedsx" and sent_state:
                self.host_run = True
            return
        if do == "home_back":  # OK proved the same run is in front again; anything else that was sent may have left it anywhere
            if sent_state:
                self.launch_or_input = True
                self.state = "running" if cls == "OK" else "unknown"
            return
        if do in INPUT_STEPS:
            if sent_state:
                self.launch_or_input = True
                if self.state == "not_running":
                    self.state = "unknown"  # at HOME an input can start the selected title (review 2 M3)
            return
        if do in ("launch", "catch") and sent_state:  # an OK or FAILED launch sent a vRun (review 2 B1)
            self.launch_or_input = True
            self.state = "running"
            return
        if cls != "OK":
            return
        if self.host_run and (do in ("catch_end", "processes") or (do in STEP_TYPES and STEP_TYPES[do].proves_closed)):
            return  # the state stays unknown: nothing here proves a host-run .3dsx ended
        if do == "catch_end":
            if killed:
                self.state = "not_running"
        elif do == "processes":
            if process_listed is True:
                self.state = "running"
            elif process_listed is False:
                self.state = "not_running"
        elif do in STEP_TYPES and STEP_TYPES[do].proves_closed:  # close, install
            self.state = "not_running"

    # ---- the rules the runner asks ----------------------------------------------------------
    def held_refusal(self, path: str | None, *, flag_on: bool) -> str:
        """Empty when a held read of ``path`` may go ahead, else why not (the ``LOG_HELD`` text).

        ``fsmatrix.csv`` ignores the flag (review 2 m8)."""
        always = bool(path) and str(path).rsplit("/", 1)[-1] == FSMATRIX_NAME
        if self.state == "not_running":
            return ""
        if flag_on and not always:
            return ""
        return f"the app may be running (tracker: {self.state})" + ("; this file is never read while it may run" if always else "")

    def close_skip_reason(self) -> str:
        """Empty when a finally ``close`` runs, else why it is skipped (PLAN 4.7)."""
        if self.state == "running" or (self.state == "unknown" and self.launch_or_input):
            return ""
        return "the app is not known to be running"
