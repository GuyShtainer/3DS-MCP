"""B5 N4a: the manifest ``net`` key, the ``net_fixture`` and ``expect_net`` recipe steps and their plan checks (plan rows T27, T29, T30).

``n3ds_net_fixture`` is not registered yet (lane N3b1), so the planner is run against fake specs with the planned names and
parameters. The put's ``local`` is a shape at check time; the runner injects the run's own file (lane N4b)."""

from __future__ import annotations

import dataclasses
from pathlib import Path
from typing import Any

import pytest

from tests.recipe_rf_support import ALL_FLAGS, flags_of, make_specs, sdk_validator
from threeds_mcp.manifests import schema as manifest_schema
from threeds_mcp.manifests.schema import ManifestError, parse_manifest, to_facade
from threeds_mcp.recipes.plan import plan
from threeds_mcp.recipes.schema import RecipeError, parse_recipe
from threeds_mcp.recipes.steps import ONLINE_DO, STEP_TYPES
from threeds_mcp.server.deadlines import ToolBudget
from threeds_mcp.server.facade import Manifest
from threeds_mcp.server.spec import Kind, ToolSpec

ROOT = Path(__file__).resolve().parents[1]
NETFIX = ROOT / "recipes" / "netfix"
ADDRESS = "sdmc:/3ds-mcp/netfix/net.txt"
NETFIX_ID = "000400000F3DEA00"
OTHER_ID = "000400000F3DE7E0"  # a fake title id (tools/r14_fake_ids.txt)
NET_LINE = f'net = {{ address_file = "{ADDRESS}" }}'


def _manifest_text(title_id: str = NETFIX_ID, net: str = NET_LINE, extra: str = "", logs: str = '"sdmc:/3ds-mcp/netfix/net.csv"') -> str:
    return (
        f'title_id = "{title_id}"\nprocess_name = "0MCPNET"\nwritable = ["sdmc:/3ds-mcp/netfix/"]\n'
        f"logs = [{logs}]\n{net}\n{extra}\n"
    )


def _facade(text: str | None = None) -> Manifest:
    model = parse_manifest("netfix", text if text is not None else (NETFIX / "app.toml").read_text())
    known = {f.name for f in dataclasses.fields(Manifest)}
    return Manifest(**{k: v for k, v in to_facade(model).items() if k in known})


# ------------------------------------------------------------------ fake specs

async def n3ds_net_fixture(session: Any, action: str, app: str = "", script: str = "", phase: str = "",
                           check: dict[str, Any] | None = None) -> None: ...  # fmt: skip
async def n3ds_put(session: Any, local: str, path: str, route: str = "auto") -> None: ...


def _specs() -> dict[str, ToolSpec]:
    specs = make_specs()
    specs["n3ds_net_fixture"] = ToolSpec("n3ds_net_fixture", n3ds_net_fixture, Kind.SAFETY, "", ToolBudget.of(15.0))
    specs["n3ds_put"] = ToolSpec("n3ds_put", n3ds_put, Kind.CONSOLE, "", ToolBudget.of(30.0))
    return specs


def _plan(text: str, name: str = "net", manifest: Manifest | None = None, specs: dict[str, ToolSpec] | None = None) -> Any:
    specs = specs if specs is not None else _specs()
    flags = flags_of(*ALL_FLAGS)
    recipe = parse_recipe(name, text.encode())
    registered = {n for n, s in specs.items() if all(flags(f) for f in s.required_flags)}
    return plan(recipe, manifest or _facade(), specs, registered, sdk_validator(), flags, {})


def _shipped(name: str) -> str:
    return (NETFIX / "recipes" / f"{name}.toml").read_text()


def _given(args: Any) -> dict[str, Any]:
    """The args a step set: the validated form also carries the tool's defaults (a cleared phase is "" and stays)."""
    return {k: v for k, v in args.items() if v not in ("", None, "auto") or (k == "phase" and args["action"] == "phase")}


def _calls(planned: Any) -> list[tuple[str, dict[str, Any]]]:
    return [(c.tool, _given(c.args)) for p in planned.steps for c in p.calls if c.tool in ("n3ds_net_fixture", "n3ds_put")]


def _check(service: str, **keys: Any) -> tuple[str, dict[str, Any]]:
    return ("n3ds_net_fixture", {"action": "check", "check": {"service": service, **keys}})


def _count(op: str, value: int) -> dict[str, Any]:
    return {"op": op, "value": value}


def _start(script: str, path: str = ADDRESS) -> list[tuple[str, dict[str, Any]]]:
    return [
        ("n3ds_net_fixture", {"action": "start", "app": "netfix", "script": script}),
        ("n3ds_put", {"local": "net/address.txt", "path": path}),
    ]


# ------------------------------------------------------------------ T27: planned calls

def test_t27_net_recipe_plans_the_fixture_calls_in_order():
    planned = _plan(_shipped("net"))
    assert _calls(planned) == [
        *_start("basic"),
        _check("api", route="GET /ping", count=_count("ge", 1)),
        _check("api", route="* /data", count=_count("eq", 2)),
        _check("raw", exchange="hello", count=_count("ge", 1)),
        _check("echo", exchange="hello", count=_count("ge", 1)),
        ("n3ds_net_fixture", {"action": "phase", "phase": "outage"}),
        _check("api", since="last", faults_served=_count("ge", 1)),
    ]
    order = [p.step.do for p in planned.steps]
    assert order.index("net_fixture") < order.index("launch")


def test_t27_slow_recipe_plans_the_slow_script():
    calls = _calls(_plan(_shipped("net-slow"), name="net-slow"))
    assert calls[:2] == _start("slow")
    assert [a["check"]["route"] for t, a in calls[2:]] == ["GET /ping", "GET /data"]


def test_t27_the_put_path_is_the_manifests_address_file():
    other = "sdmc:/3ds-mcp/netfix/other.txt"
    manifest = _facade(_manifest_text(net=f'net = {{ address_file = "{other}" }}'))
    assert _calls(_plan(_shipped("net"), manifest=manifest))[:2] == _start("basic", other)


def test_t27_the_remaining_check_keys_and_a_cleared_phase():
    text = _recipe(
        _FIXTURE, 'do = "net_fixture"\nphase = ""',
        'do = "expect_net"\nservice = "api"\nsince = "start"\nunexpected_ok = true\ncount = 3\nop = "le"',
        'do = "expect_net"\nservice = "api"',
    )  # fmt: skip
    assert _calls(_plan(text))[2:] == [
        ("n3ds_net_fixture", {"action": "phase", "phase": ""}),
        _check("api", since="start", unexpected_ok=True, count=_count("le", 3)),
        _check("api"),
    ]


# ------------------------------------------------------------------ T27: plan errors

_FIXTURE = 'do = "net_fixture"\nscript = "basic"'
_LAUNCH = 'do = "launch"'
_EXPECT = 'do = "expect_net"\nservice = "api"'


def _recipe(*steps: str, header: str = "") -> str:
    head = f'format = 1\nname = "net"\nrevision = 1\ntitle = "t"\napp = "netfix"\ntitle_id = "{NETFIX_ID}"\n{header}[build]\nexpect = "none"\n'
    return head + "".join(f"[[step]]\n{s}\n" for s in steps)


def _refused(text: str, match: str, code: str = "invalid", manifest: Manifest | None = None) -> None:
    with pytest.raises(RecipeError, match=match) as info:
        _plan(text, manifest=manifest)
    assert info.value.code == code, str(info.value)


def test_t27_expect_net_and_phase_need_an_earlier_fixture():
    _refused(_recipe(_LAUNCH, _EXPECT), "needs a net_fixture")
    _refused(_recipe(_EXPECT, _FIXTURE, _LAUNCH), "needs a net_fixture")
    _refused(_recipe('do = "net_fixture"\nphase = "outage"', _FIXTURE), "needs a net_fixture")


def test_t27_the_fixture_starts_once_and_before_the_first_launch():
    _refused(_recipe(_LAUNCH, _FIXTURE), "before the first")
    _refused(_recipe('do = "catch"', _FIXTURE) + '[[finally]]\ndo = "catch_end"\n', "before the first")
    _refused(_recipe(_FIXTURE, _FIXTURE, _LAUNCH), "one net_fixture script")


def test_t27_the_app_needs_a_net_key():
    _refused(_recipe(_FIXTURE, _LAUNCH), "no net key", "mismatch", _facade(_manifest_text(net="")))


def test_t27_a_net_recipe_takes_no_start_state():
    _refused(_recipe(_FIXTURE, _LAUNCH, header='emu_start = "netfix/home"\n'), "emu_start")


@pytest.mark.parametrize("step", [
    f'do = "expect_log"\nlog = "{ADDRESS}"\ncheck = {{ contains = "x" }}\nsince = "file"', f'do = "mark"\nlog = "{ADDRESS}"',
    f'do = "pull"\nlogs = ["{ADDRESS}"]', 'do = "pull"\nlogs = "all"',
])  # fmt: skip
def test_t27_no_step_reads_the_address_file(step: str):
    manifest = _facade(_manifest_text(logs=f'"sdmc:/3ds-mcp/netfix/net.csv", "{ADDRESS}"'))
    _refused(_recipe(_FIXTURE, _LAUNCH, 'do = "close"', step), "address_file", manifest=manifest)


@pytest.mark.parametrize("step", [
    'do = "net_fixture"', 'do = "net_fixture"\nscript = "basic"\nphase = "outage"', 'do = "net_fixture"\nscript = "../x"',
    'do = "expect_net"', _EXPECT + '\nroute = "GET /ping"\nexchange = "hello"', _EXPECT + '\nop = "eq"',
    _EXPECT + '\ncount = 1\nop = ">="', _EXPECT + '\ncount = -1', _EXPECT + '\nsince = "boot"',
    _EXPECT + '\nfaults_served = 1', _EXPECT + '\nfaults_served = { op = "ge" }',
])  # fmt: skip
def test_t27_bad_step_keys_are_refused(step: str):
    steps = (step, _LAUNCH) if "script" in step else (_FIXTURE, _LAUNCH, step)
    _refused(_recipe(*steps), "script|phase|service|route|op|count|since|faults_served")


def test_t27_an_unbuilt_tool_hides_the_recipe():
    specs = _specs()
    del specs["n3ds_net_fixture"]
    with pytest.raises(RecipeError, match="n3ds_net_fixture") as info:
        _plan(_shipped("net"), specs=specs)
    assert info.value.code == "hidden"


# ------------------------------------------------------------------ T29: the manifest key

def test_t29_the_shipped_manifest_declares_the_address_file():
    model = parse_manifest("netfix", (NETFIX / "app.toml").read_text())
    assert model.title_id == NETFIX_ID and model.net_address_file == ADDRESS
    assert model.widening["net"] == {"address_file": ADDRESS} and to_facade(model)["net_address_file"] == ADDRESS
    assert model.logs == ("sdmc:/3ds-mcp/netfix/net.csv",)


def test_t29_the_key_is_widening_and_absent_from_the_snapshot_when_unset():
    plain = parse_manifest("netfix", _manifest_text(net=""))
    first = parse_manifest("netfix", _manifest_text())
    second = parse_manifest("netfix", _manifest_text(net='net = { address_file = "sdmc:/3ds-mcp/netfix/b.txt" }'))
    assert "net" not in plain.widening and plain.net_address_file == "" and to_facade(plain)["net_address_file"] == ""
    assert len({plain.widening_digest, first.widening_digest, second.widening_digest}) == 3


@pytest.mark.parametrize("net", [
    'net = { address_file = "sdmc:/3ds-mcp/elsewhere/net.txt" }',  # outside writable
    'net = { address_file = "sdmc:/3ds-mcp/netfix/net.csv" }',  # not .txt
    'net = { address_file = "sdmc:/3ds-mcp/netfix" }',
    f'net = {{ address_file = "sdmc:/3ds-mcp/netfix/{"a" * 80}.txt" }}',  # over 96 characters
    'net = { address_file = 3 }', "net = {}", f'net = {{ address_file = "{ADDRESS}", port = 1 }}', f'net = "{ADDRESS}"',
])  # fmt: skip
def test_t29_bad_address_files_are_refused(net: str):
    with pytest.raises(ManifestError, match="net|address_file"):
        parse_manifest("netfix", _manifest_text(net=net))


def test_t29_the_probe_tree_is_refused():
    text = _manifest_text(net='net = { address_file = "sdmc:/3ds-mcp/probe/0MCPNET/net.txt" }')
    text = text.replace('writable = ["sdmc:/3ds-mcp/netfix/"]', 'writable = ["sdmc:/3ds-mcp/"]')
    with pytest.raises(ManifestError):
        parse_manifest("netfix", text)


@pytest.mark.parametrize("extra", ["", 'repo = "/work/netfix"'])
def test_t29_only_our_own_builds_a_declared_repo_does_not_count(extra: str):
    with pytest.raises(ManifestError, match="net_not_own_build"):
        parse_manifest("netfix", _manifest_text(title_id=OTHER_ID, extra=extra))


def test_t29_own_title_ids_equal_the_tracked_list():
    lines = (ROOT / "tools" / "own_title_ids.txt").read_text().splitlines()
    listed = {line.split("#")[0].strip().upper() for line in lines} - {""}
    assert manifest_schema.OWN_TITLE_IDS == listed


GOLDEN = {  # (digest, widening_digest) at 7b9723d8, before the net key
    "docs/phase2/3dgba-manifest.example.toml": (
        "3dgba",
        "0c78babd05ac22ea0ba869d6495a984d628a30134ee5174d973d2fa1b76200b0",
        "43dd26c4bd9a4a6f73cc5558ab368094d152f9d6c14a7118e64a425893ad8025",
    ),
    "recipes/fixture/app.toml": (
        "fixture",
        "924fd098ef8a5d4b74d8fe89fc2c33ccc2d88ff01880e6fa0bc1a2bcff4058a8",
        "14524192a24185a7c9d9226e6cad251f645bd8a6d32ddc711c019b67889ea907",
    ),
    "recipes/testapp/app.toml": (
        "testapp",
        "e66a80aeb92588b13e2edcdd242bace2806fc0c53cb20589d495fb159b0d3a55",
        "d93871bfee189fe37d9c1b9143fbc44fbbf979adc21fcfe36c8b008d7841888b",
    ),
}


@pytest.mark.parametrize(
    "path", [pytest.param(p, marks=pytest.mark.notes) if p.startswith("docs/") else p for p in sorted(GOLDEN)]
)
def test_t29_no_other_manifest_digest_changes(path: str):
    model = parse_manifest(GOLDEN[path][0], (ROOT / path).read_text(), may_claim_test_app=True)
    assert (model.digest, model.widening_digest) == GOLDEN[path][1:]


# ------------------------------------------------------------------ T30: the kinds

def test_t30_the_two_kinds():
    fixture, expect = STEP_TYPES["net_fixture"], STEP_TYPES["expect_net"]
    assert (fixture.kind, fixture.tools) == ("act", ("n3ds_net_fixture", "n3ds_put"))
    assert (expect.kind, expect.tools, expect.final_ok) == ("observe", ("n3ds_net_fixture",), False)
    assert not fixture.final_ok
    for name in ("net_fixture", "expect_net", "n3ds_net_fixture", *(p.name for k in (fixture, expect) for p in k.params)):
        assert ONLINE_DO.search(name) is None
