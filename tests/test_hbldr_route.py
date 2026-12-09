"""KIT-PLAN 2.K4b: the ``.3dsx`` started by ``hb:ldr``, caught (mcp-318). The host manifest kind, the run-scoped fence, the route.

Host title ids come from ``tools/r14_fake_ids.txt`` only.
"""

from __future__ import annotations

import pytest

from threeds_mcp.manifests.schema import HOST_KIND, ManifestError, parse_manifest, to_facade
from threeds_mcp.server.facade import Manifest

pytestmark = pytest.mark.anyio

HOST_ID = "0004000000123400"
HOST_TOML = f'kind = "{HOST_KIND}"\ntitle_id = "{HOST_ID}"\nprocess_name = "hbhost"\n'
APP_TOML = f'title_id = "{HOST_ID}"\nprocess_name = "hbhost"\n'


# ---- the manifest kind --------------------------------------------------------------------------------------------------
def test_a_host_manifest_parses_with_no_elf_and_no_regions():
    model = parse_manifest("host", HOST_TOML)
    assert model.kind == HOST_KIND and not model.symbols and not model.saves
    facade = Manifest(**to_facade(model))
    assert facade.kind == HOST_KIND and facade.regions == ()


@pytest.mark.parametrize("extra", ['saves = ["sdmc:/3ds-mcp/x/a.sav"]\nsave_copy_kib = 1\n', 'writable = ["sdmc:/3ds-mcp/x/"]\n',
                                   'symbols = ["g_build_id"]\n', 'kill_safe = true\n', 'repo = "r"\n'])
def test_a_host_manifest_with_an_app_key_is_refused(extra):
    with pytest.raises(ManifestError, match="no ELF and no regions"):
        parse_manifest("host", HOST_TOML + extra)


def test_an_unknown_kind_is_refused():
    with pytest.raises(ManifestError, match="kind must be"):
        parse_manifest("host", HOST_TOML.replace(HOST_KIND, "other"))


def test_the_kind_is_widening_so_a_plain_app_keeps_its_digest():
    plain, host = parse_manifest("a", APP_TOML), parse_manifest("a", HOST_TOML)
    assert "kind" not in plain.widening and host.widening["kind"] == HOST_KIND
    assert plain.widening_digest != host.widening_digest
