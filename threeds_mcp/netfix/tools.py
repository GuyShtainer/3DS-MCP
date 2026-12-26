"""The tool ``n3ds_net_fixture``: a stub server on this Mac for your own app's own test server (PLAN §2.3).

The tool is SAFETY, so it runs while latched; ``start`` checks the latch itself. Every UNKNOWN is raised, never returned,
and the gate latches it; the tool's body calls no latch of its own. A stop from a site that is not a tool call (a run's
end, the server's exit) goes through ``stop_async``. The host's methods block, so each runs off the event loop.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable, Mapping
from functools import partial
from pathlib import Path
from typing import Any, Literal

import anyio
import anyio.to_thread

from threeds_mcp.install.serve import ServeError, bind_host_for
from threeds_mcp.manifests import default_recipes_dir
from threeds_mcp.manifests.schema import OWN_TITLE_IDS
from threeds_mcp.netfix import api, netlog, script as scripts
from threeds_mcp.recipes.steps import NET_COUNT_OPS, NET_NAME
from threeds_mcp.run.transcript import RecordError
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.results import Failed, Reason, Refused, ToolResult, Unknown, failed, ok, refused
from threeds_mcp.server.spec import Kind, ToolSpec

LOG = logging.getLogger(__name__)

TOOL = "n3ds_net_fixture"
BUDGET = ToolBudget(20.0, 0.0)
CHECK_KEYS = frozenset({"service", "route", "exchange", "since", "unexpected_ok", "faults_served", "count"})
REASONS = frozenset(Reason(value) for value in api.REASONS)
DESCRIPTION = (
    "Run a stub server on this Mac for your own app's own test server, on your own network, from a written script.\n"
    "action='start' (app, script) serves the script; put the address file it names on the console next. "
    "'phase' (phase) switches the script's phase, empty for the base one. 'check' (check) counts requests: "
    "{service, route or exchange, since: 'start'|'last', unexpected_ok, count: {op: eq|ge|le, value}, "
    "faults_served: {op, value}}. 'status' and 'stop' work while latched. 'log_summary' reads the request log after the stop."
)

Action = Literal["start", "phase", "check", "status", "stop", "log_summary"]


async def stop_async(host: api.NetHost, gate: Any, console_id: str, reason: str) -> api.StopOutcome:
    """Stop the fixture from a site that is not a tool call, and latch ``console_id`` when the stop is not confirmed."""
    with anyio.CancelScope(shield=True):
        try:
            outcome = await anyio.to_thread.run_sync(host.stop, reason)
        except Exception as error:  # noqa: BLE001 - whatever went wrong, the stop is not confirmed
            outcome = api.StopOutcome(False, f"the stop raised {type(error).__name__}")
        if not outcome.stopped:
            await gate.latch_from_task(console_id, Reason.NET_STOP_UNCONFIRMED, outcome.detail)
    return outcome


def _bad(text: str) -> Refused:
    return Refused(Reason.BAD_ARGUMENT, text)


def _compare(name: str, value: Any) -> tuple[str, int]:
    """One ``{op, value}`` table of a check."""
    if (not isinstance(value, Mapping) or set(value) != {"op", "value"} or value["op"] not in NET_COUNT_OPS
            or type(value["value"]) is not int or value["value"] < 0):  # fmt: skip
        raise _bad(f"{name} must be {{op: {'|'.join(NET_COUNT_OPS)}, value: a number from 0}}")
    return value["op"], value["value"]


def _met(got: int, op: str, value: int) -> bool:
    return got == value if op == "eq" else got >= value if op == "ge" else got <= value


class _NetTool:
    """The tool's state between calls: which run the fixture was started in, and where the last check left off."""

    def __init__(self, console: Any, host: api.NetHost, latch_reason: Callable[[], str | None],
                 on_unconfirmed: Callable[[str], None], console_ip: Callable[[], str | None], state_dir: Path,
                 recipes_dir: Path, bind_host: Callable[[str], str]) -> None:  # fmt: skip
        self.console, self.host = console, host
        self.latch_reason, self.on_unconfirmed, self.console_ip = latch_reason, on_unconfirmed, console_ip
        self.state_dir, self.recipes_dir, self.bind_host = state_dir, recipes_dir, bind_host
        self.folder: str | None = None
        # Where ``since: last`` counts from, moved only by a check that judged it: route key -> its counters, "rejected", "unexpected".
        self.cursor: dict[str, Any] = {}

    async def call(self, session: Any, action: Action, app: str = "", script: str = "", phase: str = "",
                   check: dict[str, Any] | None = None) -> ToolResult:  # fmt: skip
        if action == "start":
            return await self._start(app, script)
        if action == "phase":
            return await self._phase(phase)
        if action == "check":
            return self._check(check or {})
        if action == "status":
            return self._status()
        if action == "stop":
            return await self._stop()
        return await self._log_summary()

    def _record(self, **entry: Any) -> None:
        """One transcript line. No ``class``: it is not a call's result, and an UNKNOWN is counted by the call's own line."""
        try:
            self.console.run.record({"event": "netfix", **entry})
        except RecordError as error:
            LOG.warning("the netfix line was not recorded: %s", type(error).__name__)

    def _this_run(self) -> str:
        """The open run's folder, which must be the one the fixture was started in."""
        run = self.console.run.current()
        if run is None or self.folder is None or str(run.folder) != self.folder:
            raise Refused(Reason.NET_NOT_RUNNING, "no fixture was started in this run")
        return self.folder

    # ---- start ----------------------------------------------------------------------------
    def _load(self, app: str, name: str) -> Mapping[str, Any]:
        """The script's plan, after the checks on the app it is for."""
        manifest = self.console.manifests.get(app)
        if manifest is None:
            raise _bad(f"no manifest is named {app!r}")
        if not manifest.net_address_file:
            raise _bad(f"the manifest of {app!r} has no net key, so it reads no address file")
        if manifest.title_id.upper() not in OWN_TITLE_IDS:
            raise Refused(Reason.NET_NOT_OWN_BUILD, f"{app!r} is not a build of your own that the fixture may serve")
        if re.fullmatch(NET_NAME, name) is None:
            raise _bad("a script name is letters, digits, '_' and '-' only")
        for path in (self.recipes_dir / app / "net" / f"{name}.toml", self.state_dir / "net" / f"{name}.toml"):
            if path.is_file():
                return scripts.load(path)
        raise _bad(f"no script {name!r} for {app!r}: neither its recipe folder nor the state folder has it")

    async def _start(self, app: str, name: str) -> ToolResult:
        run = self.console.run.current()
        if run is None:
            return refused(Reason.NET_NO_RUN, "open a run first; the request log goes in its folder")
        latch = self.latch_reason()
        if latch is not None:
            return refused(Reason.LATCH_SET, "the server is latched, so no fixture is started", latch=latch)
        if self.host.state in ("up", "stop_unconfirmed"):
            return refused(Reason.BUSY, "a fixture is up, or an earlier one was not confirmed stopped")
        plan = self._load(app, name)
        address = self.console_ip()
        if address is None:
            return refused(Reason.NET_NO_ROUTE, "this server has no console address")
        try:
            bind = self.bind_host(address)
        except ServeError:
            return refused(Reason.NET_NO_ROUTE, "no private network route to the console")
        folder = str(run.folder)

        def begin() -> api.StartOutcome:
            outcome = self.host.start(folder, plan, bind_host=bind, peer=address, lifetime_s=plan["max_s"],
                                      latch_reason=self.latch_reason, on_unconfirmed=self.on_unconfirmed)  # fmt: skip
            self.folder, self.cursor = folder, {}  # in the thread: kept even when the call is cancelled meanwhile
            now = self.console.run.current()  # the run may have closed while the fixture was coming up
            if now is None or str(now.folder) != folder:
                stop = self.host.stop("late start")
                if not stop.stopped:
                    raise api.NetRefused("net_stop_unconfirmed", stop.detail)
                raise api.NetRefused("net_no_run", "the run ended while the fixture was starting; it was stopped")
            return outcome

        try:
            outcome = await anyio.to_thread.run_sync(begin)
        except api.NetRefused as error:
            if error.reason == Reason.NET_STOP_UNCONFIRMED.value:
                raise Unknown(Reason.NET_STOP_UNCONFIRMED, error.text) from None
            return refused(Reason(error.reason), error.text)
        except Exception as error:  # noqa: BLE001 - only the type: an OSError's text may hold an address
            return failed(Reason.INTERNAL, f"the fixture did not start ({type(error).__name__}); nothing is left bound")
        self._record(what="up", services=len(outcome.ports), script_sha1=outcome.script_sha1[:8])
        shown = outcome.address_file
        home, real = Path.home().resolve(), Path(shown).resolve()
        if real.is_relative_to(home):
            shown = f"~/{real.relative_to(home)}"
        return ok(f"the fixture is up: put the address file {shown} on the console", services=len(outcome.ports),
                  ports=dict(outcome.ports), address_file=shown)  # fmt: skip

    # ---- phase, check, status --------------------------------------------------------------
    async def _phase(self, name: str) -> ToolResult:
        self._this_run()
        try:
            await anyio.to_thread.run_sync(self.host.phase, name)
        except api.NetRefused as error:
            if error.reason == Reason.NET_STOP_UNCONFIRMED.value:
                raise Unknown(Reason.NET_STOP_UNCONFIRMED, error.text) from None
            if error.reason == Reason.NET_PORT_BUSY.value:
                raise Failed(Reason.NET_PORT_BUSY, error.text) from None
            return refused(Reason(error.reason), error.text)
        except TimeoutError:
            return failed(Reason.INTERNAL, "the fixture did not answer the phase switch; stop it")
        self._record(what="phase", phase=name)
        return ok(f"phase {name or '(base)'}")

    def _check(self, check: Mapping[str, Any]) -> ToolResult:
        self._this_run()
        if unknown_keys := set(check) - CHECK_KEYS:
            raise _bad(f"check has no key {', '.join(sorted(map(repr, unknown_keys)))}")
        service = check.get("service")
        if service not in self.host.ports:
            raise _bad("check needs service: the name of one of the script's services")
        if "route" in check and "exchange" in check:
            raise _bad("check takes route or exchange, not both")
        since = check.get("since", "start")
        unexpected_ok = check.get("unexpected_ok", False)
        if since not in ("start", "last") or not isinstance(unexpected_ok, bool):
            raise _bad("since is 'start' or 'last', and unexpected_ok is true or false")
        wanted = {"requests": _compare("count", check.get("count", {"op": "ge", "value": 1}))}
        if "faults_served" in check:
            wanted["faults_served"] = _compare("faults_served", check["faults_served"])
        if self.host.ended_by:  # a stop it made itself: what the app asked after that was refused and never counted
            return failed(Reason.NET_CHECK_FAILED, f"the fixture stopped by itself ({self.host.ended_by}) before this check")
        now = self.host.counters()
        item = check.get("route", check.get("exchange"))
        if item is None:
            keys = [key for key in now["routes"] if key.startswith(f"{service}/")]
        elif f"{service}/{item}" in now["routes"]:
            keys = [f"{service}/{item}"]
        else:
            raise _bad(f"service {service!r} has no such route or exchange")
        before = self.cursor if since == "last" else {}
        counts = {name: sum(now["routes"][key][name] - before.get(key, {}).get(name, 0) for key in keys)
                  for name in ("requests", "faults_served")}  # fmt: skip
        counts["unexpected"] = now["unexpected"] - before.get("unexpected", 0)
        counts["rejected"] = now["rejected"] - before.get("rejected", 0)
        self.cursor.update({key: now["routes"][key] for key in keys}, rejected=now["rejected"])
        if not unexpected_ok:  # a check that did not judge the off-script requests leaves them for the next one
            self.cursor["unexpected"] = now["unexpected"]
        misses = [f"{name} is {counts[name]}, wanted {op} {value}" for name, (op, value) in wanted.items()
                  if not _met(counts[name], op, value)]  # fmt: skip
        if counts["unexpected"] and not unexpected_ok:
            misses.append(f"{counts['unexpected']} request(s) were off the script")
        if misses:
            return failed(Reason.NET_CHECK_FAILED, "; ".join(misses), **counts)
        return ok("the check is met", **counts)

    def _status(self) -> ToolResult:
        data: dict[str, Any] = {"state": self.host.state, "ports": dict(self.host.ports)}
        try:
            data["counters"] = dict(self.host.counters())
        except api.NetRefused:
            pass  # no fixture was ever started
        return ok(f"the fixture is {data['state']}", **data)

    # ---- stop, log ---------------------------------------------------------------------------
    async def _stop(self) -> ToolResult:
        was = self.host.state
        with anyio.CancelScope(shield=True):
            try:
                outcome = await anyio.to_thread.run_sync(partial(self.host.stop, api.BY_HAND))
            except Exception as error:  # noqa: BLE001 - whatever went wrong, the stop is not confirmed
                raise Unknown(Reason.NET_STOP_UNCONFIRMED, f"the stop raised {type(error).__name__}") from None
        if not outcome.stopped:
            raise Unknown(Reason.NET_STOP_UNCONFIRMED, outcome.detail)
        if was != "idle":
            self._record(what="down")
        return ok("the fixture is stopped")

    async def _log_summary(self) -> ToolResult:
        folder = self._this_run()
        if self.host.state != "stopped":
            raise _bad("stop the fixture first; the log is read after it")
        read = await anyio.to_thread.run_sync(netlog.read_log, netlog.log_path(folder))
        if not read.ok:
            what = "missing" if read.missing else f"unreadable at line {read.unreadable_line}"
            raise Unknown(Reason.NET_LOG_UNREADABLE, f"the request log is {what}")
        counters = self.host.counters()
        capped, lost = bool(counters.get("log_capped")), counters.get("log_errors", 0)  # lost: lines that could not be written
        text = f"{read.lines} log line(s)" + (f", {lost} lost" if lost else "")
        return ok(text, lines=read.lines, torn=read.torn, capped=capped, lost=lost)


def build_netfix_tools(console: Any, host: api.NetHost, *, latch_reason: Callable[[], str | None],
                       on_unconfirmed: Callable[[str], None], console_ip: Callable[[], str | None], state_dir: Path,
                       recipes_dir: Path | None = None,
                       bind_host: Callable[[str], str] = bind_host_for) -> list[ToolSpec]:  # fmt: skip
    """The spec of ``n3ds_net_fixture``, for the wiring to register once the gate exists.

    ``latch_reason`` is the gate's; ``on_unconfirmed`` latches from the host's own thread when a stop it made by itself
    (lifetime, latch) is not confirmed; ``console_ip`` is the console's address or None.
    """
    tool = _NetTool(console, host, latch_reason, on_unconfirmed, console_ip, state_dir,
                    recipes_dir or default_recipes_dir(), bind_host)  # fmt: skip
    return [ToolSpec(TOOL, tool.call, kind=Kind.SAFETY, description=DESCRIPTION, budget=BUDGET, reasons=REASONS)]
