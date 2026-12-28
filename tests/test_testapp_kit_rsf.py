"""NH-A3: ``testapp/app-kit.rsf`` (the MCPPROBE=1 build alone) is ``app.rsf`` plus more services and system calls, and nothing else."""

from __future__ import annotations

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "testapp"
SERVICES = ["mic:u", "cam:u", "ptm:u", "dsp::DSP", "cfg:u"]


def _lines(name: str) -> list[str]:
    return [line.rstrip() for line in (APP / name).read_text(encoding="utf-8").splitlines() if line.strip() and not line.lstrip().startswith("#")]


def test_kit_rsf_only_adds_services_and_calls() -> None:
    release, kit = _lines("app.rsf"), _lines("app-kit.rsf")
    rest = iter(kit)
    assert all(line in rest for line in release), "a line of app.rsf is missing or moved in app-kit.rsf"
    added = list(kit)
    for line in release:
        added.remove(line)
    services = [line[5:] for line in added if line.startswith("   - ")]
    assert services == SERVICES
    assert all(re.fullmatch(r"    [A-Za-z0-9]+: \d+", line) for line in added if not line.startswith("   - "))


def test_only_the_probe_build_takes_the_kit_rsf() -> None:
    text = (APP / "Makefile").read_text(encoding="utf-8")
    assert re.findall(r"^RSF\s*:=\s*(\S+)", text, re.M) == ["app.rsf", "app-kit.rsf"]
    block = text[text.index("ifeq ($(MCPPROBE),1)\nDEBUGPROBE"):]
    assert "\nRSF\t\t:=\tapp-kit.rsf\n" in block[: block.index("ifeq ($(FSMATRIX),1)")]
