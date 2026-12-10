"""The three kit tools (KIT-PLAN 2.K10 "Mac side", section 5.4, group ``all``): ``n3ds_kit_status``, ``n3ds_kit_save``, ``n3ds_kit_locale``.

Each is a CONSOLE tool: the gate runs checks 1 to 7, the body hands one call to ``KitClient`` and the client's ``Refused``, ``Failed``
and ``Unknown`` (which latches) end the call. With no client (the kit app is not installed with a reviewed hash, K10-3b's guard) every
tool is REFUSED ``kit_absent`` and sends nothing.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from threeds_mcp.kit.client import SAVE_OPS, KitClient, KitReply
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import Reason, Refused, ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec

if TYPE_CHECKING:
    from collections.abc import Callable

KIT_CALL_BUDGET_S = 150.0  # the launch, the 60 s wait for the kit app to leave, the result and one renumbered resend
SAVE_CALL_BUDGET_S = 300.0  # a save or extdata copy is slower, and an in or wipe takes a fresh copy first

COMMON = frozenset({Reason.KIT_ABSENT, Reason.KIT_REFUSED, Reason.KIT_NO_RESULT, Reason.JOURNAL_UNSURE, Reason.CATCH_LIVE, Reason.BAD_ARGUMENT})
SAVE_ONLY = frozenset({Reason.RESTORE_REFUSED, Reason.ARCHIVE_UNSURE, Reason.RESTORE_PARTIAL})


def _result(reply: KitReply, what: str) -> ToolResult:
    return ok(f"{what} (request {reply.n})", **reply.fields, **({"journal": reply.journal} if reply.journal else {}))


def build_kit_tools(kit: KitClient | None) -> list[ToolSpec]:
    """The kit tools. ``kit`` is None while no reviewed kit app is installed: every tool is then REFUSED ``kit_absent``."""

    def need() -> KitClient:
        if kit is None:
            raise Refused(Reason.KIT_ABSENT, "the kit app is not installed with a reviewed hash")
        return kit

    async def n3ds_kit_status(session: GateSession, undo_all: bool = False) -> ToolResult:
        """Ask the kit app what it allows and what is open: its allow-lists, the plugin loader and game patching state, the journal's last
        lines, every open unsure seq and every not-undone change it would undo (status undoes nothing). With undo_all=true it sends
        the op undo with seq=all instead (the end of a run that used locale or mod_write; n3ds_run_end sends no kit packet) and
        answers the seqs undone. REFUSED catch_live while a catch is live. UNKNOWN kit_no_result when the kit app left no answer
        of ours: look at the journal before anything else. UNKNOWN archive_unsure comes when the answer reports archive_unsure=<seq>:
        a cut-off save or extdata op was found unsettled and closed by the kit's first look; it latches until you clear it."""
        reply = await need().status(session, undo_all=undo_all)
        return _result(reply, "undone: see the seqs" if undo_all else "kit status")

    async def n3ds_kit_save(session: GateSession, title: str, op: str, copy: int = 0) -> ToolResult:
        """Copy or restore one title's save with the kit app. op: out (copy the save out), in (put copy back: copy=<seq>, 0 is the newest
        this server recorded), wipe, ext_out, ext_in (the same for the extdata). The title is a 16-hex id the kit app lists or owns.
        An in or ext_in is REFUSED bad_argument unless a copy of the same title and kind, made through this tool, is on record. OK
        answers carry the copy's seq and manifest hash; archive=none or extdata=none says the title has none (that counts as a copy
        for a later write). UNKNOWN archive_unsure or restore_partial latches: put back the fresh copy named in the reply."""
        if op not in SAVE_OPS:
            raise Refused(Reason.BAD_ARGUMENT, f"op must be one of {', '.join(SAVE_OPS)}")
        reply = await need().save(session, title, op, copy)
        return _result(reply, f"save {op} done")

    async def n3ds_kit_locale(session: GateSession, title: str, region: str = "", language: str = "", clear: bool = False) -> ToolResult:
        """Set (region and language) or clear (clear=true) a title's Luma locale file through the kit app. The change is undone by
        n3ds_kit_status(undo_all=true) or by the next kit write or undo. REFUSED game_patching_off when Luma's game patching is off."""
        reply = await need().locale(session, title, region, language, clear)
        return _result(reply, "locale changed; undone by undo_all or the next kit write or undo")

    def spec(fn: Callable[..., object], seconds: float, extra: frozenset[Reason]) -> ToolSpec:
        return ToolSpec(fn.__name__, fn, Kind.CONSOLE, fn.__doc__ or "", ToolBudget.of(seconds), needs_gdb=True, requires_flag="link_launch_app", reasons=COMMON | extra)  # type: ignore[arg-type]

    return [
        spec(n3ds_kit_status, KIT_CALL_BUDGET_S, frozenset({Reason.ARCHIVE_UNSURE})),
        spec(n3ds_kit_save, SAVE_CALL_BUDGET_S, SAVE_ONLY),
        spec(n3ds_kit_locale, KIT_CALL_BUDGET_S, frozenset({Reason.GAME_PATCHING_OFF, Reason.ARCHIVE_UNSURE})),
    ]


__all__ = ["build_kit_tools"]
