"""Review minors 3 and 8: what ``n3ds_tree_put`` says about free space, and a ``local`` that is not absolute."""

from __future__ import annotations

import pytest

from tests.fakes.ftpd_model import ModelFtpd
from tests.link.test_ftp_read import rigs  # noqa: F401 - fixture
from tests.link.test_ftp_tree_put import finished, jobs, quick, src, tree_rig, write  # noqa: F401 - fixtures
from tests.link.test_routing import anyio_backend, det, make  # noqa: F401 - fixtures

pytestmark = pytest.mark.anyio


async def test_an_upload_over_ftp_says_that_free_space_was_not_checked(tree_rig, jobs, src):
    write(src, one_bin=b"1")
    with ModelFtpd({}) as fake:
        await tree_rig(fake.port).text("n3ds_tree_put", local=str(src / "one.bin"), path="/roms/new", route="ftp")
        assert "free space not checked" in finished(jobs)["message"].split("\n")[0]


async def test_a_relative_local_is_refused(tree_rig, jobs, src, monkeypatch):
    write(src, one_bin=b"1")
    monkeypatch.chdir(src)
    with ModelFtpd({}) as fake:
        text = await tree_rig(fake.port).text("n3ds_tree_put", local="one.bin", path="/roms/new", route="ftp")
        assert text.startswith("REFUSED bad_argument") and "absolute" in text and jobs.get(None) is None, text
