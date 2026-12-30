"""GAPS-1228 T1: a console that is off never reads as on. ``n3ds_status`` pings for every reply, and what is known of the module
carries its age. Pings and clocks are injected (conftest points the real ping at nothing); hosts are 192.0.2.x."""

from __future__ import annotations

import json
import subprocess
from types import SimpleNamespace
from typing import Any

import pytest

from tests.test_mc1a_consoles import make_console
from tests.test_mc1b1_dispatch import dispatcher, spec_of
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.gdb.catch import CatchSession
from threeds_mcp.link import lannet
from threeds_mcp.link.detect import Detection
from threeds_mcp.server import app, presence
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.routing import RouteTable
from threeds_mcp.server.spec import Kind
from threeds_mcp.server.wiring import _catch_status, build_wiring

pytestmark = pytest.mark.anyio

HOST, HOST_2 = "192.0.2.41", "192.0.2.42"
OFF_WORDS = "no ping answer just now (busy, off, asleep or out of Wi-Fi)"


class Ticker:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


class Pings:
    """``lannet.reach`` by host: True, False or a reason for not asking."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, **answers: Any) -> None:
        self.answers: dict[str, Any] = {HOST: answers.get("n1", False), HOST_2: answers.get("n2", False)}
        self.asked: list[str | None] = []
        monkeypatch.setattr(lannet, "reach", self)

    def __call__(self, host: str | None) -> lannet.Reach:
        self.asked.append(host)
        got = self.answers.get(host or "", "no address")
        return lannet.Reach(got) if isinstance(got, bool) else lannet.Reach(None, got)


def table(clock: Ticker, host: str = HOST, *found: tuple[str, str]) -> RouteTable:
    """A route table whose next ``refresh`` calls find ``found`` = (route, code), one each."""
    answers = iter(found)

    def detect() -> Detection:
        route, code = next(answers)
        return Detection(route, code, "", clock.t)

    return RouteTable(detect, clock, lan_host=host)


async def one(routes: RouteTable) -> presence.Presence:
    return await presence.look(routes.lan_host, routes)


# ------------------------------------------------------------------------------------------------ the six cases
async def test_off_with_an_earlier_good_answer_kept_shows_it_as_old(monkeypatch):
    clock = Ticker()
    routes = table(clock, HOST, ("link", ""))
    routes.refresh()
    clock.t += 2400
    Pings(monkeypatch, n1=False)
    seen = await one(routes)
    assert seen.fields() == {"on_network": False, "module": "not_looked", "module_age_s": 2400.0}
    assert seen.words() == f"{OFF_WORDS}, module last answered 40 min ago"
    section = routes.describe(seen)
    assert section["current"] == "unknown" and section["last_current"] == "link" and "not the console's state now" in section["old"]
    assert section["on_network"] is False and section["module"] == "not_looked"


async def test_off_and_never_answered(monkeypatch):
    clock = Ticker()
    routes = table(clock, HOST, ("stock", "unreachable"))
    routes.refresh()
    clock.t += 180
    Pings(monkeypatch, n1=False)
    seen = await one(routes)
    assert seen.fields() == {"on_network": False, "module": "no_answer", "module_age_s": None}
    assert seen.words() == OFF_WORDS


async def test_on_the_network_with_the_module_answering(monkeypatch):
    clock = Ticker()
    routes = table(clock, HOST, ("link", ""))
    routes.refresh()
    clock.t += 12
    Pings(monkeypatch, n1=True)
    seen = await one(routes)
    assert seen.fields() == {"on_network": True, "module": "answered", "module_age_s": 12.0}
    assert seen.words() == "on the network now, module answered 12 s ago"
    assert routes.describe(seen)["current"] == "link"


async def test_on_the_network_with_the_module_not_answering(monkeypatch):
    clock = Ticker()
    routes = table(clock, HOST, ("link", ""), ("stock", "unreachable"))
    routes.refresh()
    clock.t += 100
    routes.refresh()
    clock.t += 5
    Pings(monkeypatch, n1=True)
    seen = await one(routes)
    assert seen.fields() == {"on_network": True, "module": "no_answer", "module_age_s": 105.0}
    assert seen.words() == "on the network now, module did not answer when looked at 5 s ago (last answered 105 s ago)"


async def test_a_mix_of_the_two_consoles_is_told_apart(monkeypatch):
    clock = Ticker()
    d = dispatcher()
    for cid, host, found in (("n1", HOST, ("stock", "unreachable")), ("n2", HOST_2, ("link", ""))):
        d.slots[cid].wiring.routes = table(clock, host, found)
        d.slots[cid].wiring.routes.refresh()
    clock.t += 12
    pings = Pings(monkeypatch, n1=False, n2=True)
    got = await d.call(spec_of("n3ds_status", Kind.LOCAL), {}, None, "u")
    first = got.render().splitlines()[0]
    assert first == f"OK: n1: {OFF_WORDS}; n2: on the network now, module answered 12 s ago"
    n1, n2 = got.data["consoles"]
    assert (n1["on_network"], n1["module"], n1["module_age_s"]) == (False, "no_answer", None)
    assert (n2["on_network"], n2["module"], n2["module_age_s"]) == (True, "answered", 12.0)
    assert "link" not in n1 and '"up"' not in got.render()
    assert sorted(pings.asked) == [HOST, HOST_2]


async def test_the_pings_of_two_consoles_run_side_by_side(monkeypatch):
    import threading

    both = threading.Barrier(2)

    def meet(host: str | None) -> lannet.Reach:
        both.wait(timeout=5)  # one after the other would break the barrier
        return lannet.Reach(False)

    monkeypatch.setattr(lannet, "reach", meet)
    d = dispatcher()
    assert (await d.call(spec_of("n3ds_status", Kind.LOCAL), {}, None, "u")).data["consoles"][1]["on_network"] is False


async def test_a_console_that_is_not_enabled_is_asked_too(monkeypatch):
    make_console("n3", HOST)
    pings = Pings(monkeypatch, n1=False)
    d = dispatcher(("n1", "n2"), configured=["n1", "n2", "n3"])
    got = await d.call(spec_of("n3ds_status", Kind.LOCAL), {}, None, "u")
    assert f"n3: {OFF_WORDS} (not enabled)" in got.text and HOST in pings.asked and HOST not in got.render()


async def test_ping_not_available_is_not_asked_and_never_a_guess(monkeypatch):
    clock = Ticker()
    routes = table(clock, HOST, ("link", ""))
    routes.refresh()
    clock.t += 30
    monkeypatch.setattr(lannet.sys, "platform", "darwin")  # conftest's ping path does not exist
    seen = await one(routes)
    assert seen.fields() == {"on_network": None, "module": "answered", "module_age_s": 30.0}
    assert seen.words() == "network not asked (ping is not available), module answered 30 s ago"


# ------------------------------------------------------------------------------------------------ the reply of one console
async def no_neutral() -> int:
    raise AssertionError("no test here sends neutral")


def wire(host: str):
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig(host, "L+Y"))
    wiring = build_wiring(neutral=no_neutral)
    registry, _gate = app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    return wiring, registry


async def test_the_status_of_one_console_leads_with_the_same_truth(isolated_env, monkeypatch):
    wiring, registry = wire(HOST)
    clock = Ticker()
    wiring.routes._now = clock  # noqa: SLF001
    wiring.routes._detector = lambda: Detection("stock", "no_route", "", clock.t)  # noqa: SLF001
    wiring.routes.refresh()
    clock.t += 30
    pings = Pings(monkeypatch, n1=False)

    def cached(*_args: Any) -> bool:
        raise AssertionError("status must not use the 60 s cache")

    wiring.routes._lan_check = cached  # noqa: SLF001
    text = (await registry.build_mcp().call_tool("n3ds_status", {})).content[0].text
    first, _, body = text.partition("\n")
    assert first == f"OK: n1: {OFF_WORDS}"
    data = json.loads(body)
    assert data["on_network"] is False and data["module"] == "no_answer" and data["module_age_s"] is None
    assert data["route"]["on_network"] is False and data["route"]["code"] == "no_route" and data["route"]["current"] == "unknown"
    assert pings.asked == [HOST] and HOST not in text
    pings.answers[HOST] = True  # asked again on every call, and now the answer means this process is kept off the network
    data = json.loads((await registry.build_mcp().call_tool("n3ds_status", {})).content[0].text.partition("\n")[2])
    assert data["route"]["code"] == data["module"] == "local_network_blocked" and len(pings.asked) == 2


# ------------------------------------------------------------------------------------------------ what the memory keeps
def test_a_lost_link_is_not_an_answer_until_the_module_answers_again():
    clock = Ticker()
    routes = table(clock, HOST, ("link", ""), ("link", ""))
    routes.refresh()
    clock.t += 10
    routes.mark_lost("the console may have rebooted")
    assert routes.module_memory(True)[:2] == ("not_looked", 10.0)
    routes.refresh()
    assert routes.module_memory(True)[:2] == ("answered", 0.0)


def test_a_later_status_counts_as_an_answer_and_forget_recent_does_not_age_it():
    clock = Ticker()
    routes = table(clock, HOST, ("stock", "unreachable"))
    routes.refresh()
    clock.t += 20
    routes.note_status(_status())
    routes.forget_recent()
    clock.t += 3
    assert routes.module_memory(True)[:2] == ("answered", 3.0)
    assert routes.module_memory(False)[:2] == ("not_looked", 3.0)


def test_a_code_other_than_silence_is_named(monkeypatch):
    clock = Ticker()
    routes = table(clock, HOST, ("stock", "bad_key"))
    routes.refresh()
    assert routes.module_memory(True)[0] == "bad_key" and routes.module_memory(False)[0] == "not_looked"
    assert presence.Presence(lannet.Reach(True), *routes.module_memory(True)).words() == "on the network now, module said bad_key 0 s ago"


def _status() -> Any:
    from types import SimpleNamespace

    return SimpleNamespace(input_arm=0, debugger_arm=0, carried=frozenset(), low_memory=None, boot_count=1)


# ------------------------------------------------------------------------------------------------ the ping itself
def _fake_run(monkeypatch: pytest.MonkeyPatch, outcome: Any) -> list[tuple[Any, dict[str, Any]]]:
    calls: list[tuple[Any, dict[str, Any]]] = []

    def run(args: Any, **kwargs: Any) -> subprocess.CompletedProcess[bytes]:
        calls.append((args, kwargs))
        if isinstance(outcome, BaseException):
            raise outcome
        return subprocess.CompletedProcess(args, outcome)

    monkeypatch.setattr(subprocess, "run", run)
    return calls


def test_the_ping_sends_three_and_stops_at_the_first_answer(monkeypatch):
    monkeypatch.setattr(lannet, "PRESENCE_PING", "/sbin/ping")
    calls = _fake_run(monkeypatch, 0)
    assert lannet.reach(HOST, platform="darwin") == lannet.Reach(True)
    args, kwargs = calls[0]
    assert args == ["/sbin/ping", "-c", "3", "-o", "-i", "0.3", "-t", "2", "--", HOST]
    assert kwargs["timeout"] == 2.2 and not kwargs.get("shell")


@pytest.mark.parametrize(("outcome", "want"), [(2, False), (subprocess.TimeoutExpired("ping", 2.2), False), (68, None), (FileNotFoundError(), None)])
def test_only_no_reply_reads_as_no_answer(monkeypatch, outcome, want):
    calls = _fake_run(monkeypatch, outcome)
    assert lannet.reach(HOST, platform="darwin").on_network is want
    lannet.reach(HOST, platform="darwin")
    assert len(calls) == 2  # never cached


@pytest.mark.parametrize(("host", "platform"), [(None, "darwin"), ("", "darwin"), (HOST, "linux"), ("127.0.0.1", "darwin"), ("localhost", "darwin")])
def test_not_asked_sends_nothing(monkeypatch, host, platform):
    calls = _fake_run(monkeypatch, 0)
    got = lannet.reach(host, platform=platform)
    assert got.on_network is None and got.why and not calls


# ------------------------------------------------------------------------------------------------ a catch session kept
@pytest.mark.parametrize("state", ["running", "stopped"])
async def test_catch_line_of_a_silent_console_is_last_known_with_its_age(isolated_env, state):
    clock = Ticker()
    session = CatchSession.__new__(CatchSession)
    session.name, session.kind, session.ended, session.state = "0MCPTEST", "fault", None, state
    session._clock, session.started, session.heard = clock, clock.t - 3000, clock.t - 2400
    wiring, _registry = wire(HOST)
    wiring.seen_extras[:] = [lambda seen: _catch_status(SimpleNamespace(catch_session=session), SimpleNamespace(describe=lambda: None), seen)]
    now = wiring.status_extras(presence.Presence(lannet.Reach(True)))["catch"]
    assert "last known" not in now
    off = wiring.status_extras(presence.Presence(lannet.Reach(False)))["catch"]
    assert off.startswith(f"catch: 0MCPTEST last known {'running' if state == 'running' else 'STOPPED on fault'} since ")
    assert off.endswith(", last heard 40 min ago; the console gives no answer now")


# ------------------------------------------------------------------------------------------------ what was last in front
async def status_data(registry) -> dict[str, Any]:
    return json.loads((await registry.build_mcp().call_tool("n3ds_status", {})).content[0].text.partition("\n")[2])


@pytest.mark.parametrize("on_network", [True, False])
async def test_context_has_an_age_and_is_last_known_for_a_silent_console(isolated_env, monkeypatch, on_network):
    Pings(monkeypatch, n1=on_network)
    wiring, registry = wire(HOST)
    data = await status_data(registry)
    assert data["context"]["age_s"] is None and data["context"]["note"].startswith("not known")
    wiring.console.context.set("app:0MCPTEST", "g_frame")
    data = await status_data(registry)
    assert 0.0 <= data["context"]["age_s"] < 60.0
    if on_network:
        assert data["context"]["name"] == "app:0MCPTEST" and "note" not in data["context"]
    else:
        assert (data["context"]["name"], data["context"]["last_name"]) == ("unknown", "app:0MCPTEST")
        assert data["context"]["note"].endswith("ago; the console gives no answer now")


@pytest.mark.parametrize(("code", "words"), [
    ("protocol", "something that is not the module answered 3 s ago"), ("no_host", "module not asked: no console address is set"),
    ("bad_key", "module said bad_key 3 s ago")])
def test_only_what_the_module_said_is_called_its_words(code, words) -> None:
    """As-built review m5: with ``protocol`` something else answered, with ``no_host`` nobody was asked."""
    assert presence.Presence(lannet.Reach(True), code, None, 3.0).words() == f"on the network now, {words}"
