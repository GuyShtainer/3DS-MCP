"""PLAN 4 section 5.2 point 3 / 8 (review M1, review 2 m4): ``Registry.validate_args`` and ``Registry.parameters``.

``validate_args`` is the SDK's own argument check (``Tool.from_function`` over the registry's wrapped callable, then
``fn_metadata.validate_arguments``), without calling the tool. These tests hold it to the SDK: the arguments it returns are
the ones a stdio call hands the body, the context parameter is skipped, a failure is a ``ValueError`` naming the argument,
and an unknown key is dropped exactly as the SDK drops it (``parameters`` is how a planner sees one).
"""

from __future__ import annotations

import inspect
from typing import Any

import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool

from tests.server_helpers import build
from threeds_mcp.server.gate import GateSession
from threeds_mcp.server.results import ToolResult, ok
from threeds_mcp.server.spec import Kind, ToolSpec

pytestmark = pytest.mark.anyio

SEEN: list[dict[str, Any]] = []


async def n3ds_t_typed(session: GateSession, count: int, name: str = "a", flag: bool = False, items: list[int] | None = None) -> ToolResult:
    SEEN.append({"count": count, "name": name, "flag": flag, "items": items})
    return ok("typed")


async def n3ds_t_local(x: int, y: str = "q") -> ToolResult:
    SEEN.append({"x": x, "y": y})
    return ok("local")


async def n3ds_t_safe(session: GateSession, n: int = 1) -> ToolResult:
    return ok("safe")


def harness() -> Any:
    SEEN.clear()
    specs = [
        ToolSpec("n3ds_t_typed", n3ds_t_typed, Kind.CONSOLE, "typed"),
        ToolSpec("n3ds_t_local", n3ds_t_local, Kind.LOCAL, "local"),
        ToolSpec("n3ds_t_safe", n3ds_t_safe, Kind.SAFETY, "safe"),
    ]
    return build(specs=specs)


def spec_of(h: Any, name: str) -> ToolSpec:
    return next(s for s in h.registry.active() if s.name == name)


async def test_the_arguments_come_back_as_the_body_would_receive_them(isolated_env: Any) -> None:
    h = harness()
    spec = spec_of(h, "n3ds_t_typed")
    got = h.registry.validate_args(spec, {"count": "3", "items": "[1, 2]"})  # a string count, a JSON-string list
    assert got == {"count": 3, "name": "a", "flag": False, "items": [1, 2]}  # coerced, parsed, defaults filled
    await h.call("n3ds_t_typed", count="3", items="[1, 2]")  # the stdio path
    assert SEEN[-1] == got
    h.gate.lock.release()


async def test_it_is_the_sdk_s_own_path(isolated_env: Any) -> None:
    """``Tool.from_function`` over the registry's callable: the same model, and the context parameter found and skipped."""
    h = harness()
    for name in ("n3ds_t_typed", "n3ds_t_local", "n3ds_t_safe"):
        spec = spec_of(h, name)
        tool = Tool.from_function(h.registry._callable(spec), name=name, structured_output=False)
        for args in ({"count": 7}, {"x": 2, "y": "z"}, {"n": "5"}, {}, {"count": "bad"}, {"count": 1, "nope": 2}):
            try:
                want: Any = tool.fn_metadata.validate_arguments(dict(args))
            except Exception as exc:  # noqa: BLE001 - whatever the SDK says, validate_args must say it too
                with pytest.raises(ValueError):
                    h.registry.validate_args(spec, args)
                assert isinstance(exc, ValueError)  # pydantic's ValidationError is a ValueError
            else:
                assert h.registry.validate_args(spec, args) == want
    assert Tool.from_function(h.registry._callable(spec_of(h, "n3ds_t_typed")), name="x").context_kwarg == "mcp_ctx"
    assert Tool.from_function(h.registry._callable(spec_of(h, "n3ds_t_local")), name="x").context_kwarg is None


@pytest.mark.parametrize(
    "args, named",
    [({"count": "many"}, "count"), ({}, "count"), ({"count": 1, "flag": "perhaps"}, "flag"), ({"count": 1, "items": ["a"]}, "items")],
)
async def test_a_bad_argument_is_a_value_error_naming_it_and_the_stdio_path_refuses_too(
    isolated_env: Any, args: dict[str, Any], named: str
) -> None:
    h = harness()
    with pytest.raises(ValueError) as caught:
        h.registry.validate_args(spec_of(h, "n3ds_t_typed"), args)
    assert named in str(caught.value) and "n3ds_t_typed" in str(caught.value)
    with pytest.raises(ToolError):  # the SDK refuses it before the gate: the body never ran
        await h.call("n3ds_t_typed", **args)
    assert SEEN == []


async def test_an_unknown_key_is_dropped_as_the_sdk_drops_it_and_parameters_names_the_real_ones(isolated_env: Any) -> None:
    h = harness()
    spec = spec_of(h, "n3ds_t_typed")
    assert h.registry.validate_args(spec, {"count": 1, "settle": True}) == {"count": 1, "name": "a", "flag": False, "items": None}
    await h.call("n3ds_t_typed", count=1, settle=True)
    assert SEEN[-1] == {"count": 1, "name": "a", "flag": False, "items": None}  # the stdio path dropped it too
    assert h.registry.parameters(spec) == frozenset({"count", "name", "flag", "items"})
    assert "settle" not in h.registry.parameters(spec)
    h.gate.lock.release()


async def test_parameters_skip_the_session_and_the_context_for_each_kind(isolated_env: Any) -> None:
    h = harness()
    assert h.registry.parameters(spec_of(h, "n3ds_t_typed")) == {"count", "name", "flag", "items"}  # CONSOLE: no session, no mcp_ctx
    assert h.registry.parameters(spec_of(h, "n3ds_t_safe")) == {"n"}  # SAFETY is gated: the same wrapping
    assert h.registry.parameters(spec_of(h, "n3ds_t_local")) == {"x", "y"}  # LOCAL: its whole signature
    for name in ("n3ds_t_typed", "n3ds_t_safe", "n3ds_t_local"):
        assert not {"mcp_ctx", "session"} & h.registry.parameters(spec_of(h, name))


async def test_the_context_parameter_never_appears_in_the_validated_arguments(isolated_env: Any) -> None:
    h = harness()
    got = h.registry.validate_args(spec_of(h, "n3ds_t_typed"), {"count": 1, "mcp_ctx": "sneaky"})
    assert "mcp_ctx" not in got  # not a model field: dropped, so a recipe cannot smuggle a context in


async def test_a_local_tool_validates_like_any_other(isolated_env: Any) -> None:
    h = harness()
    assert h.registry.validate_args(spec_of(h, "n3ds_t_local"), {"x": "4"}) == {"x": 4, "y": "q"}
    with pytest.raises(ValueError, match="x"):
        h.registry.validate_args(spec_of(h, "n3ds_t_local"), {})


async def test_the_sdk_tool_is_cached_per_spec_and_rebuilt_for_a_different_spec(isolated_env: Any) -> None:
    h = harness()
    spec = spec_of(h, "n3ds_t_typed")
    first = h.registry._sdk_tool(spec)
    assert h.registry._sdk_tool(spec) is first
    other = ToolSpec("n3ds_t_typed", n3ds_t_safe, Kind.CONSOLE, "a different spec with the same name")
    assert h.registry._sdk_tool(other) is not first
    assert h.registry.parameters(other) == {"n"}


class _TakesConsole:
    """A stand-in dispatcher: every tool carries the optional ``console`` argument (as under multi-console)."""

    @staticmethod
    def takes_console(spec: ToolSpec) -> bool:
        return True


async def test_a_step_never_carries_the_wrappers_console_argument(isolated_env: Any) -> None:
    """MC-FIX-SUITE: the dispatcher adds ``console`` to the wrapped signature, so ``validate_args`` filled it with None and a
    recipe step then called ``spec.fn(session, console=None)``: ``TypeError: ... unexpected keyword argument 'console'``."""
    h = harness()
    h.registry.bind_dispatcher(_TakesConsole())
    spec = spec_of(h, "n3ds_t_typed")
    got = h.registry.validate_args(spec, {"count": 3, "console": "n2"})
    assert got == {"count": 3, "name": "a", "flag": False, "items": None}
    assert "console" not in h.registry.parameters(spec)  # a recipe step naming one is a stray key to the planner
    assert "console" in inspect.signature(h.registry._callable(spec)).parameters  # the stdio tool still offers it
    h.gate.lock.release()
