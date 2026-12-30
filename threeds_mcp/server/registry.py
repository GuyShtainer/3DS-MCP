"""The tool registry: the ONLY module that imports the MCP SDK (PLAN 8 risk 2: SDK drift).

``Registry`` holds ``ToolSpec``s, decides which are registered (inert server, cleared flags),
wraps console tools in the gate, and builds an ``MCPServer``. Console tools are registered
with ``readOnlyHint: false``: ``ToolAnnotations(read_only_hint=False)`` is the pydantic field
behind the wire key ``readOnlyHint`` (mcp_types/_types.py ``ToolAnnotations``, alias_generator
``to_camel``), passed as ``annotations=`` to ``MCPServer.add_tool``
(mcp/server/mcpserver/server.py, ``MCPServer.add_tool``). A tool that returns a ``CallToolResult``
is passed through unchanged (mcp/server/mcpserver/utilities/func_metadata.py ``convert_result``),
which is how ``isError`` is set.
"""

from __future__ import annotations

import base64
import inspect
import logging
from collections.abc import Callable, Iterable, Mapping
from typing import Any

from mcp.server import MCPServer
from mcp.server.mcpserver import Context
from mcp.server.mcpserver.tools.base import Tool
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import ValidationError

from threeds_mcp import __version__
from threeds_mcp.server.facade import CalibrationFacade
from threeds_mcp.server.gate import Gate, GateSession
from threeds_mcp.server.groups import TOOL_GROUP, ToolSelection, check_complete, hint, resolve_tools
from threeds_mcp.server.results import ToolResult
from threeds_mcp.server.spec import Kind, ToolSpec

LOG = logging.getLogger("threeds_mcp.server")
SERVER_NAME = "3ds-mcp"
REPLY_BUDGET_BYTES = 1_048_576  # text + base64 images of one reply
#: What the server tells a client at the start: how to be fast. Under 1,500 characters.
INSTRUCTIONS = (
    "These tools drive real consoles over Wi-Fi; each call costs a turn, so do more per call.\n"
    "1. Before anything else start the live view on each console with n3ds_stream_start, with both screens "
    '(screens="both").\n'
    '2. Look with n3ds_screen, which="both", full size (scale 1): a smaller copy does not count as a look.\n'
    "3. For two or more consoles use one n3ds_together call, and put several steps in each console's list. "
    "A joint step that looks is n3ds_screen (n3ds_screenshot without a live view).\n"
    "4. A file step pushes the live view aside, so the look right after it may be a slower single picture."
)


def to_call_tool_result(result: ToolResult) -> CallToolResult:
    """Convert a ``ToolResult`` to the SDK's result: one text block, ``isError`` on all but OK.

    A result that carries ``images`` (an ``ImageResult``: ``(name, png bytes)`` pairs) gets one image block per
    PNG (base64, ``image/png``), after the text, while text plus base64 images stay within
    ``REPLY_BUDGET_BYTES``. An image that would not fit is dropped and the text says so (the tool also keeps
    such a file reachable by path)."""
    text = result.render()
    blocks: list[TextContent | ImageContent] = []
    used = len(text.encode("utf-8"))
    dropped: list[str] = []
    for name, png in getattr(result, "images", ()):
        encoded = base64.b64encode(png).decode("ascii")
        if used + len(encoded) > REPLY_BUDGET_BYTES:
            dropped.append(name)
            continue
        used += len(encoded)
        blocks.append(ImageContent(type="image", data=encoded, mime_type="image/png"))
    if dropped:
        text += f"\n(image(s) {', '.join(dropped)} left out: the reply would exceed {REPLY_BUDGET_BYTES} bytes)"
    return CallToolResult(content=[TextContent(type="text", text=text), *blocks], is_error=result.is_error)


def tool_use_id_of(ctx: Any) -> str | None:
    """The tool-use id from the request's ``_meta`` when the client sent one (any key that reads
    ``toolUseId`` / ``tool_use_id``, e.g. ``claudecode/toolUseId``), else None. The fence matches it exactly.
    Logs the ``_meta`` key names (never the values) at debug level, once per gated call: fence acceptance step 5."""
    try:
        meta = ctx.request_context.meta
        items = dict(meta).items() if meta else ()
    except (AttributeError, TypeError, ValueError):
        return None
    LOG.debug("request _meta keys: %s", sorted(str(key) for key, _ in items))  # key NAMES only, never values
    for key, value in items:
        if str(key).lower().replace("_", "").endswith("tooluseid") and isinstance(value, str) and value:
            return value
    return None


class Registry:
    """Specs in, an ``MCPServer`` out. ``calibration`` and the tool group decide what is registered.

    ``selection`` is the tool group (``server.groups``); omitted, it is read now from ``THREEDS_MCP_TOOLS`` and
    ``console.toml`` and then fixed for the life of the registry (no runtime switch)."""

    def __init__(self, gate: Gate, calibration: CalibrationFacade, selection: ToolSelection | None = None) -> None:
        self._gate = gate
        self._calibration = calibration
        self._selection = selection if selection is not None else resolve_tools()
        self._specs: dict[str, ToolSpec] = {}
        self._sdk_tools: dict[str, tuple[ToolSpec, Tool]] = {}  # validate_args / parameters: one SDK tool per spec
        self._dispatcher: Any = None  # ``server.dispatch.Dispatcher`` once bound: every call then goes through it (MULTI-CONSOLE 2.2)
        self._recipe_open: Callable[[], bool] = lambda: False

    def set_calibration(self, calibration: Any) -> None:
        """The calibration after the start-up acceptance (the server may have turned inert since the registry was built)."""
        self._calibration = calibration

    def bind_dispatcher(self, dispatcher: Any) -> None:
        """Serve through ``dispatcher``: each tool then takes the optional ``console`` argument (§2.9, but the ones the dispatcher
        names as taking none) and a call is resolved to a slot, fenced once, and run by that slot's registry."""
        self._dispatcher = dispatcher
        self._sdk_tools.clear()

    def set_recipe_probe(self, probe: Callable[[], bool]) -> None:
        """Tell the registry how to see an open recipe run (the per-spec slot resolver of ``n3ds_recipe_next`` / ``_end``)."""
        self._recipe_open = probe

    def recipe_open(self) -> bool:
        """True while a recipe run is open on this registry's slot."""
        return self._recipe_open()

    def spec(self, name: str) -> ToolSpec | None:
        """The spec added under ``name`` (registered or not), or None."""
        return self._specs.get(name)

    async def invoke(self, name: str, kwargs: Mapping[str, Any], tool_use_id: str | None = None, fence_token: Any = None) -> ToolResult:
        """Run tool ``name`` of THIS registry the way the stdio wrapper does, from a dispatcher: a LOCAL tool directly, a SAFETY or
        CONSOLE tool through this registry's gate with the dispatcher's ``fence_token``."""
        spec = self._specs[name]
        args = dict(kwargs)
        if spec.kind is Kind.LOCAL:
            return await self._gate.run_local(spec, args, lambda: spec.fn(**args))

        async def body(session: GateSession) -> ToolResult:
            return await spec.fn(session, **args)

        return await self._gate.run(spec, args, body, tool_use_id, fence_token)

    @property
    def selection(self) -> ToolSelection:
        """The tool group this registry was built with."""
        return self._selection

    def add(self, *specs: ToolSpec) -> None:
        """Add specs; a duplicate name is a programming error."""
        for spec in specs:
            if spec.name in self._specs:
                raise ValueError(f"tool {spec.name} registered twice")
            self._specs[spec.name] = spec

    def _eligible(self) -> list[ToolSpec]:
        """The specs the calibration allows: all when calibrated, ``inert_ok`` ones when inert; a spec with
        ``requires_flag`` only while every flag it names is cleared. The tool group is not applied here."""
        out = []
        for spec in self._specs.values():
            if self._calibration.inert and not spec.inert_ok:
                continue
            if not all(self._calibration.flag(flag) for flag in spec.required_flags):
                continue
            out.append(spec)
        return out

    def active(self) -> list[ToolSpec]:
        """The specs that are registered now: what the calibration allows (``_eligible``) AND the tool group shows.
        The group is one more condition; it never widens the inert and flag rules."""
        return [spec for spec in self._eligible() if self._selection.shows(spec.name)]

    def check_groups(self) -> None:
        """Raise ``groups.GroupTableError`` when a spec has no entry in ``TOOL_GROUP``. The server start calls this once
        the specs are all added (a build error, not a user typo)."""
        check_complete(list(self._specs), TOOL_GROUP)

    def hidden_by_group(self) -> list[str]:
        """The names the calibration would register but the tool group hides, sorted."""
        return sorted(spec.name for spec in self._eligible() if not self._selection.shows(spec.name))

    def tools_status(self) -> Mapping[str, Any]:
        """The ``tools`` section of ``n3ds_status``: group, where it came from, how many are shown, which are hidden."""
        selection = self._selection
        hidden = self.hidden_by_group()
        data: dict[str, Any] = {"group": selection.label, "source": selection.source,
                                "shown": len(self.active()), "hidden": hidden}  # fmt: skip
        if selection.error is not None:
            data["error"] = selection.error
        if selection.shadowed_error is not None:
            data["shadowed_error"] = selection.shadowed_error
        if hidden:
            data["hint"] = hint(selection)
        return data

    def names(self) -> list[str]:
        """The registered tool names (what ``tools/list`` shows and gate step 1 checks)."""
        return [spec.name for spec in self.active()]

    def _callable(self, spec: ToolSpec) -> Any:
        """Wrap ``spec.fn`` for the SDK: hide the session parameter, route through the gate."""
        signature = inspect.signature(spec.fn, eval_str=True)
        parameters = list(signature.parameters.values())
        gated = spec.kind is not Kind.LOCAL
        if gated:
            parameters = parameters[1:]
            parameters.append(inspect.Parameter("mcp_ctx", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=Context))
        gate = self._gate
        dispatcher = self._dispatcher
        takes_console = dispatcher is not None and dispatcher.takes_console(spec)
        native_console = takes_console and "console" in signature.parameters  # n3ds_recipe_start already has one (it pins the run's console)
        if takes_console and not native_console:
            parameters.append(inspect.Parameter("console", inspect.Parameter.KEYWORD_ONLY, default=None, annotation=str | None))

        async def tool(**kwargs: Any) -> CallToolResult:
            if dispatcher is not None:
                console = (kwargs.get("console") if native_console else kwargs.pop("console", None)) if takes_console else None
                use_id = tool_use_id_of(kwargs.pop("mcp_ctx", None)) if gated else None
                return to_call_tool_result(await dispatcher.call(spec, kwargs, console, use_id, by_client=True))  # the only caller that says True
            if not gated:
                return to_call_tool_result(await gate.run_local(spec, kwargs, lambda: spec.fn(**kwargs)))
            tool_use_id = tool_use_id_of(kwargs.pop("mcp_ctx", None))

            async def body(session: GateSession) -> ToolResult:
                return await spec.fn(session, **kwargs)

            return to_call_tool_result(await gate.run(spec, kwargs, body, tool_use_id))

        tool.__name__ = spec.name
        if gated:  # the SDK finds the context parameter through __annotations__, not __signature__
            tool.__annotations__ = {"mcp_ctx": Context}
        if takes_console and not native_console:
            tool.__annotations__ = {**getattr(tool, "__annotations__", {}), "console": str | None}
        tool.__doc__ = spec.description or spec.fn.__doc__
        tool.__signature__ = signature.replace(parameters=parameters, return_annotation=inspect.Signature.empty)  # type: ignore[attr-defined]
        return tool

    def _sdk_tool(self, spec: ToolSpec) -> Tool:
        """The SDK's own ``Tool`` for ``spec``, built the way ``build_mcp`` registers it (``MCPServer.add_tool`` ->
        ``Tool.from_function`` over ``self._callable(spec)``), so its argument model is the very one a stdio call is
        validated by. Cached per spec (building the model is not free)."""
        cached = self._sdk_tools.get(spec.name)
        if cached is not None and cached[0] is spec:
            return cached[1]
        tool = Tool.from_function(
            self._callable(spec),
            name=spec.name,
            description=spec.description or spec.fn.__doc__,
            annotations=ToolAnnotations(read_only_hint=spec.is_read_only),
            structured_output=False,
        )
        self._sdk_tools[spec.name] = (spec, tool)
        return tool

    def validate_args(self, spec: ToolSpec, args: Mapping[str, Any]) -> dict[str, Any]:
        """The SDK's argument check for ``spec`` (PLAN 4 5.2 point 3, review 2 m4), without calling the tool.

        Exactly the SDK's path in ``mcp==2.3.0``: ``Tool.from_function(self._callable(spec), ...)`` (which skips the context
        parameter ``find_context_parameter`` finds), then ``tool.fn_metadata.validate_arguments(args)`` (``pre_parse_json``,
        ``arg_model.model_validate``, ``model_dump_one_level``). Returns the arguments as the tool's body would receive them
        (JSON strings parsed, defaults filled, the context parameter absent). Raises ``ValueError`` naming the argument(s)
        that failed. The SDK's model sets no ``extra``, so a key the signature lacks is **dropped silently**, as it is on a
        stdio call: ``parameters`` is how a planner finds such a key."""
        tool = self._sdk_tool(spec)
        try:
            validated = tool.fn_metadata.validate_arguments(dict(args))
        except ValidationError as exc:
            problems = "; ".join(
                f"argument {'.'.join(str(part) for part in err['loc']) or '?'!r}: {err['msg']}" for err in exc.errors(include_url=False)
            )
            raise ValueError(f"{spec.name}: {problems}") from exc
        if self._console_is_added(spec):  # the dispatcher's own parameter: a step runs in its run's pinned slot, spec.fn takes none
            validated.pop("console", None)
        return validated

    def _console_is_added(self, spec: ToolSpec) -> bool:
        """True when the wrapper adds a ``console`` parameter that ``spec.fn`` itself does not take (a step must not carry it)."""
        dispatcher = self._dispatcher
        if dispatcher is None or not dispatcher.takes_console(spec):
            return False
        return "console" not in inspect.signature(spec.fn, eval_str=True).parameters

    def parameters(self, spec: ToolSpec) -> frozenset[str]:
        """The names of the wrapped signature's parameters, the context parameter skipped (review 2 m4): the keys a call of
        ``spec`` may carry. Read from the SDK tool's own view of the callable, so it cannot drift from ``validate_args``."""
        tool = self._sdk_tool(spec)
        names = set(inspect.signature(self._callable(spec)).parameters)
        names.discard(tool.context_kwarg or "")
        if self._console_is_added(spec):
            names.discard("console")
        return frozenset(names)

    def build_mcp(self) -> MCPServer:
        """Build the SDK server with the active tools."""
        server = MCPServer(SERVER_NAME, version=__version__, instructions=INSTRUCTIONS, log_level="WARNING")
        for spec in self.active():
            server.add_tool(
                self._callable(spec),
                name=spec.name,
                description=spec.description or spec.fn.__doc__,
                annotations=ToolAnnotations(read_only_hint=spec.is_read_only),
                structured_output=False,
            )
        return server

    @staticmethod
    async def serve_stdio(server: MCPServer) -> None:
        """Serve ``server`` over stdio until the client closes."""
        await server.run_stdio_async()


def tool_names(specs: Iterable[ToolSpec]) -> list[str]:
    """Names of ``specs`` (small helper for tests and status)."""
    return [spec.name for spec in specs]
