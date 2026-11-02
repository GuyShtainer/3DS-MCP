"""Support for the probe tests: a calibration stand-in with the ``probe_*`` parameters (the real ``Calibration`` has them
too, with the same defaults) and a manifest with ``probe`` / symbols."""

from __future__ import annotations

from dataclasses import dataclass

from threeds_mcp.server.facade import Manifest

DEFAULT_PARAMS = {
    "probe_answer_ms": 3000.0, "probe_frame_answer_ms": 5000.0, "probe_check_ms": 250.0, "probe_put_s": 5.0,
    "probe_chunk_ms": 1000.0, "probe_op_ms": 1000.0, "probe_clock_margin_ms": 500.0, "probe_clock_ppm": 200.0,
    "probe_frame_max_s": 60.0, "probe_hush_max_s": 600.0, "vfile_throughput_bps": 8192.0, "halt_budget_s": 2.0,
    "rsp_rtt_p99_s": 5.0, "rsp_timeout_s": 5.0,
}  # fmt: skip


class PCal:
    """A calibration stand-in: ``param`` / ``flag`` over dicts (the real loader has no ``probe_*`` parameters yet)."""

    inert = False
    reason = ""
    digest = "test"

    def __init__(self, params: dict[str, float] | None = None, flags: tuple[str, ...] = ()) -> None:
        self.params = {**DEFAULT_PARAMS, **(params or {})}
        self.flags = set(flags)

    def param(self, name: str) -> float:
        return self.params[name]

    def flag(self, name: str) -> bool:
        return name in self.flags

    def flag_list(self, name: str) -> tuple[str, ...]:
        return ()

    def accepted_luma(self) -> tuple[str, ...]:
        return ("v13.4",)


@dataclass(frozen=True)
class Sym:
    """A declared symbol (what the main loop adds to the facade ``Manifest``)."""

    name: str
    size: int
    type: str = ""


@dataclass(frozen=True)
class ProbeManifest(Manifest):
    """The facade ``Manifest`` plus the fields Phase 3 needs from it."""

    probe: bool = True
    probe_boot: str = ""
    symbols: tuple[Sym, ...] = ()
