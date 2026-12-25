"""``3ds-mcp unattended watch``: the menu's lines, one JSON line each (UNATTENDED-SWITCH-PLAN 1.2).

It looks at the local files every second and asks the keeper every 5 s, at once when a local file changed. It only
reads. It never calls ``controlcmd.status``, which sleeps 11 s when sends fail.
"""

from __future__ import annotations

import json
import os
import sys
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from pathlib import Path
from typing import Any, TextIO

from threeds_mcp import menubar
from threeds_mcp.config import guard_socket_path, state_dir
from threeds_mcp.unattended import controlcmd, menumodel, switch, windowlock
from threeds_mcp.unattended.menuline import ALIVE
from threeds_mcp.unattended.policy import PolicyError, days_left
from threeds_mcp.unattended.refused import read_refusal

LOOK_S = 1.0
ASK_S = 5.0
ALIVE_S = 10.0
CODE_LOOK_S = 10.0
FAILING_S = 25.0  # the keeper tries a failed send again every 10 s
STALE_CLICK_S = 60.0  # an older refused click found at the start: what has changed since is not known


class _Sends:
    """The failed sends per console, over the answers of one keeper."""

    def __init__(self) -> None:
        self.pid: int | None = None
        self.seen: dict[str, tuple[int, float | None]] = {}  # id -> (count, when it last grew)

    def take(self, answer: controlcmd.Answer, now: float) -> None:
        ids = answer.reply.get("ids")
        counts = {ident: entry.get("send_errors") for ident, entry in ids.items()
                  if isinstance(entry, dict)} if isinstance(ids, dict) else {}  # fmt: skip
        counts = {ident: count for ident, count in counts.items() if isinstance(count, int)}
        smaller = any(count < self.seen[ident][0] for ident, count in counts.items() if ident in self.seen)
        if answer.pid != self.pid or smaller:  # another keeper: its first look says nothing yet
            self.pid, self.seen = answer.pid, {}
        for ident, count in counts.items():
            before = self.seen.get(ident)
            grew = None if before is None else now if count > before[0] else before[1]
            self.seen[ident] = (count, grew)

    def split(self, now: float) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """(the ids that fail now, the ids with older errors only)."""
        failing = tuple(ident for ident, (_, grew) in self.seen.items() if grew is not None and now - grew < FAILING_S)
        before = tuple(ident for ident, (count, _) in self.seen.items() if count > 0 and ident not in failing)
        return failing, before


class _Click:
    """The kept refused click, shown until what the table is made of changes."""

    def __init__(self) -> None:
        self.at: float | None = None
        self.since: tuple[Any, ...] | None = None  # the facts at the first look after it
        self.dropped = False
        self.first_look = True

    def filter(self, refused: dict[str, Any] | None, facts: menumodel.Facts) -> dict[str, Any] | None:
        """``refused`` while it still counts, else None."""
        first_look, self.first_look = self.first_look, False
        if refused is None:
            self.at = None
            return None
        if refused["at"] != self.at:
            self.at, self.since = refused["at"], None
            self.dropped = first_look and time.time() - refused["at"] > STALE_CLICK_S
        if not self.dropped and not facts.switching:
            now = (menumodel.state(facts), facts.wanted, facts.policy_code, menumodel.window_open(facts),
                   facts.agents_allowed)  # fmt: skip
            if self.since is None:
                self.since = now
            self.dropped = now != self.since
        return None if self.dropped else refused


def _app_old() -> bool:
    """True when the installed app was built from another source than the one packaged now."""
    try:
        built = json.loads(menubar.config_file().read_bytes()).get("source_sha")
        packaged = menubar.source_sha()
    except (OSError, ValueError, AttributeError, RecursionError):
        return False  # no app, or what it was built from cannot be read
    return packaged is not None and built != packaged


class _Reader:
    """Reads the facts of one look; keeps what needs more than one."""

    def __init__(self, parts: controlcmd.Parts, clock: Callable[[], float]) -> None:
        self.parts, self.clock = parts, clock
        self.asked_at = 0.0
        self.key: tuple[Any, ...] | None = None  # the local facts at the last question
        self.answer: controlcmd.Answer | None = None
        self.policy: tuple[str, int | None] = ("", None)
        self.sends = _Sends()
        self.click = _Click()

    def _policy(self) -> tuple[str, int | None]:
        try:
            return "", days_left(self.parts.load(), date.today())
        except PolicyError as exc:
            return exc.code, None
        except Exception:  # noqa: BLE001 - as the keeper: an inner error refuses
            return "rules_error", None

    def _here(self) -> dict[str, dict[str, Any]]:
        try:
            idents = self.parts.consoles()
        except Exception:  # noqa: BLE001 - no console line is better than no menu
            return {}
        here = {}
        for ident in idents:
            try:
                here[ident] = controlcmd.console_here(ident)
            except Exception:  # noqa: BLE001 - an empty entry reads "latch: not known"
                here[ident] = {}
        return here

    def facts(self) -> menumodel.Facts:
        sock = Path(guard_socket_path())
        kept = switch.last_switch()  # first: what it holds was written before the lock below was freed
        refused = kept["refused"]
        switching = windowlock.taken(state_dir() / switch.SWITCH_LOCK)
        keeper_locked = windowlock.held(controlcmd.keeper_lock(sock))
        window_locked = windowlock.held(windowlock.lock_path(sock))
        wanted = self.parts.wanted()
        key = (switching, keeper_locked, window_locked, wanted, refused and refused["at"])
        now = self.clock()
        if key != self.key or now - self.asked_at >= ASK_S:
            self.answer = self.parts.ask(sock)
            self.policy = self._policy()
            self.key, self.asked_at = key, now  # only now: a question that failed is asked again at the next look
            if self.answer is not None and self.answer.is_keeper:
                self.sends.take(self.answer, now)
        code, days = self.policy
        keeper = self.answer is not None and self.answer.is_keeper
        if keeper:  # what the keeper itself goes by comes first
            said = self.answer.reply.get("policy")
            code = (said.get("code") if isinstance(said, dict) else "") or code
        failing, failed_before = self.sends.split(now) if keeper else ((), ())
        allowed, problem = switch.agents_setting()
        facts = menumodel.Facts(
            answer=self.answer, keeper_locked=keeper_locked, window_locked=window_locked, switching=switching,
            wanted=wanted, here=self._here(), policy_code=code, days_left=days,
            refusal=read_refusal() if wanted else None, agents_allowed=allowed, agents_problem=problem,
            last=kept["last"], failing=failing, failed_before=failed_before, app_old=_app_old())  # fmt: skip
        return replace(facts, clicked=self.click.filter(refused, facts))


def _code_stamp() -> float:
    """The newest change time of a ``.py`` file of the package."""
    newest = 0.0
    for path in Path(__file__).parents[1].rglob("*.py"):
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:  # gone while we looked
            continue
    return newest


def run(parts: controlcmd.Parts, *, out: TextIO, clock: Callable[[], float], sleep: Callable[[float], None],
        parent: int, code_changed: Callable[[], bool]) -> int:  # fmt: skip
    """Print a menu line when the menu changes and a sign of life every ``ALIVE_S``. Returns 0 when process ``parent``
    is no longer the parent, ``out`` is closed or ``code_changed()`` (asked every ``CODE_LOOK_S``) says so."""
    reader = _Reader(parts, clock)
    shown = ""
    alive_at = code_at = clock()
    while os.getppid() == parent:
        now = clock()
        if now - code_at >= CODE_LOOK_S:
            code_at = now
            if code_changed():
                break
        try:
            line = menumodel.build(reader.facts()).dumps()
        except Exception as exc:  # noqa: BLE001 - the reader never ends over a fact; it says that it does not know
            print(f"watch: a look failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            line = menumodel.lost().dumps()
        try:
            if line != shown:
                print(line, file=out, flush=True)
                shown = line
            if clock() - alive_at >= ALIVE_S:
                alive_at = clock()
                print(ALIVE, file=out, flush=True)
        except (BrokenPipeError, ValueError):  # the app is gone
            break
        sleep(LOOK_S)
    return 0


def main() -> int:
    """Run the reader on the real Mac until the app that started it is gone or the code changed; 0."""
    start = _code_stamp()
    code = run(controlcmd.Parts(), out=sys.stdout, clock=time.monotonic, sleep=time.sleep, parent=os.getppid(),
               code_changed=lambda: _code_stamp() > start)  # fmt: skip
    try:
        sys.stdout.flush()
    except BrokenPipeError:  # or the interpreter complains about it on its way out
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return code
