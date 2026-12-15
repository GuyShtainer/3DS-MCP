"""The shared shapes of ``3ds-mcp init`` (B1 plan section 4): options, derived values, notes and the refusal.

Frozen after lane I1's first commit: lanes I2 and I3 start from it, so a change here stops and reports.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

Kind = Literal["cia", "3dsx", "two-core", "plugin-target"]


class _Unknown:
    """The value of something init could not work out (an unresolved Makefile variable, an absent field)."""

    _instance: _Unknown | None = None

    def __new__(cls) -> _Unknown:
        if cls._instance is None:
            cls._instance = super().__new__(cls)
        return cls._instance

    def __repr__(self) -> str:
        return "UNKNOWN_VALUE"

    def __bool__(self) -> bool:
        return False


UNKNOWN_VALUE = _Unknown()


class InitRefused(Exception):
    """Init refuses: ``field`` names what was wrong, ``text`` says what to do. Exit code 2."""

    def __init__(self, field: str, text: str) -> None:
        super().__init__(f"{field}: {text}")
        self.field = field
        self.text = text


@dataclass(frozen=True)
class Note:
    """One WARN or INFO line for the developer."""

    level: Literal["warn", "info"]
    field: str
    text: str


@dataclass(frozen=True)
class SymbolLine:
    """One ``[[symbols]]`` entry: a placed ELF object by name, ELF address, size and type."""

    name: str
    address: int
    size: int
    type: str


@dataclass(frozen=True)
class InitOptions:
    """What the command line gave. Paths are as typed; derive resolves them."""

    project: Path
    name: str | None = None
    kind: Kind | None = None
    cia: Path | None = None
    threedsx: Path | None = None
    elf: Path | None = None
    rsf: Path | None = None
    makefile: Path | None = None
    target_cia: Path | None = None
    title_id: str | None = None
    process_name: str | None = None
    boot_log: str | None = None
    kill_safe: bool = False
    state_dir: Path | None = None
    dry_run: bool = False


@dataclass(frozen=True)
class Derived:
    """Everything render needs, with the values already chosen (built file first)."""

    name: str
    kind: Kind
    title: str
    title_id: str
    process_name: str
    save_size: int | None
    repo: Path | None
    probe: bool = False
    probe_boot: str = ""
    logs: tuple[str, ...] = ()
    install_proof: str | None = None
    build_id_symbol: str = ""
    frame_symbol: str = ""
    symbols: tuple[SymbolLine, ...] = ()
    kill_safe: bool = False
    binary: Path | None = None
    build_id: str = ""
    menu_name: str = ""
    has_build_record_target: bool = False
    notes: tuple[Note, ...] = ()
