"""Manifests (PLAN 3.9 W1): what an app is, what the server may do with it, and where its globals live.

A manifest is a safety input, so everything here is strict: unknown keys are refused, a bad manifest is
skipped with a reason, a first load or any widening change waits for a guard ``confirm``, and addresses come
from the running build (``boot.txt``) matched to the ELF by build id, never from the manifest alone.
"""

from __future__ import annotations

from threeds_mcp.manifests.accept import AcceptanceStore, AcceptOutcome
from threeds_mcp.manifests.boot import BootBlock, BootError, parse_boot_text
from threeds_mcp.manifests.elf import ElfError, ElfSymbol, ElfSymbols, parse_elf
from threeds_mcp.manifests.registry import ManifestRegistry, default_recipes_dir
from threeds_mcp.manifests.resolve import Resolution, resolve
from threeds_mcp.manifests.schema import (
    WIDENING_FIELDS,
    ManifestError,
    ManifestModel,
    SymbolSpec,
    parse_manifest,
    to_facade,
)
from threeds_mcp.manifests.tools import build_manifest_tools

__all__ = [
    "WIDENING_FIELDS",
    "AcceptOutcome",
    "AcceptanceStore",
    "BootBlock",
    "BootError",
    "ElfError",
    "ElfSymbol",
    "ElfSymbols",
    "ManifestError",
    "ManifestModel",
    "ManifestRegistry",
    "Resolution",
    "SymbolSpec",
    "build_manifest_tools",
    "default_recipes_dir",
    "parse_boot_text",
    "parse_elf",
    "parse_manifest",
    "resolve",
    "to_facade",
]
