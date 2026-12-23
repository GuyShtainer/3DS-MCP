"""FTP-F4 part b, step 7: the text a model reads for the eight file tools says what each road does. Each has a ``route`` argument whose
default is ``auto``, and each text names the roads the tool has, the FTP limit and what is refused only over FTP. The old words
"link only" and "only while ftpd is the running app" are gone where they are no longer true."""

from __future__ import annotations

import re

import pytest

from tests.link.test_ftp_exists import free_port
from tests.link.test_ftp_put_tool import Rig, rigs  # noqa: F401 - fixture
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture

pytestmark = pytest.mark.anyio
EIGHT = ("n3ds_exists", "n3ds_get", "n3ds_put", "n3ds_rm", "n3ds_ls", "n3ds_mkdir", "n3ds_rename", "n3ds_hash")
HAS_STOCK = {"n3ds_exists", "n3ds_get", "n3ds_put", "n3ds_rm"}


async def tools_of(rigs_):
    r = rigs_(free_port())
    return {t.name: t for t in await r.h.mcp.list_tools() if t.name in EIGHT}


def flat(text: str) -> str:
    return " ".join(text.split())


async def test_each_of_the_eight_has_route_in_its_schema_with_auto_as_the_default(rigs):
    tools = await tools_of(rigs)
    assert set(tools) == set(EIGHT)
    for name, tool in tools.items():
        prop = tool.input_schema["properties"].get("route")
        assert prop is not None and prop.get("default") == "auto", (name, prop)
        assert "route" not in tool.input_schema.get("required", []), name


async def test_each_text_names_its_roads_and_drops_the_words_that_are_no_longer_true(rigs):
    for name, tool in (await tools_of(rigs)).items():
        text = flat(tool.description or "")
        assert re.search(r"`route`: auto", text), (name, "route and auto")
        assert "ftp" in text and "link" in text, name
        assert ("stock" in text) and (name in HAS_STOCK or re.search(r"no stock route|stock route has no", text)), (name, "stock")
        assert "link only" not in text.lower() and "only while ftpd is the running app" not in text, name
        assert "over FTP" in text or "FTP route" in text, name
        assert "The reply names its road" in text, name


async def test_the_texts_state_the_limits_and_what_only_ftp_refuses(rigs):
    text = {n: flat(t.description or "") for n, t in (await tools_of(rigs)).items()}
    for name in ("n3ds_put", "n3ds_rm", "n3ds_mkdir", "n3ds_rename"):
        assert "two consoles" in text[name], name  # a change with two consoles configured is refused over FTP
        assert "grant" in text[name], name  # a folder only a grant opens works over the link alone
    for name in ("n3ds_put", "n3ds_rm", "n3ds_rename"):
        assert "save" in text[name], name
    assert "4 MiB" in text["n3ds_put"] and "4 MiB" in text["n3ds_get"] and "8 MiB" in text["n3ds_hash"]
    assert "300 entries" in text["n3ds_rm"] and "500 entries" in text["n3ds_ls"]
    assert "stock deletes only what this server made" in text["n3ds_rm"]
    assert ".mcp-ftp-" in text["n3ds_put"] and "n3ds_rm" in text["n3ds_put"] and "n3ds_ls" in text["n3ds_put"]
    assert "mcp-ftp-" in text["n3ds_rm"], "rm says how to clear leftover copies"
    assert "write-only on every road" in text["n3ds_exists"] and "write-only on every road" in text["n3ds_get"]
