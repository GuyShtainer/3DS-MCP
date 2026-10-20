"""The file tools: ``n3ds_exists``, ``n3ds_get``, ``n3ds_put``, ``n3ds_rm`` and ``n3ds_ls`` (PLAN 3.6).

All are console tools (all gate steps, and step 7: vFile needs the debugger on). ``get`` and ``put``
have the 30 s budget of PLAN 3.8 (a put's stat, back-up read, write, read-back and any restore share it); ``get`` keeps the file in the run folder when one is open.
Policy refusals are raised by ``SdFiles`` as ``Refused`` and a write of unknown outcome as ``Unknown``;
the gate turns those into REFUSED and UNKNOWN (and latches).
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Sequence
from functools import partial
from pathlib import Path

import anyio.to_thread

from threeds_mcp.files.local import default_put_sources, read_local
from threeds_mcp.files.paths import basename
from threeds_mcp.files.service import FilesFailed, SdFiles, sha1
from threeds_mcp.server.deadlines import ToolBudget, transfer_budget
from threeds_mcp.server.facade import Console
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

SHORT_BUDGET = ToolBudget.of(10.0)  # exists, rm, ls: a few round trips
PREVIEW_CHARS = 2000


def _preview(data: bytes) -> dict[str, str]:
    try:
        return {"preview": data[: PREVIEW_CHARS * 4].decode("utf-8")[:PREVIEW_CHARS]}
    except UnicodeDecodeError:
        return {"preview_hex": data[:64].hex()}


def _check_local(local: str, cap: int, *, run_folder: Path | None = None, sources: Iterable[str] = ()) -> bytes:
    """The bytes of the host file a put reads (allowlist, denylist and inode-checked read: see the local module)."""
    return read_local(local, cap, run_folder=run_folder, sources=sources)


def build_file_tools(
    console: Console, files: SdFiles, *, put_sources: Callable[[], Sequence[str]] = default_put_sources
) -> list[ToolSpec]:
    """Return the file tool specs, bound to ``console`` and the real ``files`` service.

    ``put_sources`` returns the host directories (besides the run folder) a put may read from; by default the
    ``put_sources`` list of ``console.toml``, read afresh on every call.
    """

    def run_folder() -> Path | None:
        info = console.run.current()
        return Path(info.folder) if info and Path(info.folder).is_dir() else None

    async def n3ds_exists(session: GateSession, path: str) -> ToolResult:
        """Say whether an SD path exists (a stat; never opens a file). Paths: sdmc:/... as policy allows."""
        found = await files.exists(path)
        return ok(f"{path} {'exists' if found else 'does not exist'}", exists=found)

    async def n3ds_get(session: GateSession, path: str) -> ToolResult:
        """Read a file from the SD card (manifest logs/saves/writable, sdmc:/3ds-mcp/, own shots, read_paths).
        Capped at 30 s x the calibrated vFile throughput; the file is kept in the run folder when a run is open."""
        try:
            data = await files.get(path)
        except FileNotFoundError:
            return failed(Reason.BAD_ARGUMENT, f"{path} does not exist", cap_bytes=files.cap_bytes)
        except FilesFailed as exc:
            return failed(exc.reason, exc.text, cap_bytes=files.cap_bytes)
        digest = sha1(data)
        saved = ""
        folder = run_folder()
        if folder is not None:
            target = folder / "files"
            await anyio.to_thread.run_sync(lambda: target.mkdir(exist_ok=True))
            saved = str(target / f"{digest[:12]}-{basename(path)}")
            await anyio.to_thread.run_sync(Path(saved).write_bytes, data)
        console.run.record({"event": "get", "path": path, "size": len(data), "sha1": digest, "saved": saved})
        return ok(
            f"read {len(data)} bytes from {path}", size=len(data), sha1=digest, saved_to=saved or None,
            cap_bytes=files.cap_bytes, **_preview(data),
        )  # fmt: skip

    async def n3ds_put(session: GateSession, local: str, path: str) -> ToolResult:
        """Copy a host file to the SD card (below a manifest writable directory or sdmc:/3ds-mcp/ only; never
        sdmc:/luma/, sdmc:/Nintendo 3DS/, card-root files or boot.firm/boot.3dsx). The host file must be in the
        current run folder or a directory listed in put_sources in console.toml. Backs up an existing file into the
        run folder, reads back and compares SHA-1, restores on a mismatch. A save file is refused while its app runs.
        Budget: ONE 30 s / byte meter for the whole put (stat, back-up read, write, read-back, restore), lease 32 s;
        bytes are reserved so a restore fits: back-up + 2 x new + 2 x old <= cap (default 240 KB, so a new file may
        be 120 KB). Past 30 s it stops: worst case 31.2 s (1 s close grace + 0.2 s reconnect pause). A restore that
        cannot finish inside the budget is UNKNOWN and latches; the back-up path is in every Unknown text."""
        data = await anyio.to_thread.run_sync(
            partial(_check_local, local, files.cap_bytes, run_folder=run_folder(), sources=put_sources())
        )
        try:
            info = await files.put(path, data)
        except FilesFailed as exc:
            return failed(exc.reason, exc.text, cap_bytes=files.cap_bytes)
        detail = files.last_put
        return ok(
            f"wrote {info.size} bytes to {info.path}, read back SHA-1 {info.sha1}", path=info.path, size=info.size,
            sha1=info.sha1, created=detail.created, backup=detail.backup or None, backup_sha1=detail.backup_sha1 or None,
            moved_bytes=detail.moved_bytes, cap_bytes=files.cap_bytes,
        )  # fmt: skip

    async def n3ds_rm(session: GateSession, path: str) -> ToolResult:
        """Delete a file this server created in this run (nothing else, ever)."""
        try:
            gone = await files.rm(path)
        except FilesFailed as exc:
            return failed(exc.reason, exc.text)
        return ok(f"deleted {path}" if gone else f"{path} was already gone", deleted=gone)

    async def n3ds_ls(session: GateSession, path: str) -> ToolResult:
        """List an SD directory over ftpd. Works only while ftpd is the running app."""
        try:
            names = await files.ls(path)
        except FilesFailed as exc:
            return failed(exc.reason, exc.text)
        truncated = bool(getattr(names, "truncated", False))
        seen = int(getattr(names, "seen", len(names)))
        note = f" (truncated: at least {seen} entries exist, showing {len(names)})" if truncated else ""
        return ok(f"{len(names)} entries in {path}{note}", entries=list(names), truncated=truncated, seen=seen)

    return [
        ToolSpec("n3ds_exists", n3ds_exists, Kind.CONSOLE, n3ds_exists.__doc__ or "", SHORT_BUDGET, needs_gdb=True),
        ToolSpec("n3ds_get", n3ds_get, Kind.CONSOLE, n3ds_get.__doc__ or "", transfer_budget(), needs_gdb=True),
        ToolSpec("n3ds_put", n3ds_put, Kind.CONSOLE, n3ds_put.__doc__ or "", transfer_budget(), needs_gdb=True),
        ToolSpec("n3ds_rm", n3ds_rm, Kind.CONSOLE, n3ds_rm.__doc__ or "", SHORT_BUDGET, needs_gdb=True),
        ToolSpec("n3ds_ls", n3ds_ls, Kind.CONSOLE, n3ds_ls.__doc__ or "", SHORT_BUDGET, needs_gdb=True),
    ]
