"""The run-scoped fence of the homebrew host title (KIT-PLAN 2.K4b).

The title the loader runs a ``.3dsx`` in (manifest kind ``hbldr_host``) is an application, which the gdb client never starts with
``vRun`` and never kills with ``k``. This fence opens two narrow doors, each tied to the run that opened it:

* ``allow_start``: the kit app's ``hbldr_target`` returned OK in this run. ``take_start`` then allows ONE ``vRun`` of the host and
  spends the permit (a second ``vRun`` needs a new target set).
* ``own`` / ``may_kill``: the host this run started may be killed in this run only. A new run, or none, owns nothing.

``run_id_of`` returns the open run's id or None. A fence built without one is inert: every door stays shut.
"""

from __future__ import annotations

from collections.abc import Callable

from threeds_mcp.server.results import Reason, Refused


HOST_KIND = "hbldr_host"  # the same word as ``manifests.schema.HOST_KIND`` (a test holds them equal; gdb/ does not import manifests/)


def is_host(manifest: object) -> bool:
    """True for a manifest of kind ``hbldr_host``."""
    return getattr(manifest, "kind", "") == HOST_KIND


class HostFence:
    def __init__(self, run_id_of: Callable[[], str | None] | None = None) -> None:
        self._run_id_of = run_id_of or (lambda: None)
        self._permits: dict[str, str] = {}  # host name -> run id of the target set that allows one vRun
        self._owned: dict[str, str] = {}  # host name -> run id that started it

    def _run(self) -> str | None:
        return self._run_id_of()

    def require_run(self) -> None:
        if self._run() is None:
            raise Refused(Reason.BAD_ARGUMENT, "the homebrew host starts only inside an open run")

    def revoke_start(self, name: str) -> None:
        self._permits.pop(name, None)

    def allow_start(self, name: str) -> None:
        run = self._run()
        if run is None:
            raise Refused(Reason.BAD_ARGUMENT, "the homebrew host starts only inside an open run")
        self._permits[name] = run

    def take_start(self, name: str) -> None:
        """Spend the permit; REFUSED when this run has none (never set, spent, or set by another run)."""
        run = self._run()
        if run is None or self._permits.get(name) != run:
            raise Refused(Reason.BAD_ARGUMENT, f"{name} starts only after the kit app set the hb:ldr target in this run, once per target set")
        del self._permits[name]

    def own(self, name: str) -> None:
        run = self._run()
        if run is not None:
            self._owned[name] = run

    def may_kill(self, name: str) -> bool:
        run = self._run()
        return run is not None and self._owned.get(name) == run

    def release(self, name: str) -> None:
        self._owned.pop(name, None)
        self._permits.pop(name, None)


__all__ = ["HOST_KIND", "HostFence", "is_host"]
