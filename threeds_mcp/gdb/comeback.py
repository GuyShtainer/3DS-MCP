"""AT4: ``n3ds_home_and_back`` and ``n3ds_restart``: the two ways an app test sends an app away and gets it back.

``n3ds_home_and_back`` presses HOME, waits, presses HOME again and proves with the frame counter that the SAME process came
back (same pid, same ``start_ms``) and runs. ``n3ds_restart`` is the start half only: it never closes an app, it starts one that
the console does not list and proves the boot file changed.

The gate's rule after a play (``server/gate.py``): once input was sent, a RAISED ``Refused``, a deadline or an error is UNKNOWN
and latches, unless ``session.settle`` was called since. So after a play this module RETURNS ``failed(...)``, turns a ``Refused``
of a read into that ``failed(...)``, and settles only when the frames are seen advancing. Frames that stand still at the HOME
menu are no proof, so nothing settles there. A read that fails after a press leaves open whether the app is suspended, and the
next press could start a title. Then one picture of each screen is taken over the link (no key is pressed). With both pictures
the answer is FAILED and carries them: the caller sees where the console is before the next press (the user's rule of 2026-12-23).
Without both it is UNKNOWN and latches. A refused second HOME and a halt that ran out are not failed reads: they stay UNKNOWN.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import anyio

from threeds_mcp.gdb import front
from threeds_mcp.gdb.arming import LaunchArming
from threeds_mcp.gdb.client import GdbClient, GdbError, HaltExpired
from threeds_mcp.gdb.policy import normalise
from threeds_mcp.gdb.proof import G_FRAME_GAP_S
from threeds_mcp.gdb.tools import LinkHooks, _after_halt_expiry, _mapped, check_launchable
from threeds_mcp.input.tools import MAX_GAP_MS, home_script, play_budget
from threeds_mcp.install.link_launch import CLOSE_HOME_SETTLE_S
from threeds_mcp.screens.image import Pixels
from threeds_mcp.screens.macro import MacroResult
from threeds_mcp.screens.tools import ImageResult
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import ProcessInfo
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import CLOSE_FROM_HOME_TEXT, Reason, Refused, ToolResult, Unknown, failed, ok
from threeds_mcp.server.spec import Kind, ToolSpec

AWAY_MIN_S, AWAY_MAX_S = 1, 60
HOME_PLAY_BUDGET_S = play_budget([199, MAX_GAP_MS]).deadline_s  # the budget of ``n3ds_home``: one press and its gap
HOME_LOOK_READS = 4  # frame reads after the first HOME ...
HOME_LOOK_GAP_S = 0.35  # ... this far apart: the app counts as gone only when the word stood still across 3 gaps (over 1 s)
RESTART_POLL_S = 1.0
RESTART_POLL_MAX = 20  # polls of the boot file: at most 20 s
RESTART_EXTRA_S = 25.0  # on top of ``n3ds_launch``'s own budget
LAUNCH_BUDGET_RSP = 4  # ``n3ds_launch`` is ``op_budget(4)``: four RSP timeouts, and the link's steps when the link is wired
LINK_STEP_S = 40.0  # copied from ``gdb/tools.py`` (the arm, the title read); a test pins that the two agree
BUDGET_SLACK_S = 2.0
LOOK_SCREENS = ("top", "bottom")
LOOK_PICTURE_S = 6.0  # one picture over the link, its connect included (a whole shot takes 1 to 2 s)
MAY_BE_SUSPENDED = "the app may be suspended at the HOME menu"
LOOK_FIRST = (
    f"{MAY_BE_SUSPENDED}. A picture of each screen is attached, taken after the failure: see there where the console is before "
    "the next press, and ask the user when they do not show it"
)
Shot = Callable[[str, float], Awaitable[Pixels]]
NEXT_GOES_HOME = "the app is suspended; the next input goes to the HOME menu"


async def _wait(seconds: float) -> None:
    """The one wait of this module (a test replaces it, so no test sleeps)."""
    await anyio.sleep(seconds)


def _pid_of(found: list[ProcessInfo], process_name: str) -> int | None:
    """The pid of the one process called ``process_name``; None when none is listed; two or more are ``Refused``."""
    matches = [p for p in found if normalise(p.name) == normalise(process_name)]
    if len(matches) > 1:
        raise Refused(Reason.BAD_ARGUMENT, f"{len(matches)} processes are called {process_name}: the target is ambiguous")
    return matches[0].pid if matches else None


async def _stood_still(client: GdbClient, name: str, boot: Any) -> bool:
    """True when the frame word is the same in ``HOME_LOOK_READS`` reads spread over more than a second. One equal pair (0.1 s) is not
    proof that HOME took: a loading pause stands still as well, and a wrong "it went" leads to a second HOME press that leaves the app.
    Any change means the app still runs in front."""
    first = await front.read_frame(client, name, boot)
    for _ in range(HOME_LOOK_READS - 1):
        await _wait(HOME_LOOK_GAP_S)
        if await front.read_frame(client, name, boot) != first:
            return False
    return True


def _look_budget_s() -> float:
    return len(LOOK_SCREENS) * LOOK_PICTURE_S


def home_and_back_budget_s(rsp_s: float, halt_s: float) -> float:
    """The deadline of ``n3ds_home_and_back`` without its ``away_s`` (a function of the calibration only).

    Twice the HOME press and its gap, two settles of ``CLOSE_HOME_SETTLE_S``, the terms of ``n3ds_peek``'s budget for two boot reads and
    ten frame reads, two process lists, the two pictures after a failed read and two seconds. A deadline after the first HOME would latch with the
    app suspended, so the sum is generous."""
    per_read = halt_s + rsp_s
    reads = 10.0 + 30.0 + (2 + 8) * per_read + rsp_s
    return 2 * HOME_PLAY_BUDGET_S + 2 * CLOSE_HOME_SETTLE_S + reads + 2 * rsp_s + (HOME_LOOK_READS - 1) * HOME_LOOK_GAP_S + _look_budget_s() + BUDGET_SLACK_S


def second_home_budget_s(rsp_s: float, halt_s: float) -> float:
    """What is still ahead at the second HOME: the press, the settle, one process list, one boot read, two frame reads and the two pictures after a failed read. The lease
    asked there is for this, not for the whole tool: the first press and the time away are already used up."""
    return HOME_PLAY_BUDGET_S + CLOSE_HOME_SETTLE_S + 20.0 + 5 * (halt_s + rsp_s) + 2 * rsp_s + _look_budget_s() + BUDGET_SLACK_S


def build_comeback_tools(
    client: GdbClient, calibration: Any, arming: LaunchArming, link_hooks: LinkHooks | None = None, *, shot: Shot | None = None,
) -> list[ToolSpec]:  # fmt: skip
    """``n3ds_home_and_back`` (flag ``gdb_attach``) and ``n3ds_restart`` (flags ``gdb_attach`` and ``link_launch_app``). ``shot``
    takes one screen's picture with no key press (wired: ``input.holds.link_picture``); None: a failed read is always UNKNOWN."""

    def home_budget(args: Mapping[str, Any]) -> ToolBudget:
        away = args.get("away_s", 3)
        away = float(away) if isinstance(away, (int, float)) and not isinstance(away, bool) else float(AWAY_MAX_S)
        away = min(max(away, 0.0), float(AWAY_MAX_S))
        return ToolBudget.of(away + home_and_back_budget_s(calibration.param("rsp_timeout_s"), calibration.param("halt_budget_s")))

    def restart_budget(_args: Mapping[str, Any]) -> ToolBudget:
        rsp, halt = calibration.param("rsp_timeout_s"), calibration.param("halt_budget_s")
        launch = LAUNCH_BUDGET_RSP * rsp + (LINK_STEP_S if link_hooks is not None else 0.0)
        return ToolBudget.of(launch + RESTART_EXTRA_S + (halt + rsp) * 2 + 2 * rsp)

    def home_precheck(args: Mapping[str, Any]) -> None:
        away = args.get("away_s", 3)
        if isinstance(away, bool) or not isinstance(away, (int, float)) or not AWAY_MIN_S <= away <= AWAY_MAX_S:
            raise Refused(Reason.BAD_ARGUMENT, f"away_s is {AWAY_MIN_S} to {AWAY_MAX_S} seconds")
        client.resolve_target(str(args.get("app", "")))

    async def n3ds_home_and_back(session: GateSession, app: str, away_s: float = 3) -> ToolResult:
        """Press HOME, wait away_s seconds (1 to 60), press HOME again, and prove that the same process came back and runs.

        Needs gdb_attach. The app must be in front with its frame counter advancing (else REFUSED, nothing pressed). OK only when,
        after the second press, the pid and the boot file's start_ms are the same and the frame counter advances. The first press
        that does not take (the app still runs in front) is FAILED with no second press. If the second press is refused after the
        first was sent, the app stays suspended at the HOME menu: UNKNOWN, and the latch holds until a human clears it. When a read
        fails after a press, the app may be suspended there: with the link, FAILED with a picture of each screen (look at them before
        the next press); without both pictures, UNKNOWN and the latch. Frames that stand still after the second
        press are FAILED: the app is suspended and the next input goes to the HOME menu.
        """
        home_precheck({"app": app, "away_s": away_s})
        manifest = client.resolve_target(app)
        name = manifest.process_name
        sent = 0  # HOME presses that left this server

        def said(text: str) -> str:
            return f"{text} ({sent} HOME press{'' if sent == 1 else 'es'} sent)"

        async def run() -> ToolResult:
            nonlocal sent
            before_pid = _pid_of(await client.processes(), name)
            if before_pid is None:
                raise Refused(Reason.APP_NOT_RUNNING, f"{app} is not in the process list; nothing was pressed")
            boot, start_ms = await front.boot_and_start(client, name)
            if not await front.advancing(client, name, boot, G_FRAME_GAP_S):
                raise Refused(Reason.APP_NOT_RUNNING, f"{app} is not in front with its frame counter advancing; nothing was pressed")
            outcome = await session.play(home_script(session))  # a Refused here sent nothing
            sent = 1
            if not outcome.ok:
                return failed(Reason.PLAY_FAILED, said(f"the HOME press failed: {outcome.error}"))
            await _wait(CLOSE_HOME_SETTLE_S)
            if not await _stood_still(client, name, boot):
                session.settle("the frame counter advances: the app is in front")
                return failed(Reason.EXPECT_FAILED, said("HOME did not take: the app still runs in front"))
            await _wait(away_s)
            try:
                left = second_home_budget_s(calibration.param("rsp_timeout_s"), calibration.param("halt_budget_s"))
                outcome = await session.play(home_script(session), ToolBudget.of(left).lease_required_s)
            except Refused as exc:  # the first HOME is out and the app is suspended: this is not a REFUSED
                raise Unknown(exc.reason, f"one HOME sent, the app is suspended; the second HOME was refused: {exc.text}") from exc
            sent = 2
            if not outcome.ok:
                return failed(Reason.PLAY_FAILED, said(f"the second HOME press failed: {outcome.error}"))
            await _wait(CLOSE_HOME_SETTLE_S)
            after_pid = _pid_of(await client.processes(), name)
            if after_pid is None:
                return failed(Reason.APP_NOT_RUNNING, said(f"{app} is gone from the process list"))
            boot_after, start_after = await front.boot_and_start(client, name)
            if not await front.advancing(client, name, boot_after, G_FRAME_GAP_S):
                return failed(Reason.EXPECT_FAILED, said(f"still at the HOME menu: the frame counter does not advance; {NEXT_GOES_HOME}"))
            session.settle("the frame counter advances again: the app is in front")
            if start_ms is None or start_after is None:
                return failed(Reason.EXPECT_FAILED, said("the app runs again, but its start_ms could not be read, so it is not proven to be the same run"),
                              pid=after_pid, start_ms=start_after)  # fmt: skip
            if after_pid != before_pid or start_after != start_ms:
                return failed(Reason.EXPECT_FAILED, said("the app was started anew (another pid or start_ms)"), pid=after_pid, start_ms=start_after)
            return ok(f"{app} went to HOME and came back (same pid, same start_ms, frames advance)", pid=after_pid, start_ms=start_after,
                      away_ms=round(away_s * 1000))  # fmt: skip

        return await _after_presses(run(), session, client, name, lambda: sent, said, lambda: _look(session, shot))

    async def n3ds_restart(session: GateSession, app: str) -> ToolResult:
        """Start an app that the console does not list, and prove that it started anew (its boot file's start_ms changed).

        Needs gdb_attach and link_launch_app. It never closes an app: an app that is listed is REFUSED close_from_home with nothing
        sent. The app is started by the same route and checks as n3ds_launch (no catch). OK when start_ms differs from the one read
        before, within 20 s; the same start_ms is FAILED. With no earlier start_ms to compare, OK only if the boot file has one now,
        and the text says that it could not be compared.
        """
        manifest = client.resolve_target(app)
        name = manifest.process_name

        async def run() -> ToolResult:
            if _pid_of(await client.processes(), name) is not None:
                raise Refused(Reason.CLOSE_FROM_HOME, CLOSE_FROM_HOME_TEXT)
            old = await _start_ms_or_none(client, name)
            launched = await check_launchable(client, arming, link_hooks, session, app)
            proc = await arming.launch(session, launched, catch=False)
            new_ms: int | None = None
            seen_boot = None
            for turn in range(RESTART_POLL_MAX):
                if turn:
                    await _wait(RESTART_POLL_S)
                try:
                    seen_boot, new_ms = await front.boot_and_start(client, name)
                except (GdbError, Refused):  # the app has not written (or hello'd) yet
                    seen_boot, new_ms = None, None
                    continue
                if new_ms is not None and new_ms != old:
                    break
            if seen_boot is None or new_ms is None:
                return failed(Reason.EXPECT_FAILED, f"{app} was started, but its boot file has no start_ms after {RESTART_POLL_MAX} reads")
            if old is not None and new_ms == old:
                return failed(Reason.EXPECT_FAILED, f"the boot file did not change: start_ms is still {new_ms}", pid=proc.pid, start_ms=new_ms)
            if not await front.advancing(client, name, seen_boot, G_FRAME_GAP_S):
                return failed(Reason.EXPECT_FAILED, f"{app} started anew but its frame counter does not advance", pid=proc.pid, start_ms=new_ms)
            note = "" if old is not None else "; the earlier start_ms could not be read, so the new one could not be compared"
            return ok(f"{app} started anew{note}", pid=proc.pid, start_ms=new_ms, build_id=seen_boot.build_id)

        return await _mapped(run(), session, client, name)

    return [
        ToolSpec("n3ds_home_and_back", n3ds_home_and_back, Kind.CONSOLE, n3ds_home_and_back.__doc__ or "", home_budget, needs_gdb=True,
                 requires_flag="gdb_attach", precheck=home_precheck, reasons=frozenset({Reason.APP_NOT_RUNNING, Reason.EXPECT_FAILED})),
        ToolSpec("n3ds_restart", n3ds_restart, Kind.CONSOLE, n3ds_restart.__doc__ or "", restart_budget, needs_gdb=True,
                 requires_flag=("gdb_attach", "link_launch_app"), reasons=frozenset({Reason.CLOSE_FROM_HOME, Reason.EXPECT_FAILED})),
    ]  # fmt: skip


async def _start_ms_or_none(client: GdbClient, name: str) -> int | None:
    """The boot file's ``start_ms`` now; None when the file cannot be read (the app is not running, no hello yet) or has none."""
    try:
        return (await front.boot_and_start(client, name))[1]
    except (GdbError, Refused):
        return None


async def _look(session: GateSession, shot: Shot | None) -> tuple[dict[str, bytes], dict[str, str]] | None:
    """One picture of each screen as (PNGs, paths), or None when any of them is missing, late or cannot be stored. Never raises
    for a picture: the caller then answers UNKNOWN with the read's own reason."""
    if shot is None:
        return None
    pixels: dict[str, Pixels] = {}
    try:
        for screen in LOOK_SCREENS:
            with anyio.fail_after(LOOK_PICTURE_S):
                pixels[screen] = await shot(screen, LOOK_PICTURE_S)
        stored = session.console.screens.to_shot_result(MacroResult(stem="after-home", pixels=pixels))
    except Exception:  # noqa: BLE001 - no picture is the safe side: UNKNOWN; cancellation is not an Exception
        return None
    if any(screen not in stored.images for screen in LOOK_SCREENS):
        return None
    return dict(stored.images), dict(stored.paths)


async def _read_failed(reason: Reason, text: str, said: Any, look: Any, cause: Exception) -> ToolResult:
    """A read failed after a press: FAILED with both pictures, else ``Unknown`` (which latches)."""
    seen = await look()
    if seen is None:
        raise Unknown(reason, said(f"{text}; {MAY_BE_SUSPENDED}")) from cause
    images, paths = seen
    plain = failed(reason, said(f"{text}; {LOOK_FIRST}"), pictures=paths)
    return ImageResult(plain.cls, plain.reason, plain.text, plain.data, plain.latch, tuple(images.items()))


async def _after_presses(
    call: Awaitable[ToolResult], session: GateSession, client: GdbClient, target: str, presses: Any, said: Any, look: Any,
) -> ToolResult:  # fmt: skip
    """Map the end of ``n3ds_home_and_back``. Before any press the errors are the plain ones. After one: a ``GdbError`` or a ``Refused``
    of a read is ``_read_failed`` (the app may be suspended) and says how many presses were sent; a halt expiry is FAILED only when the frames
    are proven advancing (then settled), else UNKNOWN; ``Unknown`` passes up and latches."""
    try:
        return await call
    except HaltExpired as exc:
        result = await _after_halt_expiry(session, client, target, exc)  # raises Unknown unless the frame counter advances
        if presses():
            session.settle("the frame counter advances after the halt expired")
            return failed(result.reason or Reason.DEADLINE, said(result.text))
        return result
    except GdbError as exc:
        if not presses():
            return failed(exc.reason, said(str(exc)))
        return await _read_failed(exc.reason, str(exc), said, look, exc)
    except Refused as exc:
        if not presses():
            raise
        return await _read_failed(exc.reason, exc.text, said, look, exc)
