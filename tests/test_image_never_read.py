"""KP0 (KIT-PORT-AMENDMENT A1 (b)): a game image or package never leaves the console, by any reader.

Fails on today's main: the link's ``/luma/dumps`` read scope passes an image name (``n3ds_get``, its range read, ``n3ds_hash``),
and ``n3ds_crash_get`` takes ``x.nds`` with no policy check. The cross-reader table (every reader, every suffix, both cases)
passes on main and stays as the guard that a new reader cannot skip the rule. Runs on ``tests/fakes/errflink.py`` (no socket)."""

from __future__ import annotations

import pytest

from tests.fakes.errflink import Rig
from tests.link.test_routing import anyio_backend  # noqa: F401 - fixture
from threeds_mcp.files.paths import IMAGE_EXTENSIONS
from threeds_mcp.files.policy import Policy

pytestmark = pytest.mark.anyio

IMAGE = "sdmc:/luma/dumps/arm11/x.nds"
FIX = "a game image or package never leaves the console"


@pytest.fixture
def rig(monkeypatch, tmp_path):
    rig = Rig(monkeypatch, tmp_path, with_file_tools=True)
    for ext in (".nds", ".NDS"):
        rig.world.files[f"/luma/dumps/arm11/x{ext}"] = b"image bytes"
        rig.world.files[f"/3ds-mcp/x{ext}"] = b"image bytes"
    rig.world.files["/luma/dumps/arm11/x.log"] = b"plain dump"
    return rig


def refused_untouched(text: str, rig: Rig) -> None:
    assert text.startswith("REFUSED path_policy"), text
    assert rig.world.fs_calls == [], rig.world.fs_calls  # no file op reached the console
    assert rig.world.links == 0  # and no link was made: no connect, no grant list


async def test_get_of_an_image_under_dumps_is_refused(rig):
    refused_untouched(await rig.text("n3ds_get", path=IMAGE), rig)
    assert FIX in await rig.text("n3ds_get", path=IMAGE)


async def test_range_get_of_an_image_under_dumps_is_refused(rig):
    refused_untouched(await rig.text("n3ds_get", path=IMAGE, offset=0, length=4), rig)


async def test_hash_of_an_image_under_dumps_is_refused(rig):
    refused_untouched(await rig.text("n3ds_hash", path=IMAGE), rig)


async def test_crash_get_of_an_image_name_is_refused(rig):
    refused_untouched(await rig.text("n3ds_crash_get", name="x.nds"), rig)
    assert FIX in await rig.text("n3ds_crash_get", name="x.nds")
    assert rig.world.fs_calls == []


async def test_crash_get_refuses_a_trailing_dot_alias(rig):
    """N2: ``x.nds.`` is an alias of ``x.nds`` on FAT; it is refused before any link or file op."""
    text = await rig.text("n3ds_crash_get", name="x.nds.")
    assert text.startswith("REFUSED bad_argument"), text
    assert rig.world.fs_calls == [] and rig.world.links == 0


async def test_a_plain_dump_under_dumps_still_reads(rig):
    """The rule is on the suffix only: a Luma dump and its folder stay readable on the link."""
    assert (await rig.text("n3ds_get", path="sdmc:/luma/dumps/arm11/x.log")).startswith("OK")
    assert (await rig.text("n3ds_crash_get", name="x.log")).startswith("OK")


def paths() -> list[str]:
    return [f"/3ds-mcp/x{ext}" for ext in sorted({e.upper() for e in IMAGE_EXTENSIONS} | set(IMAGE_EXTENSIONS))]


def test_every_suffix_is_in_the_table():
    assert len(IMAGE_EXTENSIONS) == 27 and len(paths()) == 54


@pytest.mark.parametrize("ext", sorted({e.upper() for e in IMAGE_EXTENSIONS} | set(IMAGE_EXTENSIONS)))
@pytest.mark.parametrize("where", ["/3ds-mcp", "/luma/dumps/arm9"])
async def test_every_reader_refuses_every_image_suffix(rig, ext, where):
    path = f"sdmc:{where}/x{ext}"
    for tool, kw in (
        ("n3ds_get", {"path": path}), ("n3ds_get", {"path": path, "offset": 0, "length": 1}), ("n3ds_hash", {"path": path}),
        ("n3ds_ls", {"path": path}), ("n3ds_exists", {"path": path}),
    ):
        refused_untouched(await rig.text(tool, **kw), rig)
    if where.startswith("/luma/dumps"):
        arm = where.rsplit("/", 1)[1]
        refused_untouched(await rig.text("n3ds_crash_get", name=f"x{ext}", dir=arm), rig)


@pytest.mark.parametrize("ext", sorted(IMAGE_EXTENSIONS))
def test_save_copy_reads_through_the_policy_which_refuses_an_image(ext):
    """``n3ds_save_copy`` reads only what ``Policy`` allows (its manifest lists are refused at load too): a path with an image
    suffix is never readable, statable or listable, even when a manifest list or ``read_paths`` names it."""
    canon = f"sdmc:/3ds-mcp/x{ext}"
    policy = Policy(lambda: [], lambda: [canon], lambda: [])
    assert not policy.can_read(canon) and not policy.can_stat(canon) and not policy.can_list(canon)
