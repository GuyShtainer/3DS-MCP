"""K10 (mcp-310): the wiring's kit choice. The real ``KitClient`` (on ``LinkKitFiles``) is built only when the kit manifest (title
``KIT_TITLE_ID``) is registered and ``REVIEWED-HASHES.txt`` is not empty; otherwise every kit tool is REFUSED ``kit_absent``."""

from __future__ import annotations

import pytest

from tests.test_kit_client import FakeKit, SESSION, TITLE, out_script
from threeds_mcp.config import ConsoleConfig, state_dir, write_console_config
from threeds_mcp.install.kit_guard import KIT_TITLE_ID
from threeds_mcp.kit.client import KitClient
from threeds_mcp.kit.tools import RunDeps, build_kit_tools
from threeds_mcp.kit.transport_link import LinkKitFiles
from threeds_mcp.run.effects import EffectLedger
from threeds_mcp.server import app, wiring as wiring_module
from threeds_mcp.server.facade import Manifest, ProcessInfo
from threeds_mcp.server.gate import ServerIdentity
from threeds_mcp.server.results import Reason, Refused
from threeds_mcp.server.wiring import _kit_client, build_wiring

pytestmark = pytest.mark.anyio
KIT_MANIFEST = Manifest("kitapp-test", f"{KIT_TITLE_ID:016X}", "kit", save_size=0)
OTHER_MANIFEST = Manifest("other", "0004000000F3DE77", "other", save_size=0)


class Manifests:
    def __init__(self, *items: Manifest) -> None:
        self.items = {m.name: m for m in items}

    def names(self) -> list[str]:
        return list(self.items)

    def get(self, name: str) -> Manifest | None:
        return self.items.get(name)


class Client:
    async def processes(self) -> list[ProcessInfo]:
        return []


def build(manifests: Manifests, reviewed: frozenset[str], monkeypatch: pytest.MonkeyPatch, effects: EffectLedger | None = None):
    monkeypatch.setattr(wiring_module, "load_reviewed", lambda: reviewed)
    return _kit_client(Client(), manifests, object(), object(), effects or EffectLedger())  # type: ignore[arg-type]


async def test_no_kit_manifest_means_no_client(monkeypatch):
    assert build(Manifests(OTHER_MANIFEST), frozenset({"a" * 64}), monkeypatch) is None
    assert build(Manifests(), frozenset({"a" * 64}), monkeypatch) is None


async def test_an_empty_reviewed_hash_list_means_no_client(monkeypatch):
    assert build(Manifests(KIT_MANIFEST), frozenset(), monkeypatch) is None


async def test_the_kit_manifest_and_a_reviewed_hash_build_the_real_client_on_the_link(monkeypatch):
    effects = EffectLedger()
    kit = build(Manifests(OTHER_MANIFEST, KIT_MANIFEST), frozenset({"a" * 64}), monkeypatch, effects)
    assert isinstance(kit, KitClient)
    assert isinstance(kit._files, LinkKitFiles) and kit._effects is effects and kit._manifest is KIT_MANIFEST  # noqa: SLF001


async def test_a_manifest_with_a_bad_title_id_is_not_the_kit(monkeypatch):
    bad = Manifest("odd", "not-hex", "odd", save_size=0)
    assert build(Manifests(bad), frozenset({"a" * 64}), monkeypatch) is None


async def test_without_a_client_every_kit_tool_is_refused_kit_absent():
    status = next(s for s in build_kit_tools(None) if s.name == "n3ds_kit_status")
    with pytest.raises(Refused) as caught:
        await status.fn(SESSION)
    assert caught.value.reason is Reason.KIT_ABSENT


async def test_n3ds_kit_save_through_the_wiring_choice_reaches_the_effect_ledger(tmp_path, monkeypatch):
    """The client the wiring builds, with only its files seam, process list and arming swapped for the fake kit: a save out through
    the tool is recorded on the ledger the wiring passed in."""
    fake = FakeKit(script=out_script())
    monkeypatch.setattr(wiring_module, "LinkKitFiles", lambda runner, put=None: fake)
    monkeypatch.setattr(wiring_module, "state_dir", lambda: tmp_path)
    fake_client = Client()
    fake_client.processes = fake.processes  # type: ignore[method-assign]
    ledger = EffectLedger(tmp_path / "eff")
    monkeypatch.setattr(wiring_module, "load_reviewed", lambda: frozenset({"a" * 64}))
    kit = _kit_client(fake_client, Manifests(KIT_MANIFEST), object(), fake, ledger)  # type: ignore[arg-type]
    kit._poll_s, kit._max_polls = 0.0, 3  # noqa: SLF001
    save = next(s for s in build_kit_tools(kit) if s.name == "n3ds_kit_save")
    console = wiring_module.ONE_CONSOLE_ID
    with pytest.raises(Refused):
        ledger.require_save_copy(console, TITLE)
    await save.fn(SESSION, TITLE, "out")
    await save.fn(SESSION, TITLE, "ext_out")
    ledger.require_save_copy(console, TITLE)


async def test_the_home_and_back_tool_gets_the_link_picture(isolated_env, monkeypatch):
    seen: dict[str, object] = {}
    real = wiring_module.build_comeback_tools

    def spy(*args, **kw):  # noqa: ANN002, ANN003, ANN202
        seen.update(kw)
        return real(*args, **kw)

    monkeypatch.setattr(wiring_module, "build_comeback_tools", spy)
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def no_neutral() -> int:
        raise AssertionError("not used")

    build_wiring(neutral=no_neutral)
    assert seen["shot"] is wiring_module.link_picture


async def test_build_wiring_builds_the_kit_tools_from_the_kit_choice(isolated_env, monkeypatch):
    seen: dict[str, object] = {}

    def spy(client, manifests, runner, arming, effects, **kw):  # noqa: ANN001, ANN003, ANN202
        seen.update(client=client, manifests=manifests, runner=runner, arming=arming, effects=effects, **kw)
        return None

    monkeypatch.setattr(wiring_module, "_kit_client", spy)
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def no_neutral() -> int:
        raise AssertionError("not used")

    wiring = build_wiring(neutral=no_neutral)
    app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    assert seen["effects"] is wiring.effects and seen["runner"] is wiring.runner and seen["arming"] is wiring.arming
    assert seen["client"] is wiring.client
    assert {"n3ds_kit_status", "n3ds_kit_save", "n3ds_kit_locale"} <= {s.name for s in wiring.specs}


# ---- KIT-JOIN2: the put seam and the run tools' deps ------------------------------------------------------------------------------
async def test_the_client_the_wiring_builds_puts_files_through_the_shared_seam_with_the_kit_name_wall(monkeypatch):
    from types import SimpleNamespace  # noqa: PLC0415

    from threeds_mcp.install.hbput import LinkHbFiles  # noqa: PLC0415
    from threeds_mcp.kit.transport_link import PUT_PATH  # noqa: PLC0415

    monkeypatch.setattr(wiring_module, "load_reviewed", lambda: frozenset({"a" * 64}))
    files, stub = object(), SimpleNamespace(jobs=object(), job_latched=lambda: None, job_latch=lambda reason: None)
    kit = _kit_client(Client(), Manifests(KIT_MANIFEST), object(), object(), EffectLedger(), link_files=files, wiring=stub)  # type: ignore[arg-type]
    seam = kit._files._put_seam  # noqa: SLF001
    assert isinstance(seam, LinkHbFiles) and seam._allowed is PUT_PATH and seam._files is files and seam._jobs is stub.jobs  # noqa: SLF001
    assert seam._tool == "kit"  # noqa: SLF001


async def test_build_wiring_sets_every_run_deps_seam_on_the_real_kit_client(isolated_env, monkeypatch):
    import dataclasses  # noqa: PLC0415

    kit_real = build(Manifests(KIT_MANIFEST), frozenset({"a" * 64}), monkeypatch)
    seen: dict[str, object] = {}
    monkeypatch.setattr(wiring_module, "_kit_client", lambda *a, **kw: kit_real)
    real_build = wiring_module.build_kit_tools

    def spy(kit, deps=None):  # noqa: ANN001, ANN202
        seen.update(kit=kit, deps=deps)
        return real_build(kit, deps)

    monkeypatch.setattr(wiring_module, "build_kit_tools", spy)
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def no_neutral() -> int:
        raise AssertionError("not used")

    wiring = build_wiring(neutral=no_neutral)
    app.assemble_wiring(wiring, identity=ServerIdentity(4711, "test", "KQZT"))
    deps = seen["deps"]
    assert seen["kit"] is kit_real and isinstance(deps, RunDeps)
    assert [f.name for f in dataclasses.fields(RunDeps) if getattr(deps, f.name) is None] == []  # every seam set, shot included
    assert deps.arming is wiring.arming and deps.effects is wiring.effects and deps.console_id == wiring_module.ONE_CONSOLE_ID
    assert deps.kill == wiring.arming.kill  # type: ignore[union-attr]
    assert hasattr(deps.manifests, "get") and hasattr(deps.manifests, "names")
    assert deps.faulted("0004000000ABCDEF") is False and deps.owned == wiring.arming.hooks.owned  # type: ignore[union-attr]  # the console's real list, not a closed lambda
    names = {s.name for s in wiring.specs}
    assert {"n3ds_plugin_run", "n3ds_mod_run"} <= names


async def test_without_a_kit_client_there_are_no_run_deps(isolated_env, monkeypatch):
    seen: dict[str, object] = {}
    monkeypatch.setattr(wiring_module, "_kit_client", lambda *a, **kw: None)
    real_build = wiring_module.build_kit_tools
    monkeypatch.setattr(wiring_module, "build_kit_tools", lambda kit, deps=None: (seen.update(kit=kit, deps=deps), real_build(kit, deps))[1])
    (state_dir() / "calibration.toml").write_text("", encoding="utf-8")
    write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def no_neutral() -> int:
        raise AssertionError("not used")

    app.assemble_wiring(build_wiring(neutral=no_neutral), identity=ServerIdentity(4711, "test", "KQZT"))
    assert seen == {"kit": None, "deps": None}


async def test_the_kit_client_and_the_run_tools_name_the_same_console(isolated_env, monkeypatch):
    """Red when either half keeps the default ``n1``: a save copy the kit made on ``o3`` would be noted for ``n1`` and never found."""
    from threeds_mcp.config import using_console  # noqa: PLC0415

    seen: dict[str, object] = {}
    real_client, real_build = wiring_module._kit_client, wiring_module.build_kit_tools  # noqa: SLF001
    monkeypatch.setattr(wiring_module, "load_reviewed", lambda: frozenset({"a" * 64}))
    monkeypatch.setattr(wiring_module, "_kit_client", lambda client, manifests, *a, **kw: real_client(client, Manifests(KIT_MANIFEST), *a, **kw))
    monkeypatch.setattr(wiring_module, "build_kit_tools", lambda kit, deps=None: seen.update(kit=kit, deps=deps) or real_build(kit, deps))
    with using_console("o3"):
        write_console_config(ConsoleConfig("127.0.0.1", "L+Y"))

    async def no_neutral() -> int:
        raise AssertionError("not used")

    app.assemble_wiring(build_wiring(neutral=no_neutral, console_id="o3"), identity=ServerIdentity(4711, "test", "KQZT"))
    assert seen["kit"].console_id == seen["deps"].console_id == "o3"  # type: ignore[attr-defined]
