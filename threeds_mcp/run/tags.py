"""The tags a kit verdict carries (KIT-PLAN R8): one enum, each tag's words exact."""

from __future__ import annotations

from enum import Enum


class Tag(str, Enum):
    """A tag a verdict carries when it applies; the value is the words the reader sees."""

    CATCH_ON = "catch on"
    CATCH_OFF_TIMING = "crash catch off for timing"
    CATCH_OFF_RADIO = "crash catch off: wireless off"
    INPUTS_OVERRIDDEN = "inputs overridden"
    HUMAN_STEP = "human step"
    EMULATOR = "emulator"
    NOT_OUR_BUILD = "debugged a title we did not build"
    CODE_PATCHED = "code patched"
