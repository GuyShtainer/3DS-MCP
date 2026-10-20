"""Fake manifests: the test app's manifest (values from recipes/testapp/app.toml), implementing ``ManifestsFacade``."""

from __future__ import annotations

from threeds_mcp.server.facade import Manifest

TESTAPP = Manifest(
    name="testapp",
    title_id="000400000F3DE700",
    process_name="0MCPTEST",
    logs=("sdmc:/3ds-mcp/testapp/boot.txt", "sdmc:/3ds-mcp/testapp/edges.csv", "sdmc:/3ds-mcp/testapp/frames.csv"),
    writable=("sdmc:/3ds-mcp/testapp/",),
    build_id_symbol="g_build_id",
    frame_symbol="g_frame",
    regions=((0x100000, 0x20000),),  # the fake app's .data/.bss: boot.txt addresses 0x100000.. and 0x110000..
)


class FakeManifests:
    """Holds ``TESTAPP`` unless given others."""

    def __init__(self, *manifests: Manifest) -> None:
        self._by_name = {m.name: m for m in (manifests or (TESTAPP,))}

    def names(self) -> list[str]:
        return list(self._by_name)

    def get(self, name: str) -> Manifest | None:
        return self._by_name.get(name)

    def for_process(self, process_name: str) -> Manifest | None:
        return next((m for m in self._by_name.values() if m.process_name == process_name), None)
