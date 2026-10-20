"""``n3ds_cia_inspect`` (PLAN 5.1): LOCAL, no flag, deadline 5 s. Facts about a local CIA; never decrypts.

Scope change (Guy, 2026-10-20): FBI's end-of-install ack is the install proof, so there is no ``.code``
decompression, no match plan and no build-id window here; the exheader code-set info is still reported.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import anyio.to_thread

from threeds_mcp.install.cia import CiaError, CiaInfo, inspect_cia
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Reason, ToolResult, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

INSPECT_BUDGET = ToolBudget.of(5.0)


def _reason(name: str, fallback: Reason) -> Reason:
    """A ``Reason`` member added by wiring (CIA_INVALID, CIA_ENCRYPTED, TITLE_MISMATCH), else ``fallback``."""
    return Reason.__members__.get(name, fallback)


def cia_facts(info: CiaInfo) -> dict[str, object]:
    """The facts a reply carries (no raw code bytes)."""
    seg = lambda s: {"address": f"{s.address:#010x}", "pages": s.pages, "size": s.size}  # noqa: E731
    return {
        "title_id": f"{info.title_id:016X}", "save_size": info.save_size, "nocrypto": info.nocrypto,
        "text_segment": seg(info.text), "ro_segment": seg(info.ro), "data_segment": seg(info.data), "cia_size": info.size,
        "cia_sha1": info.sha1, "code_stored_size": len(info.code), "code_stored_sha1": info.code_sha1,
        "code_compressed": info.code_compressed,
    }  # fmt: skip


def build_install_tools(title_id_of: Callable[[str], int | None]) -> list[ToolSpec]:
    """Return the lane A tool specs. ``title_id_of(app)`` gives an accepted manifest's title ID (None: unknown app)."""

    async def n3ds_cia_inspect(path: str, app: str | None = None) -> ToolResult:
        """Read a local .cia (regular file, no symlink, at most 64 MiB) and report its title ID, save size, code
        set (text/RO/data address, pages, size) and SHA-1s. Encrypted CIAs are refused: 3DS-MCP never decrypts.
        With ``app``, the title ID must equal that app's accepted manifest."""
        try:
            info = await anyio.to_thread.run_sync(inspect_cia, Path(path))
        except CiaError as exc:
            return refused(_reason(exc.reason, Reason.BAD_ARGUMENT), exc.text)
        if app is not None:
            expected = title_id_of(app)
            if expected is None:
                return refused(Reason.BAD_ARGUMENT, f"no accepted manifest for {app!r}")
            if expected != info.title_id:
                return refused(_reason("TITLE_MISMATCH", Reason.BAD_ARGUMENT),
                               f"the CIA's title ID {info.title_id:016X} is not {app}'s {expected:016X}")  # fmt: skip
        return ok(f"CIA {info.title_id:016X}, {info.size} bytes, save size {info.save_size}", **cia_facts(info))

    return [
        ToolSpec(
            name="n3ds_cia_inspect", fn=n3ds_cia_inspect, kind=Kind.LOCAL, description=(n3ds_cia_inspect.__doc__ or ""),
            budget=INSPECT_BUDGET,
        )
    ]
