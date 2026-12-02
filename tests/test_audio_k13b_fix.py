"""K13b fix round (as-built review KIT-K13B-ASBUILT): each test names the finding it fails without."""

from __future__ import annotations

from types import SimpleNamespace as NS

import pytest

from threeds_mcp.appprobe.request import encode_script
from threeds_mcp.recipes import emu_bind
from threeds_mcp.recipes.emu_bind import EmuBinding
from threeds_mcp.server.results import Reason, refused

SCRIPT = encode_script([(0, 0, 0, 0, 0)]) if False else None  # replaced below


def _script_bytes() -> bytes:
    from tests.test_emu_seed import FRAMES  # noqa: PLC0415

    return encode_script(FRAMES)


def test_b2_audio_true_still_seeds_the_script(tmp_path, monkeypatch):
    """B2: ``audio`` (and ``plant``) are factory args, not recipe inputs: a resolve that refuses undeclared inputs must not see them."""
    plan = NS(steps=(NS(calls=(NS(tool="n3ds_probe_script", args={"app": "a", "file": "s.bin"}),)),))
    seen: list[dict] = []

    def resolve(recipe, args):
        seen.append(dict(args))
        return refused(Reason.BAD_ARGUMENT, "input 'audio' is not declared by the recipe") if set(args) & {"audio", "plant"} else plan

    binding = EmuBinding(runs_root=lambda: tmp_path, environ={}, noise=lambda: None, workdir=lambda: tmp_path)
    monkeypatch.setattr(binding, "resolve", resolve)
    got: dict = {}
    monkeypatch.setattr(emu_bind, "batch_factory", lambda **kw: got.update(kw))
    binding.harness_factory()
    script = tmp_path / "s.bin"
    script.write_bytes(_script_bytes())
    plan.steps[0].calls[0].args["file"] = str(script)
    seed = got["seed_files"]("rec", {"audio": "1", "plant": "1", "x": "y"})
    assert seen == [{"x": "y"}] and seed  # the script is in the seed, and the recipe saw only its own input


def test_b2_a_seed_lookup_that_fails_raises_not_empty():
    from threeds_mcp.recipes import emu_seed  # noqa: PLC0415

    bad = emu_seed.script_seed(lambda r, a: refused(Reason.BAD_ARGUMENT, "input 'zz' is not declared"))
    with pytest.raises(ValueError, match="not declared"):
        bad("rec", {"zz": "1"})
