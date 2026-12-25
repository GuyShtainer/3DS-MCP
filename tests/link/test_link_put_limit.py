"""KF1 step 2: ``n3ds_put`` on the link takes exactly 1 MiB (1,048,576 bytes) and refuses one byte more, with words true for the link.

On the old code ``read_local`` was given the 1 MiB limit as its transfer cap and halved it, so 524,289 bytes were refused and the
text said "a put moves its bytes twice in 30 s", which a link put does not (one pass; the console checks the SHA-256 itself)."""

import pytest

from tests.link.test_m6b_fix import Tools, console_with
from tests.link.test_routing import anyio_backend, make  # noqa: F401 - fixtures
from threeds_mcp.files.local import read_local
from threeds_mcp.files.tools import LINK_PUT_CAP_BYTES
from threeds_mcp.link import frames

pytestmark = pytest.mark.anyio
MIB = 1024 * 1024


@pytest.fixture
def tools(make, isolated_env, tmp_path):
    seen: list[int] = []
    return Tools(console_with(make, ["/stuff"], seen), isolated_env, tmp_path), seen


async def test_exactly_one_mib_goes_to_the_console_and_one_byte_more_is_refused_with_nothing_sent(tools):
    t, seen = tools
    assert LINK_PUT_CAP_BYTES == MIB
    t.source_file.write_bytes(b"x" * MIB)
    text = await t.text("n3ds_put", local=str(t.source_file), path="/3ds-mcp/big.bin")
    assert "largest put" not in text, text
    assert seen == [frames.T_FS_STAT, frames.T_FS_WRITE_BEGIN]  # it passed the Mac's checks, looked, began the write (this fake console says no)
    seen.clear()
    t.source_file.write_bytes(b"x" * (MIB + 1))
    text = await t.text("n3ds_put", local=str(t.source_file), path="/3ds-mcp/big.bin")
    assert text.startswith("REFUSED"), text
    assert "1048576 bytes" in text and "a link put sends its bytes once" in text and "twice" not in text, text
    assert seen == []


async def test_the_stock_limit_and_its_words_are_unchanged(tmp_path):
    source = tmp_path / "s.bin"
    source.write_bytes(b"y" * 101)
    with pytest.raises(Exception, match=r"largest put is 100 bytes \(a put moves its bytes twice in 30 s\)"):
        read_local(str(source), 200, sources=[str(tmp_path)])
    source.write_bytes(b"y" * 100)
    assert len(read_local(str(source), 200, sources=[str(tmp_path)])) == 100
